"""Telegram bot: shared link -> Neon Postgres entry, with confirm-before-save flow.

Slash commands:
    /start, /help          welcome message
    /list [n]              recently saved entries (default 10, max 50)
    /show <id>             full details for one saved entry
    /find <query>          search title/description/author/domain/tags
    /delete <id>           delete an entry (with confirm)
    /cancel                clear pending action
"""

from __future__ import annotations

import html
import logging

from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Update,
)
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from .config import Config
from .db import Database, LinkRow
from .drafts import Draft, DraftStore
from .link_processor import FetchedPage, extract_urls, fetch_page
from .llm import Extraction, LLMClient
from .source_detect import detect_source, normalize_url

log = logging.getLogger(__name__)

HELP_TEXT = (
    "<b>tg-fetcher</b> - send links, save normalized data to your Neon DB.\n\n"
    "Send a URL. I'll fetch it, extract structured fields with an LLM, and show a preview. "
    "You confirm before anything is written to the database.\n\n"
    "<b>Commands</b>\n"
    "/list [n] - recent saved entries (default 10, max 50)\n"
    "/show &lt;id&gt; - full details for one entry\n"
    "/find &lt;query&gt; - search title / description / author / domain / tags\n"
    "/delete &lt;id&gt; - delete an entry (with confirm)\n"
    "/cancel - clear pending action"
)


def _is_authorized(update: Update, allowed_id: int) -> bool:
    user = update.effective_user
    return bool(user and user.id == allowed_id)


def _draft_keyboard(draft_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("Save", callback_data=f"s:{draft_id}"),
                InlineKeyboardButton("Re-parse", callback_data=f"r:{draft_id}"),
            ],
            [
                InlineKeyboardButton("Edit description", callback_data=f"e:{draft_id}"),
                InlineKeyboardButton("Cancel", callback_data=f"x:{draft_id}"),
            ],
        ]
    )


def _delete_keyboard(link_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("Confirm delete", callback_data=f"D:{link_id}"),
                InlineKeyboardButton("Cancel", callback_data=f"X:{link_id}"),
            ]
        ]
    )


def _format_preview(draft: Draft) -> str:
    e = draft.extraction
    page = draft.page
    title = e.title or page.title or "(no title)"
    desc = e.description or "(no description)"
    tags = ", ".join(e.tags) if e.tags else "(none)"
    extra_keys = ", ".join(sorted(e.extra.keys())) if e.extra else "(none)"
    return (
        "<b>Preview</b>\n"
        f"<b>URL:</b> {html.escape(draft.url)}\n"
        f"<b>Source:</b> <code>{html.escape(draft.source)}</code>"
        f"  <b>Domain:</b> <code>{html.escape(page.domain or '')}</code>\n"
        f"<b>Title:</b> {html.escape(title)}\n"
        f"<b>Author:</b> {html.escape(e.author or '(unknown)')}\n"
        f"<b>Language:</b> <code>{html.escape(e.language or '?')}</code>\n"
        f"<b>Tags:</b> {html.escape(tags)}\n"
        f"<b>Extra fields:</b> <code>{html.escape(extra_keys)}</code>\n\n"
        f"<b>Description:</b>\n{html.escape(desc)}"
    )


def _format_row_short(r: LinkRow) -> str:
    title = r.title or r.url
    src = f"<code>{html.escape(r.source or 'web')}</code>"
    when = r.created_at.strftime("%Y-%m-%d %H:%M") if r.created_at else ""
    return f"<b>#{r.id}</b> {src} {html.escape(title)}  <i>{when}</i>"


def _format_row_full(r: LinkRow) -> str:
    parts = [
        f"<b>#{r.id}</b>",
        f"<b>URL:</b> {html.escape(r.url)}",
    ]
    if r.final_url and r.final_url != r.url:
        parts.append(f"<b>Final URL:</b> {html.escape(r.final_url)}")
    parts.extend(
        [
            f"<b>Source:</b> <code>{html.escape(r.source or '')}</code>"
            f"  <b>Domain:</b> <code>{html.escape(r.domain or '')}</code>",
            f"<b>Title:</b> {html.escape(r.title or '(none)')}",
            f"<b>Author:</b> {html.escape(r.author or '(unknown)')}",
            f"<b>Language:</b> <code>{html.escape(r.language or '?')}</code>",
            f"<b>Tags:</b> {html.escape(', '.join(r.tags) or '(none)')}",
            f"<b>Captured:</b> {r.created_at.strftime('%Y-%m-%d %H:%M UTC') if r.created_at else ''}",
        ]
    )
    if r.description:
        parts.append(f"\n<b>Description:</b>\n{html.escape(r.description)}")
    if r.extra:
        extra_str = ", ".join(f"{k}={v}" for k, v in r.extra.items())
        parts.append(f"\n<b>Extra:</b> <code>{html.escape(extra_str[:500])}</code>")
    return "\n".join(parts)


