"""Instagram post metadata extraction.

Public Instagram post pages embed enough metadata in static HTML
(`og:` tags and JSON-LD) that we don't need to log in or use the
official Graph API to capture a post. Works for posts, reels, and IGTV
URLs as long as the post is public.

If Instagram serves a login wall or changes its HTML shape, the caller
should fall back to the generic page fetcher.
"""

from __future__ import annotations

import asyncio
import html as html_lib
import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlparse

import httpx

log = logging.getLogger(__name__)

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36 tg-fetcher/1.0"
)

SHORTCODE_RE = re.compile(r"^/(?:p|reel|reels|tv)/([A-Za-z0-9_-]+)/?")

META_TAG_RE = re.compile(r"<meta\s+([^>]+?)/?>", re.IGNORECASE)
META_PROP_RE = re.compile(
    r'(?:property|name)\s*=\s*["\']([^"\']+)["\']', re.IGNORECASE
)
META_CONTENT_RE = re.compile(
    r'content\s*=\s*["\']([^"\']*)["\']', re.IGNORECASE
)

LDJSON_RE = re.compile(
    r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
    re.IGNORECASE | re.DOTALL,
)

# og:description format: "1,234 likes, 56 comments - handle on Month D, YYYY: ..."
OG_DESC_PREFIX_RE = re.compile(
    r"^([\d,]+)\s+likes?,\s*([\d,]+)\s+comments?\s+-\s+(\S+?)\s+on\s+([^:]+):\s*",
    re.IGNORECASE,
)

MAX_CAPTION_CHARS = 12_000


