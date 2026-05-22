"""Postgres (Neon) layer using asyncpg with idempotent schema migration."""

from __future__ import annotations

import json
import logging
import ssl
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from urllib.parse import urlencode, urlparse, urlunparse, parse_qs

import asyncpg

log = logging.getLogger(__name__)


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS links (
    id           bigserial PRIMARY KEY,
    url          text NOT NULL UNIQUE,
    final_url    text,
    domain       text,
    source       text,
    title        text,
    author       text,
    description  text,
    tags         text[] DEFAULT '{}'::text[],
    language     text,
    content      text,
    extra        jsonb DEFAULT '{}'::jsonb,
    captured_at  timestamptz DEFAULT now(),
    created_at   timestamptz DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_links_created_at_desc ON links (created_at DESC);
CREATE INDEX IF NOT EXISTS idx_links_source ON links (source);

ALTER TABLE links ADD COLUMN IF NOT EXISTS hidden boolean NOT NULL DEFAULT false;
ALTER TABLE links ADD COLUMN IF NOT EXISTS updated_at timestamptz NOT NULL DEFAULT now();
CREATE INDEX IF NOT EXISTS idx_links_hidden ON links (hidden);
"""


@dataclass
class LinkRow:
    id: int
    url: str
    final_url: str | None
    domain: str | None
    source: str | None
    title: str | None
    author: str | None
    description: str | None
    tags: list[str] = field(default_factory=list)
    language: str | None = None
    content: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)
    captured_at: datetime | None = None
    created_at: datetime | None = None
    hidden: bool = False
    updated_at: datetime | None = None

    @classmethod
    def from_record(cls, rec: asyncpg.Record) -> "LinkRow":
        extra_raw = rec["extra"]
        if isinstance(extra_raw, str):
            try:
                extra = json.loads(extra_raw)
            except json.JSONDecodeError:
                extra = {}
        else:
            extra = dict(extra_raw or {})
        return cls(
            id=rec["id"],
            url=rec["url"],
            final_url=rec["final_url"],
            domain=rec["domain"],
            source=rec["source"],
            title=rec["title"],
            author=rec["author"],
            description=rec["description"],
            tags=list(rec["tags"] or []),
            language=rec["language"],
            content=rec["content"],
            extra=extra,
            captured_at=rec["captured_at"],
            created_at=rec["created_at"],
            hidden=bool(rec["hidden"]) if "hidden" in rec.keys() else False,
            updated_at=rec["updated_at"] if "updated_at" in rec.keys() else None,
        )


def _normalize_dsn(dsn: str) -> str:
    """asyncpg doesn't understand libpq's `channel_binding`; strip it.

    `sslmode` we keep but enforce SSL via context anyway. Other libpq-only
    params are dropped silently if asyncpg wouldn't accept them.
    """
    parsed = urlparse(dsn)
    if not parsed.query:
        return dsn
    params = parse_qs(parsed.query, keep_blank_values=True)
    params.pop("channel_binding", None)
    new_query = urlencode({k: v[-1] for k, v in params.items()})
    return urlunparse(parsed._replace(query=new_query))


class Database:
    def __init__(self, dsn: str) -> None:
        self._dsn = _normalize_dsn(dsn)
        self._pool: asyncpg.Pool | None = None

    async def connect(self) -> None:
        ssl_ctx = ssl.create_default_context()
        self._pool = await asyncpg.create_pool(
            dsn=self._dsn,
            ssl=ssl_ctx,
            min_size=1,
            max_size=5,
            command_timeout=30,
        )
        await self._migrate()

    async def close(self) -> None:
        if self._pool is not None:
            await self._pool.close()
            self._pool = None

    async def _migrate(self) -> None:
        assert self._pool is not None
        async with self._pool.acquire() as conn:
            await conn.execute(SCHEMA_SQL)
        log.info("Schema migration complete.")

    @property
    def pool(self) -> asyncpg.Pool:
        if self._pool is None:
            raise RuntimeError("Database is not connected")
        return self._pool

    async def get_by_url(self, url: str) -> LinkRow | None:
        async with self.pool.acquire() as conn:
            rec = await conn.fetchrow("SELECT * FROM links WHERE url = $1", url)
        return LinkRow.from_record(rec) if rec else None

    async def insert(
        self,
        *,
        url: str,
        final_url: str | None,
        domain: str | None,
        source: str | None,
        title: str | None,
        author: str | None,
        description: str | None,
        tags: list[str],
        language: str | None,
        content: str | None,
        extra: dict[str, Any],
    ) -> LinkRow:
        async with self.pool.acquire() as conn:
            rec = await conn.fetchrow(
                """
                INSERT INTO links (url, final_url, domain, source, title, author,
                                   description, tags, language, content, extra)
                VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11::jsonb)
                RETURNING *
                """,
                url,
                final_url,
                domain,
                source,
                title,
                author,
                description,
                tags,
                language,
                content,
                json.dumps(extra or {}),
            )
        return LinkRow.from_record(rec)

    async def list_recent(
        self, limit: int = 10, offset: int = 0, include_hidden: bool = False
    ) -> list[LinkRow]:
        where = "" if include_hidden else "WHERE hidden = false"
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                f"SELECT * FROM links {where} ORDER BY created_at DESC LIMIT $1 OFFSET $2",
                limit,
                offset,
            )
        return [LinkRow.from_record(r) for r in rows]

    async def count(self, include_hidden: bool = False) -> int:
        where = "" if include_hidden else "WHERE hidden = false"
        async with self.pool.acquire() as conn:
            return await conn.fetchval(f"SELECT count(*) FROM links {where}")

    async def get(self, link_id: int) -> LinkRow | None:
        async with self.pool.acquire() as conn:
            rec = await conn.fetchrow("SELECT * FROM links WHERE id = $1", link_id)
        return LinkRow.from_record(rec) if rec else None

    async def search(
        self, query: str, limit: int = 20, include_hidden: bool = False
    ) -> list[LinkRow]:
        like = f"%{query.lower()}%"
        hidden_clause = "" if include_hidden else "AND hidden = false"
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                f"""
                SELECT * FROM links
                WHERE (lower(coalesce(title,'')) LIKE $1
                   OR lower(coalesce(description,'')) LIKE $1
                   OR lower(coalesce(author,'')) LIKE $1
                   OR lower(coalesce(domain,'')) LIKE $1
                   OR EXISTS (
                       SELECT 1 FROM unnest(tags) AS t WHERE lower(t) LIKE $1
                   ))
                   {hidden_clause}
                ORDER BY created_at DESC
                LIMIT $2
                """,
                like,
                limit,
            )
        return [LinkRow.from_record(r) for r in rows]

    async def delete(self, link_id: int) -> bool:
        async with self.pool.acquire() as conn:
            res = await conn.execute("DELETE FROM links WHERE id = $1", link_id)
        return res.endswith(" 1")

    async def set_hidden(self, link_id: int, hidden: bool) -> bool:
        async with self.pool.acquire() as conn:
            res = await conn.execute(
                "UPDATE links SET hidden = $1, updated_at = now() WHERE id = $2",
                hidden,
                link_id,
            )
        return res.endswith(" 1")

    async def update_fields(
        self,
        link_id: int,
        *,
        title: str | None,
        description: str | None,
        tags: list[str],
        url: str | None = None,
    ) -> bool:
        """Edit user-facing metadata. url is optional — only updated if given."""
        async with self.pool.acquire() as conn:
            if url is not None:
                res = await conn.execute(
                    """
                    UPDATE links
                    SET title = $1, description = $2, tags = $3, url = $4,
                        updated_at = now()
                    WHERE id = $5
                    """,
                    title,
                    description,
                    tags,
                    url,
                    link_id,
                )
            else:
                res = await conn.execute(
                    """
                    UPDATE links
                    SET title = $1, description = $2, tags = $3,
                        updated_at = now()
                    WHERE id = $4
                    """,
                    title,
                    description,
                    tags,
                    link_id,
                )
        return res.endswith(" 1")