async def _start_handler(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    cfg: Config = ctx.application.bot_data["cfg"]
    if not _is_authorized(update, cfg.allowed_tg_user_id):
        return
    await update.effective_message.reply_html(HELP_TEXT, disable_web_page_preview=True)


async def _cancel_command(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    cfg: Config = ctx.application.bot_data["cfg"]
    if not _is_authorized(update, cfg.allowed_tg_user_id):
        return
    ctx.chat_data.pop("awaiting_desc_for", None)
    await update.effective_message.reply_text("Cleared pending action.")


async def _list_command(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    cfg: Config = ctx.application.bot_data["cfg"]
    if not _is_authorized(update, cfg.allowed_tg_user_id):
        return
    db: Database = ctx.application.bot_data["db"]
    msg = update.effective_message

    limit = 10
    if ctx.args:
        try:
            limit = max(1, min(50, int(ctx.args[0])))
        except ValueError:
            await msg.reply_text("Usage: /list [n] (1..50)")
            return

    rows = await db.list_recent(limit=limit)
    if not rows:
        await msg.reply_text("No saved entries yet.")
        return
    body = "\n".join(_format_row_short(r) for r in rows)
    await msg.reply_html(
        f"<b>Last {len(rows)} entries</b>\n{body}\n\n"
        f"Use /show &lt;id&gt; for details.",
        disable_web_page_preview=True,
    )


async def _show_command(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    cfg: Config = ctx.application.bot_data["cfg"]
    if not _is_authorized(update, cfg.allowed_tg_user_id):
        return
    db: Database = ctx.application.bot_data["db"]
    msg = update.effective_message
    if not ctx.args:
        await msg.reply_text("Usage: /show <id>")
        return
    try:
        link_id = int(ctx.args[0])
    except ValueError:
        await msg.reply_text("ID must be an integer.")
        return
    row = await db.get(link_id)
    if not row:
        await msg.reply_text(f"No entry #{link_id}.")
        return
    await msg.reply_html(_format_row_full(row), disable_web_page_preview=True)


async def _find_command(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    cfg: Config = ctx.application.bot_data["cfg"]
    if not _is_authorized(update, cfg.allowed_tg_user_id):
        return
    db: Database = ctx.application.bot_data["db"]
    msg = update.effective_message
    if not ctx.args:
        await msg.reply_text("Usage: /find <query>")
        return
    query = " ".join(ctx.args).strip()
    rows = await db.search(query, limit=20)
    if not rows:
        await msg.reply_text(f"No matches for: {query}")
        return
    body = "\n".join(_format_row_short(r) for r in rows)
    await msg.reply_html(
        f"<b>{len(rows)} match(es) for:</b> <code>{html.escape(query)}</code>\n{body}",
        disable_web_page_preview=True,
    )


async def _delete_command(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    cfg: Config = ctx.application.bot_data["cfg"]
    if not _is_authorized(update, cfg.allowed_tg_user_id):
        return
    db: Database = ctx.application.bot_data["db"]
    msg = update.effective_message
    if not ctx.args:
        await msg.reply_text("Usage: /delete <id>")
        return
    try:
        link_id = int(ctx.args[0])
    except ValueError:
        await msg.reply_text("ID must be an integer.")
        return
    row = await db.get(link_id)
    if not row:
        await msg.reply_text(f"No entry #{link_id}.")
        return
    await msg.reply_html(
        f"Delete <b>#{row.id}</b> {html.escape(row.title or row.url)}?",
        reply_markup=_delete_keyboard(row.id),
        disable_web_page_preview=True,
    )


async def _text_handler(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    cfg: Config = ctx.application.bot_data["cfg"]
    if not _is_authorized(update, cfg.allowed_tg_user_id):
        log.warning(
            "Ignoring message from unauthorized user_id=%s",
            update.effective_user.id if update.effective_user else None,
        )
        return

    message = update.effective_message
    if message is None:
        return

    pending = ctx.chat_data.get("awaiting_desc_for")
    if pending:
        await _apply_description_edit(update, ctx, pending)
        return

    text = message.text or message.caption or ""
    urls = extract_urls(text)
    if not urls:
        await message.reply_text("No URL found. Send a link, or try /help.")
        return

    for raw_url in urls:
        url = normalize_url(raw_url)
        try:
            await _build_draft(update, ctx, url)
        except Exception:  # noqa: BLE001
            log.exception("Pipeline failed for url=%s", url)
            try:
                await message.reply_text(f"Failed to process {url}. Check logs.")
            except Exception:  # noqa: BLE001
                pass


async def _apply_description_edit(
    update: Update, ctx: ContextTypes.DEFAULT_TYPE, draft_id: str
) -> None:
    drafts: DraftStore = ctx.application.bot_data["drafts"]
    msg = update.effective_message
    new_desc = (msg.text or "").strip()
    ctx.chat_data.pop("awaiting_desc_for", None)

    draft = drafts.get(draft_id)
    if not draft:
        await msg.reply_text("That draft expired. Send the link again.")
        return
    if not new_desc:
        await msg.reply_text("Empty description. Draft kept as is. Send another to edit.")
        ctx.chat_data["awaiting_desc_for"] = draft_id
        return

    new_extraction = _replace_extraction(draft.extraction, description=new_desc)
    drafts.update(draft_id, extraction=new_extraction)
    draft = drafts.get(draft_id)
    await msg.reply_html(
        _format_preview(draft),
        reply_markup=_draft_keyboard(draft.id),
        disable_web_page_preview=True,
    )


def _replace_extraction(e: Extraction, **changes) -> Extraction:
    return Extraction(
        title=changes.get("title", e.title),
        author=changes.get("author", e.author),
        description=changes.get("description", e.description),
        tags=changes.get("tags", e.tags),
        language=changes.get("language", e.language),
        extra=changes.get("extra", e.extra),
    )


async def _build_draft(update: Update, ctx: ContextTypes.DEFAULT_TYPE, url: str) -> None:
    db: Database = ctx.application.bot_data["db"]
    llm: LLMClient = ctx.application.bot_data["llm"]
    drafts: DraftStore = ctx.application.bot_data["drafts"]
    message = update.effective_message

    existing = await db.get_by_url(url)
    if existing:
        when = existing.created_at.strftime("%Y-%m-%d %H:%M UTC") if existing.created_at else "?"
        await message.reply_html(
            f"<b>Already saved.</b> <b>#{existing.id}</b> on {when}\n"
            f"Title: {html.escape(existing.title or '(none)')}\n"
            f"Use <code>/show {existing.id}</code> for details "
            f"or <code>/delete {existing.id}</code> to remove.",
            disable_web_page_preview=True,
        )
        return

    status = await message.reply_text(f"Working on {url} ...")

    page: FetchedPage = await fetch_page(url)
    if page.error:
        log.warning("Fetch error for %s: %s", url, page.error)

    source = detect_source(page.final_url or url)
    extraction = await llm.extract(
        url=page.final_url or url,
        source=source,
        title=page.title,
        content=page.content,
    )

    draft = drafts.add(url=url, page=page, source=source, extraction=extraction)

    await status.edit_text(
        _format_preview(draft),
        parse_mode=ParseMode.HTML,
        reply_markup=_draft_keyboard(draft.id),
        disable_web_page_preview=True,
    )


async def _callback_handler(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    cfg: Config = ctx.application.bot_data["cfg"]
    query = update.callback_query
    if query is None:
        return
    if not _is_authorized(update, cfg.allowed_tg_user_id):
        await query.answer("Not authorized.")
        return

    data = query.data or ""
    action, _, payload = data.partition(":")
    await query.answer()

    if action in {"s", "r", "e", "x"}:
        await _draft_action(update, ctx, action, payload)
    elif action == "D":
        await _confirm_delete(update, ctx, payload)
    elif action == "X":
        await query.edit_message_text("Delete cancelled.")
    else:
        await query.edit_message_text(f"Unknown action: {action}")


async def _draft_action(
    update: Update, ctx: ContextTypes.DEFAULT_TYPE, action: str, draft_id: str
) -> None:
    query = update.callback_query
    drafts: DraftStore = ctx.application.bot_data["drafts"]
    draft = drafts.get(draft_id)
    if not draft:
        await query.edit_message_text("Draft expired. Send the link again.")
        return

    if action == "s":
        await _save_draft(update, ctx, draft)
    elif action == "r":
        await _reparse_draft(update, ctx, draft)
    elif action == "e":
        ctx.chat_data["awaiting_desc_for"] = draft_id
        current = draft.extraction.description or "(none)"
        await query.edit_message_text(
            "Send the new description (or /cancel).\n\n"
            f"<b>Current:</b>\n{html.escape(current)}",
            parse_mode=ParseMode.HTML,
        )
    elif action == "x":
        drafts.discard(draft_id)
        await query.edit_message_text("Draft cancelled.")


async def _save_draft(
    update: Update, ctx: ContextTypes.DEFAULT_TYPE, draft: Draft
) -> None:
    query = update.callback_query
    db: Database = ctx.application.bot_data["db"]
    drafts: DraftStore = ctx.application.bot_data["drafts"]

    existing = await db.get_by_url(draft.url)
    if existing:
        await query.edit_message_text(
            f"Already saved (#{existing.id}). Aborting save."
        )
        drafts.discard(draft.id)
        return

    await query.edit_message_text("Saving to Neon ...")
    e = draft.extraction
    page = draft.page
    # Page-level extra (e.g. parsed Instagram fields) is ground truth and
    # overrides any same-keyed values the LLM produced.
    merged_extra = {**(e.extra or {}), **(page.extra or {})}
    author = e.author or (page.extra or {}).get("owner")
    row = await db.insert(
        url=draft.url,
        final_url=page.final_url,
        domain=page.domain,
        source=draft.source,
        title=e.title or page.title,
        author=author,
        description=e.description,
        tags=e.tags,
        language=e.language,
        content=page.content,
        extra=merged_extra,
    )
    drafts.discard(draft.id)
    await query.edit_message_text(
        f"Saved <b>#{row.id}</b> {html.escape(row.title or row.url)}\n"
        f"Use /show {row.id} for details.",
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
    )


async def _reparse_draft(
    update: Update, ctx: ContextTypes.DEFAULT_TYPE, draft: Draft
) -> None:
    query = update.callback_query
    llm: LLMClient = ctx.application.bot_data["llm"]
    drafts: DraftStore = ctx.application.bot_data["drafts"]
    await query.edit_message_text("Re-running LLM extraction ...")

    extraction = await llm.extract(
        url=draft.page.final_url or draft.url,
        source=draft.source,
        title=draft.page.title,
        content=draft.page.content,
    )
    drafts.update(draft.id, extraction=extraction)
    refreshed = drafts.get(draft.id)
    await query.edit_message_text(
        _format_preview(refreshed),
        parse_mode=ParseMode.HTML,
        reply_markup=_draft_keyboard(refreshed.id),
        disable_web_page_preview=True,
    )


async def _confirm_delete(
    update: Update, ctx: ContextTypes.DEFAULT_TYPE, link_id_str: str
) -> None:
    query = update.callback_query
    db: Database = ctx.application.bot_data["db"]
    try:
        link_id = int(link_id_str)
    except ValueError:
        await query.edit_message_text("Bad id.")
        return
    ok = await db.delete(link_id)
    await query.edit_message_text(
        f"Deleted #{link_id}." if ok else f"#{link_id} not found."
    )


def build_application(cfg: Config, *, db: Database, llm: LLMClient) -> Application:
    app: Application = (
        ApplicationBuilder()
        .token(cfg.telegram_bot_token)
        .concurrent_updates(True)
        .build()
    )
    app.bot_data["cfg"] = cfg
    app.bot_data["db"] = db
    app.bot_data["llm"] = llm
    app.bot_data["drafts"] = DraftStore()

    app.add_handler(CommandHandler(["start", "help"], _start_handler))
    app.add_handler(CommandHandler("cancel", _cancel_command))
    app.add_handler(CommandHandler("list", _list_command))
    app.add_handler(CommandHandler("show", _show_command))
    app.add_handler(CommandHandler("find", _find_command))
    app.add_handler(CommandHandler("delete", _delete_command))
    app.add_handler(CallbackQueryHandler(_callback_handler))
    app.add_handler(
        MessageHandler(
            (filters.TEXT | filters.CAPTION) & ~filters.COMMAND,
            _text_handler,
        )
    )
    return app
