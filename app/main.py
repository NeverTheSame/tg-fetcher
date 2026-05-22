"""Entrypoint: runs the Telegram bot and the aiohttp web UI in one event loop."""

from __future__ import annotations

import asyncio
import logging
import signal

from aiohttp import web
from dotenv import load_dotenv
from telegram import Update

from .bot import build_application
from .config import ConfigError, load_config
from .db import Database
from .llm import LLMClient
from .web import build_web_app

log = logging.getLogger(__name__)


# Load .env if present (local dev). In production (Fly) env vars come from the
# platform; load_dotenv with override=False is a no-op when the var already exists.
load_dotenv(override=False)


def _setup_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("aiohttp.access").setLevel(logging.INFO)


async def _run() -> None:
    cfg = load_config()
    db = Database(cfg.database_url)
    await db.connect()
    log.info(
        "Bot starting; allowed_tg_user_id=%s, model=%s, web_port=%s",
        cfg.allowed_tg_user_id,
        cfg.openrouter_model,
        cfg.web_port,
    )

    llm = LLMClient(cfg)
    tg_app = build_application(cfg, db=db, llm=llm)
    web_app = build_web_app(cfg, db)

    runner = web.AppRunner(web_app)
    await runner.setup()
    site = web.TCPSite(runner, host="0.0.0.0", port=cfg.web_port)
    await site.start()
    log.info("Web UI listening on 0.0.0.0:%s", cfg.web_port)

    await tg_app.initialize()
    await tg_app.start()
    await tg_app.updater.start_polling(
        allowed_updates=Update.ALL_TYPES,
        drop_pending_updates=True,
    )
    log.info("Telegram bot polling started.")

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    try:
        await stop_event.wait()
    finally:
        log.info("Shutting down ...")
        try:
            await tg_app.updater.stop()
        except Exception:  # noqa: BLE001
            log.exception("updater.stop failed")
        try:
            await tg_app.stop()
            await tg_app.shutdown()
        except Exception:  # noqa: BLE001
            log.exception("tg shutdown failed")
        try:
            await runner.cleanup()
        except Exception:  # noqa: BLE001
            log.exception("web runner cleanup failed")
        await db.close()


def main() -> None:
    _setup_logging()
    try:
        asyncio.run(_run())
    except ConfigError as exc:
        log.error("Config error: %s", exc)
        raise SystemExit(2)


if __name__ == "__main__":
    main()