@dataclass
class InstagramMeta:
    shortcode: str | None
    owner_handle: str | None
    owner_name: str | None
    caption: str | None
    likes: int | None
    comments: int | None
    posted: str | None
    media_type: str | None  # "image" | "video" | None
    og_image: str | None

    def to_extra(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.shortcode:
            out["shortcode"] = self.shortcode
        if self.owner_handle:
            out["owner"] = self.owner_handle
        if self.owner_name and self.owner_name != self.owner_handle:
            out["owner_name"] = self.owner_name
        if self.likes is not None:
            out["likes"] = self.likes
        if self.comments is not None:
            out["comments"] = self.comments
        if self.posted:
            out["posted"] = self.posted
        if self.media_type:
            out["media_type"] = self.media_type
        return out


def is_instagram_post_url(url: str) -> bool:
    parsed = urlparse(url)
    host = (parsed.netloc or "").lower()
    if host.startswith("www."):
        host = host[4:]
    if host.startswith("m."):
        host = host[2:]
    if host != "instagram.com":
        return False
    return bool(SHORTCODE_RE.match(parsed.path or ""))


def extract_shortcode(url: str) -> str | None:
    if not is_instagram_post_url(url):
        return None
    m = SHORTCODE_RE.match(urlparse(url).path or "")
    return m.group(1) if m else None


def _kind_from_path(path: str) -> str:
    seg = path.split("/", 2)[1] if path.startswith("/") and len(path) > 1 else ""
    if seg in {"reel", "reels"}:
        return "reel"
    if seg == "tv":
        return "tv"
    return "p"


def canonical_post_url(url: str) -> str:
    shortcode = extract_shortcode(url)
    if not shortcode:
        return url
    parsed = urlparse(url)
    kind = _kind_from_path(parsed.path or "")
    return f"https://www.instagram.com/{kind}/{shortcode}/"


def _parse_meta_tags(html: str) -> dict[str, str]:
    tags: dict[str, str] = {}
    for m in META_TAG_RE.finditer(html):
        attrs = m.group(1)
        prop_m = META_PROP_RE.search(attrs)
        content_m = META_CONTENT_RE.search(attrs)
        if prop_m and content_m:
            key = prop_m.group(1).lower()
            if key not in tags:
                tags[key] = html_lib.unescape(content_m.group(1))
    return tags


def _coerce_int(v: Any) -> int | None:
    if v is None:
        return None
    if isinstance(v, int):
        return v
    if isinstance(v, str):
        s = v.replace(",", "").strip()
        if s.isdigit():
            return int(s)
    return None


def _walk_ldjson(html: str) -> list[dict]:
    out: list[dict] = []
    for m in LDJSON_RE.finditer(html):
        raw = m.group(1).strip()
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if isinstance(data, list):
            for item in data:
                if isinstance(item, dict):
                    out.append(item)
        elif isinstance(data, dict):
            out.append(data)
    return out


def _ldjson_for_post(html: str) -> dict | None:
    candidates = _walk_ldjson(html)
    interesting = {"VideoObject", "ImageObject", "SocialMediaPosting", "Article"}
    for item in candidates:
        t = item.get("@type")
        if isinstance(t, list):
            if any(tt in interesting for tt in t):
                return item
        elif t in interesting:
            return item
    for item in candidates:
        if "author" in item or "articleBody" in item:
            return item
    return None


def parse_instagram_html(html: str, url: str) -> InstagramMeta:
    shortcode = extract_shortcode(url)
    meta = _parse_meta_tags(html)
    ld = _ldjson_for_post(html) or {}

    og_type = meta.get("og:type", "")
    og_image = meta.get("og:image")
    og_title = meta.get("og:title")
    og_description = meta.get("og:description") or meta.get("description")

    media_type: str | None = None
    if "video" in og_type:
        media_type = "video"
    elif og_type:
        media_type = "image"

    owner_handle: str | None = None
    owner_name: str | None = None
    caption: str | None = None
    likes: int | None = None
    comments: int | None = None
    posted: str | None = None

    if ld:
        author = ld.get("author")
        if isinstance(author, dict):
            owner_handle = author.get("alternateName") or author.get("identifier")
            owner_name = author.get("name")
        elif isinstance(author, str):
            owner_handle = author
        if isinstance(owner_handle, str) and owner_handle.startswith("@"):
            owner_handle = owner_handle[1:]

        caption = (
            ld.get("articleBody")
            or ld.get("caption")
            or (ld.get("description") if isinstance(ld.get("description"), str) else None)
        )
        posted = ld.get("uploadDate") or ld.get("datePublished")

        interactions = ld.get("interactionStatistic")
        if isinstance(interactions, list):
            for item in interactions:
                if not isinstance(item, dict):
                    continue
                kind = item.get("interactionType")
                kind_name = ""
                if isinstance(kind, dict):
                    kind_name = str(kind.get("@type", ""))
                elif isinstance(kind, str):
                    kind_name = kind
                count = _coerce_int(item.get("userInteractionCount"))
                if count is None:
                    continue
                if "Like" in kind_name:
                    likes = count
                elif "Comment" in kind_name:
                    comments = count

    if og_description:
        m = OG_DESC_PREFIX_RE.match(og_description)
        if m:
            likes_s, comments_s, handle, posted_s = m.groups()
            likes = likes if likes is not None else _coerce_int(likes_s)
            comments = comments if comments is not None else _coerce_int(comments_s)
            owner_handle = owner_handle or handle.lstrip("@")
            posted = posted or posted_s.strip()
            if not caption:
                tail = og_description[m.end():].strip()
                tail = tail.strip('"').strip("“”").strip()
                if tail:
                    caption = tail
        elif not caption:
            caption = og_description

    if og_title and not owner_name:
        head = og_title.split(" on Instagram", 1)[0].strip()
        if head:
            owner_name = head

    if caption and len(caption) > MAX_CAPTION_CHARS:
        caption = caption[:MAX_CAPTION_CHARS] + "\n\n... [truncated]"

    return InstagramMeta(
        shortcode=shortcode,
        owner_handle=owner_handle,
        owner_name=owner_name,
        caption=caption,
        likes=likes,
        comments=comments,
        posted=posted,
        media_type=media_type,
        og_image=og_image,
    )


@dataclass
class InstagramFetchResult:
    final_url: str
    title: str | None
    content: str | None
    meta: InstagramMeta | None
    error: str | None = None

    def is_useful(self) -> bool:
        if not self.meta:
            return False
        return bool(self.meta.caption or self.meta.owner_handle or self.meta.owner_name)


def _build_title(meta: InstagramMeta) -> str:
    label = "Instagram Reel" if meta.media_type == "video" else "Instagram post"
    if meta.owner_handle:
        return f"{label} by @{meta.owner_handle}"
    if meta.owner_name:
        return f"{label} by {meta.owner_name}"
    return label


def _build_content(meta: InstagramMeta) -> str | None:
    lines: list[str] = []
    if meta.owner_handle:
        lines.append(f"Owner: @{meta.owner_handle}")
    if meta.owner_name and meta.owner_name != meta.owner_handle:
        lines.append(f"Owner name: {meta.owner_name}")
    if meta.posted:
        lines.append(f"Posted: {meta.posted}")
    if meta.likes is not None:
        lines.append(f"Likes: {meta.likes}")
    if meta.comments is not None:
        lines.append(f"Comments: {meta.comments}")
    if meta.media_type:
        lines.append(f"Media: {meta.media_type}")
    if meta.caption:
        if lines:
            lines.append("")
        lines.append("Caption:")
        lines.append(meta.caption)
    return "\n".join(lines) if lines else None


async def _fetch_html(client: httpx.AsyncClient, url: str) -> tuple[str, str] | None:
    try:
        resp = await client.get(url)
        resp.raise_for_status()
    except Exception:  # noqa: BLE001
        return None
    return str(resp.url), resp.text


async def fetch_instagram_post(
    url: str, timeout: float = 20.0
) -> InstagramFetchResult:
    """Fetch a public Instagram post and parse static metadata.

    Tries the canonical post URL first (richest metadata via JSON-LD),
    then falls back to the `/embed/captioned/` endpoint which is what
    Instagram exposes for third-party iframe embeds and is gated much
    more leniently. `is_useful()` indicates whether either attempt
    actually returned content.
    """
    canonical = canonical_post_url(url)
    shortcode = extract_shortcode(canonical)
    embed = (
        f"https://www.instagram.com/p/{shortcode}/embed/captioned/"
        if shortcode
        else None
    )

    headers = {
        "User-Agent": USER_AGENT,
        "Accept-Language": "en-US,en;q=0.9",
        "Accept": (
            "text/html,application/xhtml+xml,application/xml;q=0.9,"
            "image/avif,image/webp,*/*;q=0.8"
        ),
    }

    last_error: str | None = None
    async with httpx.AsyncClient(
        follow_redirects=True, timeout=timeout, headers=headers
    ) as client:
        for attempt_url in (canonical, embed):
            if not attempt_url:
                continue
            try:
                resp = await client.get(attempt_url)
                resp.raise_for_status()
            except Exception as exc:  # noqa: BLE001
                last_error = str(exc)
                continue

            final_url = str(resp.url)
            html = resp.text
            meta = await asyncio.to_thread(parse_instagram_html, html, final_url)
            if meta.caption or meta.owner_handle or meta.owner_name:
                return InstagramFetchResult(
                    final_url=final_url,
                    title=_build_title(meta),
                    content=_build_content(meta),
                    meta=meta,
                )

    return InstagramFetchResult(
        final_url=canonical, title=None, content=None, meta=None, error=last_error
    )
