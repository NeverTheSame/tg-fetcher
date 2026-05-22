"""Database abstraction for the tg-fetcher UI.

Neon Postgres is the only supported backend. `DATABASE_URL` must be set
(in `.env` locally, as a fly secret in prod). asyncpg-only libpq params
like `channel_binding` are stripped so psycopg accepts the DSN.
"""
from __future__ import annotations

import os
from contextlib import contextmanager
from typing import Any, Iterable
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse


def _require_url() -> str:
    url = os.environ.get("DATABASE_URL", "").strip()
    if not url:
        raise RuntimeError(
            "DATABASE_URL is not set. Neon Postgres is the only supported "
            "backend — populate .env (or export DATABASE_URL) before running "
            "the tg-fetcher UI."
        )
    return _normalize_dsn(url)


def _normalize_dsn(dsn: str) -> str:
    parsed = urlparse(dsn)
    if not parsed.query:
        return dsn
    params = parse_qs(parsed.query, keep_blank_values=True)
    # psycopg understands sslmode/channel_binding fine, but the bot strips
    # channel_binding for asyncpg. Keep the URL stable across both clients.
    new_query = urlencode({k: v[-1] for k, v in params.items()})
    return urlunparse(parsed._replace(query=new_query))


class _PostgresDB:
    def __init__(self, url: str) -> None:
        import psycopg
        from psycopg.rows import dict_row

        self.conn = psycopg.connect(url, row_factory=dict_row)

    def query(self, sql: str, params: Iterable[Any] = ()) -> list[dict[str, Any]]:
        with self.conn.cursor() as cur:
            cur.execute(sql, tuple(params))
            return [dict(r) for r in cur.fetchall()]

    def scalar(self, sql: str, params: Iterable[Any] = ()) -> Any:
        with self.conn.cursor() as cur:
            cur.execute(sql, tuple(params))
            row = cur.fetchone()
            if not row:
                return None
            return next(iter(row.values()))

    def execute(self, sql: str, params: Iterable[Any] = ()) -> int:
        with self.conn.cursor() as cur:
            cur.execute(sql, tuple(params))
            n = cur.rowcount
        self.conn.commit()
        return n

    def close(self) -> None:
        self.conn.close()


@contextmanager
def get_db():
    d = _PostgresDB(_require_url())
    try:
        yield d
    finally:
        d.close()
