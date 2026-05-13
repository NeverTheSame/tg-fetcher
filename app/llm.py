"""LLM-based structured extractor for shared links.

The LLM is asked to return strict JSON matching the DB schema. We validate
shape and coerce types defensively because OpenRouter routes through different
backends and JSON-mode support varies.
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from typing import Any

from openai import AsyncOpenAI

from .config import Config

log = logging.getLogger(__name__)


SYSTEM_PROMPT = """You extract structured metadata from web pages.
Output ONLY a single JSON object, no commentary, no code fences.
Be specific. Use null when a field is genuinely unknown rather than guessing.
Keep description to 1-3 sentences. Tags lowercase, kebab-case, max 10."""


USER_PROMPT_TEMPLATE = """Source URL: {url}
Detected source platform: {source}
Page title: {title}
Page content (may be truncated):
---
{content}
---

Return JSON with exactly these keys:
{{
  "title": string|null,            // canonical/cleaned title
  "author": string|null,           // person, org, repo owner, or handle
  "description": string|null,      // 1-3 sentence normalized summary
  "tags": [string],                // 0-10 lowercase kebab-case topical tags
  "language": string|null,         // ISO code if known (e.g. "en"), or programming language for code repos
  "extra": object                  // source-specific fields, free form, e.g. for github: {{"repo":"owner/name","stars":123,"primary_language":"python"}}
}}
"""


@dataclass
class Extraction:
    title: str | None
    author: str | None
    description: str | None
    tags: list[str]
    language: str | None
    extra: dict[str, Any]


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

    async def extract(
        self,
        *,
        url: str,
        source: str,
        title: str | None,
        content: str | None,
    ) -> Extraction:
        prompt = USER_PROMPT_TEMPLATE.format(
            url=url,
            source=source,
            title=title or "(no title extracted)",
            content=(content or "(no readable content extracted)").strip(),
        )
        try:
            resp = await asyncio.wait_for(
                self._client.chat.completions.create(
                    model=self._model,
                    messages=[
                        {"role": "system", "content": SYSTEM_PROMPT},
                        {"role": "user", "content": prompt},
                    ],
                    temperature=0.2,
                    max_tokens=900,
                    response_format={"type": "json_object"},
                ),
                timeout=90.0,
            )
        except Exception:  # noqa: BLE001
            log.exception("LLM extraction failed; using empty result")
            return _empty(title)

        raw = (resp.choices[0].message.content or "").strip() if resp.choices else ""
        return _parse(raw, fallback_title=title)


def _empty(title: str | None) -> Extraction:
    return Extraction(
        title=title,
        author=None,
        description=None,
        tags=[],
        language=None,
        extra={},
    )


def _parse(raw: str, *, fallback_title: str | None) -> Extraction:
    if not raw:
        return _empty(fallback_title)
    text = raw.strip()
    if text.startswith("```"):
        text = text.strip("`")
        first_nl = text.find("\n")
        if first_nl != -1:
            text = text[first_nl + 1 :]
        text = text.strip("`").strip()
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        log.warning("LLM returned non-JSON: %s", text[:200])
        return _empty(fallback_title)

    if not isinstance(data, dict):
        return _empty(fallback_title)

    tags_raw = data.get("tags") or []
    tags: list[str] = []
    if isinstance(tags_raw, list):
        for t in tags_raw:
            if isinstance(t, str) and t.strip():
                tags.append(t.strip().lower()[:50])
        tags = tags[:10]

    extra_raw = data.get("extra")
    extra = extra_raw if isinstance(extra_raw, dict) else {}

    return Extraction(
        title=_str_or_none(data.get("title")) or fallback_title,
        author=_str_or_none(data.get("author")),
        description=_str_or_none(data.get("description")),
        tags=tags,
        language=_str_or_none(data.get("language")),
        extra=extra,
    )


def _str_or_none(v: Any) -> str | None:
    if v is None:
        return None
    if isinstance(v, str):
        s = v.strip()
        return s or None
    return str(v)
