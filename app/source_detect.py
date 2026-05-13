"""Classify a URL into a coarse source bucket and normalize it."""

from __future__ import annotations

from urllib.parse import urlparse


KNOWN = {
    "github.com": "github",
    "gist.github.com": "github_gist",
    "www.instagram.com": "instagram",
    "instagram.com": "instagram",
    "x.com": "twitter",
    "twitter.com": "twitter",
    "www.youtube.com": "youtube",
    "youtube.com": "youtube",
    "youtu.be": "youtube",
    "www.linkedin.com": "linkedin",
    "linkedin.com": "linkedin",
    "www.reddit.com": "reddit",
    "reddit.com": "reddit",
    "old.reddit.com": "reddit",
    "medium.com": "medium",
    "www.tiktok.com": "tiktok",
    "tiktok.com": "tiktok",
    "news.ycombinator.com": "hackernews",
    "stackoverflow.com": "stackoverflow",
    "substack.com": "substack",
}


def detect_source(url: str) -> str:
    host = (urlparse(url).netloc or "").lower()
    if host in KNOWN:
        return KNOWN[host]
    if host.endswith(".substack.com"):
        return "substack"
    if host.endswith(".medium.com"):
        return "medium"
    return "web"


def normalize_url(url: str) -> str:
    """Trim common tracking params and trailing slashes for stable dedup."""
    parsed = urlparse(url)
    if not parsed.scheme:
        return url
    drop_prefixes = ("utm_", "fbclid", "gclid", "ref", "ref_src", "mc_cid", "mc_eid")
    keep_pairs: list[str] = []
    if parsed.query:
        for pair in parsed.query.split("&"):
            key = pair.split("=", 1)[0]
            if any(key == p or key.startswith(p) for p in drop_prefixes):
                continue
            keep_pairs.append(pair)
    new_query = "&".join(keep_pairs)
    new_path = parsed.path.rstrip("/") or "/"
    rebuilt = parsed._replace(query=new_query, path=new_path, fragment="")
    return rebuilt.geturl()
