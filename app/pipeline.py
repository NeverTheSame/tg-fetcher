"""Source-aware fetch + extract pipeline.

Generic web links use the existing trafilatura path. Instagram URLs are routed
through the rich pipeline: instaloader metadata + (for videos) ffmpeg keyframe
sampling + Groq Whisper transcription + multimodal LLM extraction.

The result is always a (FetchedPage, source, Extraction) triple, so the bot's
draft / preview / save flow stays uniform.
"""

from __future__ import annotations

import asyncio
import logging

from .config import Config
from .instagram import fetch_instagram, post_to_extra
from .link_processor import FetchedPage, fetch_page
from .llm import Extraction, LLMClient
from .media import (
    VideoArtifacts,
    cleanup_workdir,
    process_video_blocking,
    sample_image_frames_blocking,
)
from .source_detect import detect_source

log = logging.getLogger(__name__)


async def fetch_and_extract(
    url: str, cfg: Config, llm: LLMClient
) -> tuple[FetchedPage, str, Extraction]:
    source = detect_source(url)
    if source == "instagram":
        return await _instagram_pipeline(url, cfg, llm)
    return await _generic_pipeline(url, llm)


async def _generic_pipeline(
    url: str, llm: LLMClient
) -> tuple[FetchedPage, str, Extraction]:
    page = await fetch_page(url)
    source = detect_source(page.final_url or url)
    extraction = await llm.extract(
        url=page.final_url or url,
        source=source,
        title=page.title,
        content=page.content,
    )
    return page, source, extraction


async def _instagram_pipeline(
    url: str, cfg: Config, llm: LLMClient
) -> tuple[FetchedPage, str, Extraction]:
    post = await fetch_instagram(url, cfg)
    if post.error:
        # Fall back to generic fetch so the user at least sees the URL was tried.
        page = FetchedPage(
            url=url,
            final_url=post.final_url or url,
            title=post.title,
            content=f"[instagram fetch failed: {post.error}]",
            error=post.error,
        )
        extraction = await llm.extract(
            url=page.final_url, source="instagram", title=page.title, content=page.content,
        )
        return page, "instagram", extraction

    page = FetchedPage(
        url=url,
        final_url=post.final_url,
        title=post.title,
        content=post.content,
    )

    artifacts: VideoArtifacts | None = None
    images_for_llm: list[bytes] = []
    workdir_to_clean: str | None = None
    try:
        if post.is_video and post.video_bytes:
            artifacts = await asyncio.to_thread(
                process_video_blocking, post.video_bytes
            )
            workdir_to_clean = artifacts.workdir
            images_for_llm = artifacts.frames
        elif post.image_urls:
            # Image / carousel: download a few stills and pass them straight to vision.
            raw_images = await _download_images(post.image_urls[:6])
            images_for_llm = await asyncio.to_thread(
                sample_image_frames_blocking, raw_images
            )

        audio_bytes = artifacts.audio_bytes if artifacts else None
        audio_format = artifacts.audio_format if artifacts else "mp3"

        extraction = await llm.extract_instagram(
            url=post.final_url,
            author=f"@{post.owner_username}" if post.owner_username else None,
            typename=post.typename,
            is_video=post.is_video,
            caption=post.caption,
            caption_urls=post.caption_urls,
            audio_bytes=audio_bytes,
            audio_format=audio_format,
            images=images_for_llm,
        )

        # Merge IG-specific structural fields into extra (raw metadata always wins
        # for objective facts the model could only hallucinate).
        raw_extra = dict(extraction.extra or {})
        raw_extra.update(post_to_extra(post))

        # Mirror the model's transcript_full under ig_transcript so existing tooling
        # that expects ig_transcript keeps working.
        model_transcript = raw_extra.get("transcript_full") or raw_extra.get("ig_transcript")
        if isinstance(model_transcript, str) and model_transcript.strip():
            raw_extra["ig_transcript"] = model_transcript[:50000]

        # Union caption URLs with what the LLM extracted from on-screen text.
        llm_urls = raw_extra.get("urls_mentioned") or []
        merged_urls = list({*post.caption_urls, *(u for u in llm_urls if isinstance(u, str))})

        # Second stage: rewrite into a scannable user-facing description.
        description = await llm.format_ig_description(
            url=post.final_url,
            author=f"@{post.owner_username}" if post.owner_username else None,
            summary_long=raw_extra.get("summary_long") if isinstance(raw_extra.get("summary_long"), str) else None,
            key_takeaways=[t for t in (raw_extra.get("key_takeaways") or []) if isinstance(t, str)],
            urls_mentioned=merged_urls,
            transcript=raw_extra.get("ig_transcript") if isinstance(raw_extra.get("ig_transcript"), str) else None,
        )

        # Strict whitelist of fields we keep in the DB's extra jsonb.
        extra = _filter_ig_extra(raw_extra, merged_urls)

        extraction = Extraction(
            title=extraction.title or post.title,
            author=extraction.author or (f"@{post.owner_username}" if post.owner_username else None),
            description=description or extraction.description,
            tags=extraction.tags,
            language=extraction.language,
            extra=extra,
        )

        # Persist transcript + caption into content so it shows up in /show + search.
        content_parts: list[str] = []
        if page.content:
            content_parts.append(page.content)
        if isinstance(model_transcript, str) and model_transcript.strip():
            content_parts.append("\nTranscript:\n" + model_transcript)
        page.content = "\n".join(content_parts) if content_parts else page.content

        return page, "instagram", extraction
    finally:
        if workdir_to_clean:
            cleanup_workdir(workdir_to_clean)


# Only these keys survive into the saved `extra` jsonb. Everything else from
# instaloader metadata and the LLM is dropped to keep entries focused.
_IG_EXTRA_WHITELIST = {
    "summary_long",
    "key_takeaways",
    "urls_mentioned",
    "ig_transcript",
    "ig_owner",
    "ig_likes",
    "ig_comments",
    "ig_taken_at",
    "ig_video_duration_s",
    "ig_shortcode",
}


def _filter_ig_extra(raw: dict, merged_urls: list[str]) -> dict:
    extra: dict = {}
    for key in _IG_EXTRA_WHITELIST:
        if key in raw and raw[key] not in (None, "", [], {}):
            extra[key] = raw[key]
    # Ensure the unioned URL list is what gets stored (raw may have model-only URLs).
    if merged_urls:
        extra["urls_mentioned"] = merged_urls
    return extra


async def _download_images(urls: list[str]) -> list[bytes]:
    import httpx

    out: list[bytes] = []
    async with httpx.AsyncClient(timeout=30.0, follow_redirects=True) as client:
        for u in urls:
            try:
                r = await client.get(u)
                r.raise_for_status()
                out.append(r.content)
            except Exception:  # noqa: BLE001
                log.exception("Failed to download IG image %s", u)
    return out
