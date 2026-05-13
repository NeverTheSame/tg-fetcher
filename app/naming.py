"""Derive a GitHub repo name from a fetched page."""

from __future__ import annotations

from urllib.parse import urlparse

from slugify import slugify

MAX_REPO_NAME_LEN = 50
MAX_COLLISION_TRIES = 50


def derive_base_name(title: str | None, url: str) -> str:
    """Build a kebab-case repo name from the page title, fall back to URL parts.

    GitHub repo names allow [A-Za-z0-9._-]; slugify defaults give us a safe subset.
    """
    candidate = ""
    if title:
        candidate = slugify(title, max_length=MAX_REPO_NAME_LEN, word_boundary=True, save_order=True)

    if not candidate:
        parsed = urlparse(url)
        host = parsed.netloc.replace("www.", "")
        path = parsed.path.strip("/")
        raw = f"{host}-{path}" if path else host
        candidate = slugify(raw, max_length=MAX_REPO_NAME_LEN, word_boundary=True, save_order=True)

    if not candidate:
        candidate = "shared-link"

    return candidate[:MAX_REPO_NAME_LEN].strip("-") or "shared-link"


def with_suffix(base: str, n: int) -> str:
    if n <= 1:
        return base
    suffix = f"-{n}"
    allowed = MAX_REPO_NAME_LEN - len(suffix)
    return f"{base[:allowed].rstrip('-')}{suffix}"
