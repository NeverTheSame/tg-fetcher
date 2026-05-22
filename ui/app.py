"""tg-fetcher UI — read-only browser for the Neon `links` table.

Single-page app: filterable, searchable table of saved links with a side
drawer for full details (description, tags, extracted content, extra json).
"""
from __future__ import annotations

import json
import os
from datetime import datetime, date

from flask import Flask, abort, jsonify, render_template, request

from auth import init_auth
from db import get_db

app = Flask(__name__)
init_auth(app)


def _json_default(o):
    if isinstance(o, (datetime, date)):
        return o.isoformat()
    raise TypeError(f"unserializable: {type(o)}")


def _row_to_json(row: dict) -> dict:
    # psycopg returns jsonb as already-parsed Python objects; if it ever
    # comes back as a string (e.g. older driver), parse defensively.
    extra = row.get("extra")
    if isinstance(extra, str):
        try:
            row["extra"] = json.loads(extra)
        except json.JSONDecodeError:
            row["extra"] = {}
    return row


@app.get("/")
def index():
    return render_template("index.html")


@app.get("/health")
def health():
    return {"ok": True}


@app.get("/api/stats")
def stats():
    with get_db() as db:
        total = db.scalar("SELECT COUNT(*) FROM links")
        by_source = db.query(
            "SELECT COALESCE(NULLIF(source,''),'web') AS source, COUNT(*) AS n "
            "FROM links GROUP BY 1 ORDER BY n DESC"
        )
        by_language = db.query(
            "SELECT COALESCE(NULLIF(language,''),'?') AS language, COUNT(*) AS n "
            "FROM links GROUP BY 1 ORDER BY n DESC LIMIT 12"
        )
        top_tags = db.query(
            "SELECT tag, COUNT(*) AS n FROM ("
            "  SELECT UNNEST(tags) AS tag FROM links"
            ") t WHERE tag IS NOT NULL AND tag <> '' "
            "GROUP BY tag ORDER BY n DESC LIMIT 25"
        )
        recent = db.scalar(
            "SELECT COUNT(*) FROM links WHERE created_at >= NOW() - INTERVAL '7 days'"
        )
    return jsonify(
        {
            "total": total or 0,
            "recent_7d": recent or 0,
            "by_source": by_source,
            "by_language": by_language,
            "top_tags": top_tags,
        }
    )


@app.get("/api/links")
def links():
    q = (request.args.get("q") or "").strip().lower()
    source = (request.args.get("source") or "").strip()
    language = (request.args.get("language") or "").strip()
    tag = (request.args.get("tag") or "").strip()
    try:
        limit = max(1, min(int(request.args.get("limit") or 500), 2000))
    except ValueError:
        limit = 500

    sql = (
        "SELECT id, url, final_url, domain, source, title, author, description, "
        "tags, language, captured_at, created_at "
        "FROM links WHERE 1=1"
    )
    params: list = []
    if source:
        sql += " AND COALESCE(NULLIF(source,''),'web') = %s"
        params.append(source)
    if language:
        sql += " AND COALESCE(NULLIF(language,''),'?') = %s"
        params.append(language)
    if tag:
        sql += " AND %s = ANY(tags)"
        params.append(tag)
    if q:
        sql += (
            " AND (LOWER(COALESCE(title,'')) LIKE %s "
            "OR LOWER(COALESCE(description,'')) LIKE %s "
            "OR LOWER(COALESCE(author,'')) LIKE %s "
            "OR LOWER(COALESCE(domain,'')) LIKE %s "
            "OR LOWER(url) LIKE %s "
            "OR EXISTS (SELECT 1 FROM UNNEST(tags) t WHERE LOWER(t) LIKE %s) "
            "OR CAST(id AS TEXT) LIKE %s)"
        )
        like = f"%{q}%"
        params += [like, like, like, like, like, like, like]
    sql += " ORDER BY created_at DESC NULLS LAST LIMIT %s"
    params.append(limit)

    with get_db() as db:
        rows = [_row_to_json(r) for r in db.query(sql, params)]
    return app.response_class(
        response=json.dumps(rows, default=_json_default),
        mimetype="application/json",
    )


@app.get("/api/links/<int:link_id>")
def link_detail(link_id: int):
    with get_db() as db:
        rows = db.query("SELECT * FROM links WHERE id = %s", (link_id,))
    if not rows:
        abort(404)
    return app.response_class(
        response=json.dumps(_row_to_json(rows[0]), default=_json_default),
        mimetype="application/json",
    )


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "5000"))
    host = os.environ.get("HOST", "127.0.0.1")
    app.run(host=host, port=port, debug=True)
