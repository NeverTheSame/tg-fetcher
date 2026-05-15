"""URL extraction from Telegram messages and page content fetching."""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlparse

import httpx
import trafilatura

from .instagram import fetch_instagram_post, is_instagram_post_url


URL_REGEX = re.compile(
    r"https?://[^\s<>\"')]+",
    re.IGNORECASE,
)

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36 tg-fetcher/1.0"
)

MAX_CONTENT_CHARS = 12_000


@dataclass
class FetchedPage:
    url: str
    final_url: str
    title: str | None
    content: str | None
    error: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def domain(self) -> str:
        parsed = urlparse(self.final_url or self.url)
        return parsed.netloc


def extract_urls(text: str) -> list[str]:
    if not text:
        return []
    urls: list[str] = []
    seen: set[str] = set()
    for match in URL_REGEX.findall(text):
        cleaned = match.rstrip(").,;:!?'\"")
        if cleaned not in seen:
            seen.add(cleaned)
            urls.append(cleaned)
    return urls


async def fetch_page(url: str, timeout: float = 20.0) -> FetchedPage:
    """Fetch a URL and extract title + main content via trafilatura.

    Network and parsing errors are captured on the FetchedPage so the caller can
    still proceed with a degraded pipeline (repo gets created with a stub README).
    """
    if is_instagram_post_url(url):
        ig = await fetch_instagram_post(url, timeout=timeout)
        if ig.is_useful():
            return FetchedPage(
                url=url,
                final_url=ig.final_url,
                title=ig.title,
                content=ig.content,
                error=ig.error,
                extra=ig.meta.to_extra() if ig.meta else {},
            )
        # Instagram path got nothing usable (login wall, layout change, etc.) -
        # fall through to the generic fetcher rather than erroring out.

    try:
        async with httpx.AsyncClient(
            follow_redirects=True,
            timeout=timeout,
            headers={"User-Agent": USER_AGENT},
        ) as client:
            response = await client.get(url)
            response.raise_for_status()
            html = response.text
            final_url = str(response.url)
    except Exception as exc:  # noqa: BLE001
        return FetchedPage(url=url, final_url=url, title=None, content=None, error=str(exc))

    title, content = await asyncio.to_thread(_extract, html, final_url)
    if content and len(content) > MAX_CONTENT_CHARS:
        content = content[:MAX_CONTENT_CHARS] + "\n\n... [truncated]"

    return FetchedPage(url=url, final_url=final_url, title=title, content=content)


def _extract(html: str, url: str) -> tuple[str | None, str | None]:
    metadata = trafilatura.extract_metadata(html, default_url=url)
    title = metadata.title if metadata else None

    content = trafilatura.extract(
        html,
        url=url,
        include_comments=False,
        include_tables=False,
        favor_precision=True,
    )
    return title, content
