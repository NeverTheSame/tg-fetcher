"""Telegram bot entrypoint. Long-polls Telegram, processes shared links."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone

from telegram import Update
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from .config import Config, ConfigError, load_config
from .github_client import GitHubClient, GitHubError
from .link_processor import FetchedPage, extract_urls, fetch_page
from .llm import LLMClient
from .naming import derive_base_name
from .templates import build_readme

log = logging.getLogger(__name__)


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


async def _start_handler(update: Update, _ctx: ContextTypes.DEFAULT_TYPE) -> None:
    cfg: Config = _ctx.application.bot_data["cfg"]
    if not _is_authorized(update, cfg.allowed_tg_user_id):
        return
    await update.effective_message.reply_text(
        "Send me a link. I'll create a private GitHub repo with a monetization brief."
    )


async def _message_handler(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    cfg: Config = ctx.application.bot_data["cfg"]
    llm: LLMClient = ctx.application.bot_data["llm"]
    gh: GitHubClient = ctx.application.bot_data["gh"]

    if not _is_authorized(update, cfg.allowed_tg_user_id):
        log.warning(
            "Ignoring message from unauthorized user_id=%s",
            update.effective_user.id if update.effective_user else None,
        )
        return

    message = update.effective_message
    if message is None:
        return

    text = message.text or message.caption or ""
    urls = extract_urls(text)
    if not urls:
        await message.reply_text("No URL found in your message.")
        return

    for url in urls:
        try:
            await _process_one(message, url, llm, gh)
        except Exception:  # noqa: BLE001
            log.exception("Pipeline crashed for url=%s", url)
            try:
                await message.reply_text(f"Failed to process {url}. Check logs.")
            except Exception:  # noqa: BLE001
                pass


async def _process_one(
    message,
    url: str,
    llm: LLMClient,
    gh: GitHubClient,
) -> None:
    status = await message.reply_text(f"Working on {url} ...")

    page: FetchedPage = await fetch_page(url)

    if page.error:
        log.warning("Fetch error for %s: %s", url, page.error)

    title = page.title or _fallback_title(url)
    base_name = derive_base_name(page.title, page.final_url or url)

    summary = _summary_block(page)

    monetization_task = asyncio.create_task(
        llm.monetization_brief(url=page.final_url or url, title=page.title, content=page.content)
    )
    monetization_md = await monetization_task

    readme_md = build_readme(
        title=title,
        url=url,
        final_url=page.final_url,
        domain=page.domain,
        captured_at=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        summary=summary,
    )

    description = (page.title or page.domain or "Shared link")[:200]

    try:
        result = await gh.create_repo_with_files(
            base_name=base_name,
            readme_md=readme_md,
            monetization_md=monetization_md,
            description=description,
        )
    except GitHubError as exc:
        log.exception("GitHub creation failed")
        await status.edit_text(f"GitHub error for {url}:\n{exc}")
        return

    await status.edit_text(
        f"Created <a href=\"{result.repo_url}\">{result.repo_name}</a> for {url}",
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
    )


def _fallback_title(url: str) -> str:
    return url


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

    app.add_handler(CommandHandler("start", _start_handler))
    app.add_handler(CommandHandler("help", _start_handler))
    app.add_handler(
        MessageHandler(
            (filters.TEXT | filters.CAPTION) & ~filters.COMMAND,
            _message_handler,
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
