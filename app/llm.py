"""LLM-based structured extractor for shared links.

The LLM is asked to return strict JSON matching the DB schema. We validate
shape and coerce types defensively because OpenRouter routes through different
backends and JSON-mode support varies.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
from dataclasses import dataclass
from typing import Any

from langchain_core.callbacks import AsyncCallbackHandler
from langchain_core.output_parsers import StrOutputParser
from langchain_core.prompts import ChatPromptTemplate
from langchain_openai import ChatOpenAI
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


IG_SYSTEM_PROMPT = """You analyze Instagram posts and reels, especially technical
how-tos about AI / software / tools. You receive (in this order): the caption and
post metadata, the post's audio (if a video), and several sampled keyframes from
the video as images. Use ALL of these signals together — on-screen text in frames
(code snippets, URLs, product names) is often the most valuable signal.

Return ONLY a single JSON object. No commentary, no code fences. Use null when a
field is genuinely unknown rather than guessing."""


IG_USER_PROMPT_TEMPLATE = """Instagram URL: {url}
Author (handle): {author}
Post type: {typename} (is_video={is_video})

Caption:
---
{caption}
---

URLs detected in the caption: {caption_urls}

{audio_note}The attached images are evenly-spaced keyframes from the video (or
stills from the post if it is an image / carousel). Read any visible on-screen
text carefully — code snippets, URLs, product names are the most valuable signal.

Return JSON with exactly these keys:
{{
  "title": string|null,            // a short, specific title for this post (NOT just the first line of caption if a better one exists)
  "author": string|null,           // the IG handle, e.g. "@someone"
  "description": null,             // LEAVE THIS null. A second pass will write the user-facing description.
  "tags": [string],                // 0-10 lowercase kebab-case topical tags (e.g. "ai", "rag", "n8n", "prompt-engineering")
  "language": string|null,         // ISO code of the spoken/written content (e.g. "en", "ru")
  "extra": {{
    "summary_long": string|null,     // 1-2 paragraph factual summary of what the post is and what the viewer learns
    "key_takeaways": [string],       // 2-6 concise bullets of the most important points
    "urls_mentioned": [string],      // ALL urls / domains / sites mentioned in caption or visible on-screen (include even bare domains like "rev.com")
    "transcript_full": string|null   // verbatim transcript of spoken audio (if a video). Keep punctuation, no timestamps.
  }}
}}
"""


SUMMARY_SYSTEM_PROMPT = """You write tight, scannable descriptions of saved
content for a personal knowledge base. The user re-reads these months later, so
clarity and specifics matter more than style. Output plain text only, no
markdown headings, no JSON, no preamble."""


SUMMARY_USER_PROMPT_TEMPLATE = """You are rewriting the structured analysis of an
Instagram post into a single description that the user will see when browsing
their saved entries. This description REPLACES the user's "saved messages" — it
must capture what made this post worth saving so they don't have to re-watch it.

Post: {url}
Author: {author}

Raw structured analysis (already extracted by a multimodal model):
SUMMARY:
{summary_long}

KEY_TAKEAWAYS:
{key_takeaways}

URLS_MENTIONED:
{urls_mentioned}

TRANSCRIPT (may be empty):
{transcript}

Produce a description in EXACTLY this plain-text format (no markdown headings):

<one-line hook: what this post is about, who would care, the concrete value. <= 160 chars.>

Key points:
• <takeaway 1, specific and concrete>
• <takeaway 2>
• <takeaway 3>
(2-6 bullets total; drop fluff; preserve numbers, tool names, model names verbatim)

Links:
- <url 1>
- <url 2>
(omit this whole section if URLS_MENTIONED is empty)

