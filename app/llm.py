"""OpenRouter client wrapper using the OpenAI Python SDK."""

from __future__ import annotations

import asyncio
import logging

from openai import AsyncOpenAI

from .config import Config
from .templates import SYSTEM_PROMPT, build_user_prompt

log = logging.getLogger(__name__)


class LLMClient:
    def __init__(self, cfg: Config) -> None:
        self._client = AsyncOpenAI(
            api_key=cfg.openrouter_api_key,
            base_url=cfg.openrouter_base_url,
            default_headers={
                "HTTP-Referer": "https://github.com/",
                "X-Title": "tg-fetcher",
            },
        )
        self._model = cfg.openrouter_model

    async def monetization_brief(
        self,
        *,
        url: str,
        title: str | None,
        content: str | None,
    ) -> str:
        prompt = build_user_prompt(url, title, content)
        try:
            resp = await asyncio.wait_for(
                self._client.chat.completions.create(
                    model=self._model,
                    messages=[
                        {"role": "system", "content": SYSTEM_PROMPT},
                        {"role": "user", "content": prompt},
                    ],
                    temperature=0.7,
                    max_tokens=1200,
                ),
                timeout=90.0,
            )
        except Exception as exc:  # noqa: BLE001
            log.exception("LLM call failed")
            return _fallback_markdown(url, title, exc)

        if not resp.choices or not resp.choices[0].message.content:
            return _fallback_markdown(url, title, RuntimeError("empty completion"))

        return resp.choices[0].message.content.strip()


def _fallback_markdown(url: str, title: str | None, exc: Exception) -> str:
    return (
        "# Monetization Brief\n\n"
        "_LLM analysis failed; this is a stub. Edit me by hand._\n\n"
        f"- URL: {url}\n"
        f"- Title: {title or '(none)'}\n"
        f"- Error: `{exc}`\n"
    )
