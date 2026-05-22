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
    web_ui_user: str | None
    web_ui_password: str | None
    web_port: int = 8080
    openrouter_base_url: str = "https://openrouter.ai/api/v1"
    # Instagram pipeline (all optional; pipeline degrades gracefully without them).
    ig_sessionid: str | None = None
    ig_username: str | None = None
    # Multimodal model on OpenRouter, used for Instagram posts/reels.
    # Must accept text + image + audio input in a single chat-completions call.
    # google/gemini-2.5-flash is the recommended default (cheap, fast, native audio).
    ig_model: str = "google/gemini-2.5-flash"
    # Cheap (ideally free) text models on OpenRouter used to rewrite the raw
    # multimodal extraction into a clean user-facing description. List of model
    # ids tried in order — first non-rate-limited one wins. Free tiers are
    # heavily throttled so we keep multiple upstream providers in the chain.
    summary_models: tuple[str, ...] = (
        "deepseek/deepseek-v4-flash:free",
        "meta-llama/llama-3.3-70b-instruct:free",
        "qwen/qwen3-next-80b-a3b-instruct:free",
        "nousresearch/hermes-3-llama-3.1-405b:free",
    )

    @property
    def web_auth_enabled(self) -> bool:
        return bool(self.web_ui_user and self.web_ui_password)


def _optional(name: str) -> str | None:
    v = os.environ.get(name, "").strip()
    return v or None


def _parse_models(raw: str, *, default: tuple[str, ...]) -> tuple[str, ...]:
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    return tuple(parts) if parts else default


def load_config() -> Config:
    return Config(
        telegram_bot_token=_require("TELEGRAM_BOT_TOKEN"),
        allowed_tg_user_id=_require_int("ALLOWED_TG_USER_ID"),
        database_url=_require("DATABASE_URL"),
        openrouter_api_key=_require("OPENROUTER_API_KEY"),
        openrouter_model=os.environ.get("OPENROUTER_MODEL", "openai/gpt-4o-mini").strip()
        or "openai/gpt-4o-mini",
        web_ui_user=_optional("WEB_UI_USER"),
        web_ui_password=_optional("WEB_UI_PASSWORD"),
        web_port=int(os.environ.get("PORT", "8080")),
        ig_sessionid=_optional("IG_SESSIONID"),
        ig_username=_optional("IG_USERNAME"),
        ig_model=os.environ.get("IG_MODEL", "google/gemini-2.5-flash").strip()
        or "google/gemini-2.5-flash",
        summary_models=_parse_models(
            os.environ.get("SUMMARY_MODELS")
            or os.environ.get("SUMMARY_MODEL")
            or "",
            default=(
                "deepseek/deepseek-v4-flash:free",
                "meta-llama/llama-3.3-70b-instruct:free",
                "qwen/qwen3-next-80b-a3b-instruct:free",
                "nousresearch/hermes-3-llama-3.1-405b:free",
            ),
        ),
    )
