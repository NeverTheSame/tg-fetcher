"""Runtime configuration loaded from environment variables.

Validation runs at import time so the process fails fast on missing secrets
rather than dying mid-pipeline on the first user message.
"""

from __future__ import annotations

import os
from dataclasses import dataclass


class ConfigError(RuntimeError):
    pass


def _require(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise ConfigError(f"Missing required environment variable: {name}")
    return value


def _require_int(name: str) -> int:
    raw = _require(name)
    try:
        return int(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be an integer, got: {raw!r}") from exc


@dataclass(frozen=True)
class Config:
    telegram_bot_token: str
    allowed_tg_user_id: int
    database_url: str
    openrouter_api_key: str
    openrouter_model: str
    web_ui_user: str
    web_ui_password: str
    web_port: int = 8080
    openrouter_base_url: str = "https://openrouter.ai/api/v1"


def load_config() -> Config:
    return Config(
        telegram_bot_token=_require("TELEGRAM_BOT_TOKEN"),
        allowed_tg_user_id=_require_int("ALLOWED_TG_USER_ID"),
        database_url=_require("DATABASE_URL"),
        openrouter_api_key=_require("OPENROUTER_API_KEY"),
        openrouter_model=os.environ.get("OPENROUTER_MODEL", "openai/gpt-4o-mini").strip()
        or "openai/gpt-4o-mini",
        web_ui_user=_require("WEB_UI_USER"),
        web_ui_password=_require("WEB_UI_PASSWORD"),
        web_port=int(os.environ.get("PORT", "8080")),
    )
