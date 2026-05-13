"""Telegram bot entrypoint with confirm-before-create flow + slash commands.

Flow on a shared link:
    user sends URL  ->  bot fetches + builds brief  ->  preview message with
    inline buttons [Create] [Edit name] [Regen] [Cancel]
    -> bot acts on the chosen button.

Slash commands:
    /start, /help          welcome message
    /list                  10 most recently pushed private repos
    /delete <name>         deletes a private repo (with confirm button)
    /rename <old> <new>    renames a repo
    /regen <name>          re-fetches the repo's source URL and rewrites MONETIZATION.md
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone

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

from .config import Config, ConfigError, load_config
from .drafts import Draft, DraftStore
from .github_client import GitHubClient, GitHubError
from .link_processor import FetchedPage, extract_urls, fetch_page
from .llm import LLMClient
from .naming import derive_base_name
from .templates import build_preview_text, build_readme

log = logging.getLogger(__name__)

HELP_TEXT = (
    "<b>tg-fetcher</b> - share links, get private repos with monetization briefs.\n\n"
    "<b>How it works</b>\n"
    "Send a URL. I'll fetch it, draft a monetization brief, and show a preview. "
    "You confirm before anything is committed to GitHub.\n\n"
    "<b>Commands</b>\n"
    "/list - 10 most recently pushed private repos\n"
    "/delete &lt;name&gt; - delete a private repo (with confirm)\n"
    "/rename &lt;old&gt; &lt;new&gt; - rename a repo\n"
    "/regen &lt;name&gt; - regenerate MONETIZATION.md from the repo's source URL\n"
    "/cancel - clear any pending action (e.g. waiting for a new name)"
)


def _setup_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("telegram").setLevel(logging.INFO)


def _is_authorized(update: Update, allowed_id: int) -> bool:
    user = update.effective_user
    return bool(user and user.id == allowed_id)


def _draft_keyboard(draft_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("Create", callback_data=f"c:{draft_id}"),
                InlineKeyboardButton("Edit name", callback_data=f"n:{draft_id}"),
            ],
            [
                InlineKeyboardButton("Regen brief", callback_data=f"r:{draft_id}"),
                InlineKeyboardButton("Cancel", callback_data=f"x:{draft_id}"),
            ],
        ]
    )


def _delete_keyboard(name: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("Confirm delete", callback_data=f"D:{name}"),
                InlineKeyboardButton("Cancel", callback_data=f"X:{name}"),
            ]
        ]
    )


async def _start_handler(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    cfg: Config = ctx.application.bot_data["cfg"]
    if not _is_authorized(update, cfg.allowed_tg_user_id):
        return
    await update.effective_message.reply_html(HELP_TEXT, disable_web_page_preview=True)


async def _cancel_command(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    cfg: Config = ctx.application.bot_data["cfg"]
    if not _is_authorized(update, cfg.allowed_tg_user_id):
        return
    ctx.chat_data.pop("awaiting_rename_for", None)
    await update.effective_message.reply_text("Cleared pending action.")


async def _list_command(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    cfg: Config = ctx.application.bot_data["cfg"]
    if not _is_authorized(update, cfg.allowed_tg_user_id):
        return
    gh: GitHubClient = ctx.application.bot_data["gh"]
    msg = update.effective_message

    try:
        repos = await gh.list_recent(limit=10)
    except GitHubError as exc:
        await msg.reply_text(f"List failed: {exc}")
        return

    if not repos:
        await msg.reply_text("No private repos found.")
        return

    lines = ["<b>Recent private repos</b>"]
    for r in repos:
        desc = (r.description or "").strip()
        desc = (desc[:80] + "...") if len(desc) > 80 else desc
        lines.append(
            f"- <a href=\"{r.html_url}\">{r.name}</a>"
            f"  <i>{r.pushed_at}</i>"
            + (f"\n  {desc}" if desc else "")
        )
    await msg.reply_html("\n".join(lines), disable_web_page_preview=True)


async def _delete_command(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    cfg: Config = ctx.application.bot_data["cfg"]
    if not _is_authorized(update, cfg.allowed_tg_user_id):
        return
    msg = update.effective_message
    if not ctx.args:
        await msg.reply_text("Usage: /delete <repo-name>")
        return
    name = ctx.args[0].strip()
    await msg.reply_html(
        f"Delete <code>{name}</code>? This is irreversible.",
        reply_markup=_delete_keyboard(name),
    )


async def _rename_command(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    cfg: Config = ctx.application.bot_data["cfg"]
    if not _is_authorized(update, cfg.allowed_tg_user_id):
        return
    gh: GitHubClient = ctx.application.bot_data["gh"]
    msg = update.effective_message
    if len(ctx.args) != 2:
        await msg.reply_text("Usage: /rename <old-name> <new-name>")
        return
    old, new = ctx.args
    try:
        url = await gh.rename_repo(old, new)
    except GitHubError as exc:
        await msg.reply_text(f"Rename failed: {exc}")
        return
    await msg.reply_html(
        f"Renamed to <a href=\"{url}\">{new}</a>",
        disable_web_page_preview=True,
    )


async def _regen_command(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    cfg: Config = ctx.application.bot_data["cfg"]
    if not _is_authorized(update, cfg.allowed_tg_user_id):
        return
    gh: GitHubClient = ctx.application.bot_data["gh"]
    llm: LLMClient = ctx.application.bot_data["llm"]
    msg = update.effective_message
    if not ctx.args:
        await msg.reply_text("Usage: /regen <repo-name>")
        return

    name = ctx.args[0].strip()
    status = await msg.reply_text(f"Regenerating MONETIZATION.md for {name} ...")

    try:
        source_url = await gh.get_source_url(name)
    except GitHubError as exc:
        await status.edit_text(f"Could not read repo README: {exc}")
        return
    if not source_url:
        await status.edit_text(
            f"No 'Source URL' found in README of {name}. "
            "Was it created by tg-fetcher?"
        )
        return

    page = await fetch_page(source_url)
    monetization_md = await llm.monetization_brief(
        url=page.final_url or source_url,
        title=page.title,
        content=page.content,
    )

    try:
        url = await gh.update_monetization(name, monetization_md)
    except GitHubError as exc:
        await status.edit_text(f"Update failed: {exc}")
        return

    await status.edit_text(
        f"Regenerated <a href=\"{url}\">{name}</a>",
        parse_mode=ParseMode.HTML,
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

    pending_draft_id = ctx.chat_data.get("awaiting_rename_for")
    if pending_draft_id:
        await _apply_pending_rename(update, ctx, pending_draft_id)
        return

    text = message.text or message.caption or ""
    urls = extract_urls(text)
    if not urls:
        await message.reply_text(
            "No URL found. Send a link, or use a command (try /help)."
        )
        return

    for url in urls:
        try:
            await _build_draft_preview(update, ctx, url)
        except Exception:  # noqa: BLE001
            log.exception("Draft pipeline crashed for url=%s", url)
            try:
                await message.reply_text(f"Failed to build preview for {url}. Check logs.")
            except Exception:  # noqa: BLE001
                pass


async def _apply_pending_rename(
    update: Update, ctx: ContextTypes.DEFAULT_TYPE, draft_id: str
) -> None:
    drafts: DraftStore = ctx.application.bot_data["drafts"]
    msg = update.effective_message
    new_name = (msg.text or "").strip()
    ctx.chat_data.pop("awaiting_rename_for", None)

    draft = drafts.get(draft_id)
    if not draft:
        await msg.reply_text("That draft expired. Send the link again.")
        return

    new_name = _sanitize_name(new_name)
    if not new_name:
        await msg.reply_text("Invalid name. Draft kept; send another name or /cancel.")
        ctx.chat_data["awaiting_rename_for"] = draft_id
        return

    drafts.update(draft_id, name=new_name)
    await msg.reply_html(
        build_preview_text(
            url=draft.url,
            title=draft.page.title,
            name=new_name,
            monetization_md=draft.monetization_md,
        ),
        reply_markup=_draft_keyboard(draft_id),
        disable_web_page_preview=True,
    )


async def _build_draft_preview(
    update: Update, ctx: ContextTypes.DEFAULT_TYPE, url: str
) -> None:
    llm: LLMClient = ctx.application.bot_data["llm"]
    drafts: DraftStore = ctx.application.bot_data["drafts"]
    message = update.effective_message

    status = await message.reply_text(f"Working on {url} ...")

    page: FetchedPage = await fetch_page(url)
    if page.error:
        log.warning("Fetch error for %s: %s", url, page.error)

    base_name = derive_base_name(page.title, page.final_url or url)
    monetization_md = await llm.monetization_brief(
        url=page.final_url or url, title=page.title, content=page.content
    )

    draft = drafts.add(
        url=url,
        page=page,
        name=base_name,
        monetization_md=monetization_md,
    )

    await status.edit_text(
        build_preview_text(
            url=url,
            title=page.title,
            name=base_name,
            monetization_md=monetization_md,
        ),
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
        await query.answer("Not authorized.", show_alert=False)
        return

    data = query.data or ""
    action, _, payload = data.partition(":")
    await query.answer()

    if action in {"c", "n", "r", "x"}:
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

    if action == "c":
        await _create_from_draft(update, ctx, draft)
    elif action == "n":
        ctx.chat_data["awaiting_rename_for"] = draft_id
        await query.edit_message_text(
            f"Send the new repo name (current: <code>{draft.name}</code>) "
            "or /cancel.",
            parse_mode=ParseMode.HTML,
        )
    elif action == "r":
        await _regen_draft(update, ctx, draft)
    elif action == "x":
        drafts.discard(draft_id)
        await query.edit_message_text("Draft cancelled.")


async def _create_from_draft(
    update: Update, ctx: ContextTypes.DEFAULT_TYPE, draft: Draft
) -> None:
    query = update.callback_query
    gh: GitHubClient = ctx.application.bot_data["gh"]
    drafts: DraftStore = ctx.application.bot_data["drafts"]

    await query.edit_message_text(
        f"Creating <code>{draft.name}</code> on GitHub ...",
        parse_mode=ParseMode.HTML,
    )

    readme_md = build_readme(
        title=draft.page.title or draft.url,
        url=draft.url,
        final_url=draft.page.final_url,
        domain=draft.page.domain,
        captured_at=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        summary=_summary_block(draft.page),
    )
    description = (draft.page.title or draft.page.domain or "Shared link")[:200]

    try:
        result = await gh.create_repo_with_files(
            base_name=draft.name,
            readme_md=readme_md,
            monetization_md=draft.monetization_md,
            description=description,
        )
    except GitHubError as exc:
        log.exception("GitHub creation failed")
        await query.edit_message_text(f"GitHub error: {exc}")
        return

    drafts.discard(draft.id)
    await query.edit_message_text(
        f"Created <a href=\"{result.repo_url}\">{result.repo_name}</a> for {draft.url}",
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
    )


async def _regen_draft(
    update: Update, ctx: ContextTypes.DEFAULT_TYPE, draft: Draft
) -> None:
    query = update.callback_query
    llm: LLMClient = ctx.application.bot_data["llm"]
    drafts: DraftStore = ctx.application.bot_data["drafts"]

    await query.edit_message_text("Regenerating brief ...")
    monetization_md = await llm.monetization_brief(
        url=draft.page.final_url or draft.url,
        title=draft.page.title,
        content=draft.page.content,
    )
    drafts.update(draft.id, monetization_md=monetization_md)

    await query.edit_message_text(
        build_preview_text(
            url=draft.url,
            title=draft.page.title,
            name=draft.name,
            monetization_md=monetization_md,
        ),
        parse_mode=ParseMode.HTML,
        reply_markup=_draft_keyboard(draft.id),
        disable_web_page_preview=True,
    )


async def _confirm_delete(
    update: Update, ctx: ContextTypes.DEFAULT_TYPE, name: str
) -> None:
    query = update.callback_query
    gh: GitHubClient = ctx.application.bot_data["gh"]
    await query.edit_message_text(f"Deleting {name} ...")
    try:
        await gh.delete_repo(name)
    except GitHubError as exc:
        await query.edit_message_text(f"Delete failed: {exc}")
        return
    await query.edit_message_text(f"Deleted {name}.")


def _summary_block(page: FetchedPage) -> str:
    if page.error:
        return f"_Could not fetch page content: `{page.error}`._"
    if not page.content:
        return "_No readable content extracted._"
    snippet = page.content.strip().splitlines()
    head = "\n".join(snippet[:30])
    if len(page.content) > len(head):
        head += "\n\n..."
    return head


def _sanitize_name(name: str) -> str:
    name = name.strip()
    allowed = []
    for ch in name:
        if ch.isalnum() or ch in "-_.":
            allowed.append(ch)
        elif ch == " ":
            allowed.append("-")
    cleaned = "".join(allowed).strip("-")
    return cleaned[:90]


def build_application(cfg: Config) -> Application:
    app: Application = (
        ApplicationBuilder()
        .token(cfg.telegram_bot_token)
        .concurrent_updates(True)
        .build()
    )
    app.bot_data["cfg"] = cfg
    app.bot_data["llm"] = LLMClient(cfg)
    app.bot_data["gh"] = GitHubClient(cfg)
    app.bot_data["drafts"] = DraftStore()

    app.add_handler(CommandHandler(["start", "help"], _start_handler))
    app.add_handler(CommandHandler("cancel", _cancel_command))
    app.add_handler(CommandHandler("list", _list_command))
    app.add_handler(CommandHandler("delete", _delete_command))
    app.add_handler(CommandHandler("rename", _rename_command))
    app.add_handler(CommandHandler("regen", _regen_command))
    app.add_handler(CallbackQueryHandler(_callback_handler))
    app.add_handler(
        MessageHandler(
            (filters.TEXT | filters.CAPTION) & ~filters.COMMAND,
            _text_handler,
        )
    )
    return app


def main() -> None:
    _setup_logging()
    try:
        cfg = load_config()
    except ConfigError as exc:
        log.error("Config error: %s", exc)
        raise SystemExit(2)

    app = build_application(cfg)
    log.info(
        "Bot starting; allowed_tg_user_id=%s, gh_user=%s, model=%s",
        cfg.allowed_tg_user_id,
        cfg.github_username,
        cfg.openrouter_model,
    )
    app.run_polling(allowed_updates=Update.ALL_TYPES, drop_pending_updates=True)


if __name__ == "__main__":
    main()