Rules:
- Do NOT invent facts not present in the inputs.
- Preserve URLs and brand/tool names verbatim, even if they're bare domains like "rev.com".
- No emojis. No hashtags. No "In this post…" phrasing. Just the substance.
- If transcript and summary disagree, prefer the transcript (it's verbatim).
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
        self._cfg = cfg
        self._client = AsyncOpenAI(
            api_key=cfg.openrouter_api_key,
            base_url=cfg.openrouter_base_url,
            default_headers={
                "HTTP-Referer": "https://github.com/",
                "X-Title": "tg-fetcher",
            },
        )
        self._model = cfg.openrouter_model
        self._ig_model = cfg.ig_model
        self._summary_models = tuple(cfg.summary_models)
        self._summary_chain = self._build_summary_chain()

    def _build_summary_chain(self):
        """Build a LangChain Runnable: prompt → ChatOpenAI(primary).with_fallbacks([...])
        → StrOutputParser. Each ChatOpenAI is tagged with its model id so the
        callback handler can report which one produced the final response.
        """
        def make_llm(model_id: str) -> ChatOpenAI:
            return ChatOpenAI(
                model=model_id,
                api_key=self._cfg.openrouter_api_key,
                base_url=self._cfg.openrouter_base_url,
                temperature=0.3,
                max_tokens=900,
                timeout=60,
                max_retries=0,
                default_headers={
                    "HTTP-Referer": "https://github.com/",
                    "X-Title": "tg-fetcher",
                },
            ).with_config(tags=[f"model:{model_id}"], run_name=model_id)

        chain_models = [*self._summary_models, self._ig_model]
        primary = make_llm(chain_models[0])
        fallbacks = [make_llm(m) for m in chain_models[1:]]
        llm = primary.with_fallbacks(fallbacks)

        prompt = ChatPromptTemplate.from_messages(
            [
                ("system", SUMMARY_SYSTEM_PROMPT),
                ("user", "{user_prompt}"),
            ]
        )
        return prompt | llm | StrOutputParser()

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

    async def extract_instagram(
        self,
        *,
        url: str,
        author: str | None,
        typename: str,
        is_video: bool,
        caption: str | None,
        caption_urls: list[str],
        audio_bytes: bytes | None,
        audio_format: str,
        images: list[bytes],
    ) -> Extraction:
        audio_note = (
            "Audio is attached as an input_audio part. Listen and transcribe it "
            "verbatim into transcript_full.\n\n"
            if audio_bytes else
            "No audio is available for this post.\n\n"
        )
        user_text = IG_USER_PROMPT_TEMPLATE.format(
            url=url,
            author=author or "(unknown)",
            typename=typename or "(unknown)",
            is_video=str(is_video).lower(),
            caption=(caption or "(no caption)").strip(),
            caption_urls=", ".join(caption_urls) if caption_urls else "(none detected)",
            audio_note=audio_note,
        )

        content_parts: list[dict[str, Any]] = [{"type": "text", "text": user_text}]
        if audio_bytes:
            audio_b64 = base64.b64encode(audio_bytes).decode("ascii")
            content_parts.append({
                "type": "input_audio",
                "input_audio": {
                    "data": audio_b64,
                    "format": audio_format,
                },
            })
        for img in images[:8]:
            b64 = base64.b64encode(img).decode("ascii")
            content_parts.append({
                "type": "image_url",
                "image_url": {"url": f"data:image/jpeg;base64,{b64}"},
            })

        try:
            resp = await asyncio.wait_for(
                self._client.chat.completions.create(
                    model=self._ig_model,
                    messages=[
                        {"role": "system", "content": IG_SYSTEM_PROMPT},
                        {"role": "user", "content": content_parts},
                    ],
                    temperature=0.2,
                    max_tokens=4000,
                    response_format={"type": "json_object"},
                ),
                timeout=240.0,
            )
        except Exception:  # noqa: BLE001
            log.exception("IG multimodal extraction failed; using empty result")
            return _empty(caption.splitlines()[0][:200] if caption else None)

        raw = (resp.choices[0].message.content or "").strip() if resp.choices else ""
        return _parse(raw, fallback_title=(caption.splitlines()[0][:200] if caption else None))

    async def format_ig_description(
        self,
        *,
        url: str,
        author: str | None,
        summary_long: str | None,
        key_takeaways: list[str],
        urls_mentioned: list[str],
        transcript: str | None,
    ) -> str | None:
        """Second-stage rewrite: turn the raw IG extraction into a scannable
        user-facing description (hook + bullets + links).

        Uses a cheap/free model on OpenRouter. Falls back to the IG model on
        failure, and finally to a deterministic local format so we always have
        something useful in the DB.
        """
        prompt = SUMMARY_USER_PROMPT_TEMPLATE.format(
            url=url,
            author=author or "(unknown)",
            summary_long=(summary_long or "(none)").strip(),
            key_takeaways="\n".join(f"- {t}" for t in key_takeaways) if key_takeaways else "(none)",
            urls_mentioned=", ".join(urls_mentioned) if urls_mentioned else "(none)",
            transcript=(transcript or "(none)").strip()[:6000],
        )

        # Run the LangChain Runnable with a callback handler that captures
        # which model in the fallback chain actually produced the response.
        tracker = _ModelUsedTracker()
        try:
            text = await self._summary_chain.ainvoke(
                {"user_prompt": prompt},
                config={"callbacks": [tracker]},
            )
        except Exception:  # noqa: BLE001
            log.warning("LangChain summary chain exhausted; using deterministic fallback", exc_info=True)
            return _fallback_description(summary_long, key_takeaways, urls_mentioned)

        text = (text or "").strip()
        if not text:
            log.info("Summary chain returned empty body; using deterministic fallback")
            return _fallback_description(summary_long, key_takeaways, urls_mentioned)

        log.info("Summary rewrite succeeded with %s", tracker.model_used or "unknown")
        return text


class _ModelUsedTracker(AsyncCallbackHandler):
    """Captures which model in a .with_fallbacks() chain produced the final
    successful response. LangChain fires on_llm_start once per attempted model
    and on_llm_end only for the one that succeeded — so the last on_llm_start
    paired with an on_llm_end is the winner.
    """

    def __init__(self) -> None:
        self.model_used: str | None = None
        self._pending: str | None = None

    async def on_llm_start(self, serialized, prompts, **kwargs):
        tags = kwargs.get("tags") or []
        for t in tags:
            if isinstance(t, str) and t.startswith("model:"):
                self._pending = t.split(":", 1)[1]
                return
        # Fallback: pull from invocation params
        inv = kwargs.get("invocation_params") or {}
        self._pending = inv.get("model") or inv.get("model_name")

    async def on_chat_model_start(self, serialized, messages, **kwargs):
        await self.on_llm_start(serialized, None, **kwargs)

    async def on_llm_end(self, response, **kwargs):
        if self._pending:
            self.model_used = self._pending


def _fallback_description(
    summary_long: str | None,
    key_takeaways: list[str],
    urls_mentioned: list[str],
) -> str | None:
    parts: list[str] = []
    if summary_long:
        first_sentence = summary_long.strip().split(". ")[0]
        parts.append(first_sentence.rstrip(".") + ".")
    if key_takeaways:
        parts.append("\nKey points:")
        parts.extend(f"• {t}" for t in key_takeaways[:6])
    if urls_mentioned:
        parts.append("\nLinks:")
        parts.extend(f"- {u}" for u in urls_mentioned)
    return "\n".join(parts) if parts else None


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
