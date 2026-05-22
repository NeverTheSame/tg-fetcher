"""Instagram post / reel fetcher.

Uses instaloader for metadata (caption, owner, video_url, image urls) authenticated
with a `sessionid` cookie from a logged-in browser session. Media bytes are then
downloaded directly from Instagram's CDN with httpx (CDN URLs are pre-signed and
do not require the auth cookie).

We deliberately do NOT use instaloader's `download_post` which writes files to
disk and triggers extra metadata fetches. We just grab the URLs we need.
"""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass, field
from typing import Any

import httpx
import instaloader

from .config import Config

log = logging.getLogger(__name__)

SHORTCODE_RE = re.compile(
    r"instagram\.com/(?:[^/]+/)?(?:p|reel|reels|tv)/([A-Za-z0-9_-]+)",
    re.IGNORECASE,
)

URL_IN_TEXT_RE = re.compile(r"https?://[^\s<>\"')]+", re.IGNORECASE)

CDN_TIMEOUT = 60.0
MAX_VIDEO_BYTES = 80 * 1024 * 1024  # 80 MB hard cap


@dataclass
class InstagramPost:
    url: str
    final_url: str
    shortcode: str
    typename: str                  # GraphImage | GraphVideo | GraphSidecar
    is_video: bool
    caption: str | None
    owner_username: str | None
    owner_fullname: str | None
    taken_at: str | None
    like_count: int | None
    comment_count: int | None
    video_duration: float | None   # seconds, if video
    video_bytes: bytes | None      # raw mp4 if available
    image_urls: list[str] = field(default_factory=list)
    caption_urls: list[str] = field(default_factory=list)
    error: str | None = None

    @property
    def domain(self) -> str:
        return "www.instagram.com"

    @property
    def title(self) -> str | None:
        if self.caption:
            first_line = self.caption.strip().splitlines()[0]
            return first_line[:200]
        if self.owner_username:
            kind = "Reel" if self.is_video else "Post"
            return f"{kind} by @{self.owner_username}"
        return None

    @property
    def content(self) -> str | None:
        parts: list[str] = []
        if self.owner_username:
            parts.append(f"Author: @{self.owner_username}" + (f" ({self.owner_fullname})" if self.owner_fullname else ""))
        if self.taken_at:
            parts.append(f"Posted: {self.taken_at}")
        if self.like_count is not None:
            parts.append(f"Likes: {self.like_count}")
        if self.comment_count is not None:
            parts.append(f"Comments: {self.comment_count}")
        if self.video_duration:
            parts.append(f"Video duration: {self.video_duration:.1f}s")
        if self.caption:
            parts.append("\nCaption:\n" + self.caption)
        if self.caption_urls:
            parts.append("\nURLs in caption:\n" + "\n".join(self.caption_urls))
        return "\n".join(parts) if parts else None


def extract_shortcode(url: str) -> str | None:
    m = SHORTCODE_RE.search(url)
    return m.group(1) if m else None


def _build_loader(cfg: Config) -> instaloader.Instaloader:
    L = instaloader.Instaloader(
        download_pictures=False,
        download_videos=False,
        download_video_thumbnails=False,
        download_geotags=False,
        download_comments=False,
        save_metadata=False,
        compress_json=False,
        quiet=True,
    )
    if cfg.ig_sessionid:
        # Direct cookie injection: simpler than asking the user for csrftoken etc.
        L.context._session.cookies.set(
            "sessionid", cfg.ig_sessionid, domain=".instagram.com"
        )
        if cfg.ig_username:
            L.context.username = cfg.ig_username
    return L


def _fetch_post_metadata_blocking(
    cfg: Config, shortcode: str
) -> tuple[instaloader.Post, instaloader.Instaloader]:
    L = _build_loader(cfg)
    post = instaloader.Post.from_shortcode(L.context, shortcode)
    return post, L


async def fetch_instagram(url: str, cfg: Config) -> InstagramPost:
    shortcode = extract_shortcode(url)
    if not shortcode:
        return InstagramPost(
            url=url, final_url=url, shortcode="", typename="",
            is_video=False, caption=None, owner_username=None,
            owner_fullname=None, taken_at=None, like_count=None,
            comment_count=None, video_duration=None, video_bytes=None,
            error="Could not extract Instagram shortcode from URL.",
        )

    try:
        post, _ = await asyncio.to_thread(_fetch_post_metadata_blocking, cfg, shortcode)
    except Exception as exc:  # noqa: BLE001
        log.exception("Instagram metadata fetch failed for %s", shortcode)
        return InstagramPost(
            url=url, final_url=url, shortcode=shortcode, typename="",
            is_video=False, caption=None, owner_username=None,
            owner_fullname=None, taken_at=None, like_count=None,
            comment_count=None, video_duration=None, video_bytes=None,
            error=f"instaloader failed: {exc}",
        )

    caption = post.caption or None
    caption_urls = URL_IN_TEXT_RE.findall(caption) if caption else []
    # Strip trailing punctuation that often gets sucked into the regex.
    caption_urls = [u.rstrip(").,;:!?'\"") for u in caption_urls]

    image_urls: list[str] = []
    if post.typename == "GraphSidecar":
        try:
            for node in post.get_sidecar_nodes():
                image_urls.append(node.display_url)
        except Exception:  # noqa: BLE001
            log.exception("Failed to enumerate sidecar nodes")
    else:
        image_urls.append(post.url)

    video_bytes: bytes | None = None
    video_duration: float | None = None
    if post.is_video and post.video_url:
        video_duration = float(post.video_duration) if post.video_duration else None
        try:
            video_bytes = await _download_bytes(post.video_url)
        except Exception:  # noqa: BLE001
            log.exception("Failed to download IG video %s", shortcode)

    canonical = f"https://www.instagram.com/{'reel' if post.is_video else 'p'}/{shortcode}/"

    return InstagramPost(
        url=url,
        final_url=canonical,
        shortcode=shortcode,
        typename=post.typename,
        is_video=bool(post.is_video),
        caption=caption,
        owner_username=getattr(post.owner_profile, "username", None) or post.owner_username,
        owner_fullname=getattr(post.owner_profile, "full_name", None),
        taken_at=post.date_utc.isoformat() if post.date_utc else None,
        like_count=post.likes,
        comment_count=post.comments,
        video_duration=video_duration,
        video_bytes=video_bytes,
        image_urls=image_urls,
        caption_urls=caption_urls,
    )


async def _download_bytes(url: str) -> bytes:
    async with httpx.AsyncClient(timeout=CDN_TIMEOUT, follow_redirects=True) as client:
        # Stream and enforce a hard cap so a malicious / huge file can't OOM us.
        async with client.stream("GET", url) as resp:
            resp.raise_for_status()
            chunks: list[bytes] = []
            total = 0
            async for chunk in resp.aiter_bytes():
                total += len(chunk)
                if total > MAX_VIDEO_BYTES:
                    raise RuntimeError(f"Media exceeds {MAX_VIDEO_BYTES} bytes cap")
                chunks.append(chunk)
            return b"".join(chunks)


def post_to_extra(post: InstagramPost) -> dict[str, Any]:
    return {
        "ig_shortcode": post.shortcode,
        "ig_typename": post.typename,
        "ig_is_video": post.is_video,
        "ig_owner": post.owner_username,
        "ig_owner_fullname": post.owner_fullname,
        "ig_taken_at": post.taken_at,
        "ig_likes": post.like_count,
        "ig_comments": post.comment_count,
        "ig_video_duration_s": post.video_duration,
        "ig_caption_urls": post.caption_urls,
        "ig_image_count": len(post.image_urls),
    }
