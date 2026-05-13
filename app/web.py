"""Minimal web UI for browsing the saved links table.

- HTTP basic auth (single user/password from config)
- Paginated list with search box
- Detail page per id
- Inline DELETE via POST form (CSRF skipped because it's basic-auth single-user)
"""

from __future__ import annotations

import base64
import hmac
import json
import logging
import math
from datetime import datetime
from typing import Any

import aiohttp_jinja2
import jinja2
from aiohttp import web

from .config import Config
from .db import Database, LinkRow

log = logging.getLogger(__name__)

PAGE_SIZE = 25


BASE_TEMPLATE = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{{ title }} - tg-fetcher</title>
  <style>
    :root {
      --bg: #0f1115;
      --panel: #1a1d24;
      --border: #2a2e38;
      --text: #e6e8eb;
      --muted: #9aa3af;
      --accent: #6ea8fe;
      --danger: #f06464;
      --pill: #2a2e38;
    }
    * { box-sizing: border-box; }
    body { background: var(--bg); color: var(--text); font: 15px/1.5 -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; margin: 0; }
    a { color: var(--accent); text-decoration: none; }
    a:hover { text-decoration: underline; }
    header { padding: 18px 24px; border-bottom: 1px solid var(--border); background: var(--panel); display: flex; align-items: center; gap: 24px; flex-wrap: wrap; }
    header h1 { margin: 0; font-size: 18px; font-weight: 600; }
    header .stats { color: var(--muted); font-size: 13px; }
    main { padding: 24px; max-width: 1100px; margin: 0 auto; }
    form.search { display: flex; gap: 8px; flex: 1; max-width: 480px; }
    form.search input[type=text] { flex: 1; padding: 8px 12px; background: var(--bg); border: 1px solid var(--border); color: var(--text); border-radius: 6px; font: inherit; }
    form.search button, .btn { padding: 8px 14px; background: var(--accent); color: #0c0d10; border: none; border-radius: 6px; cursor: pointer; font: inherit; font-weight: 600; }
    .btn.secondary { background: var(--pill); color: var(--text); }
    .btn.danger { background: var(--danger); color: #1a0707; }
    table { width: 100%; border-collapse: collapse; }
    th, td { text-align: left; padding: 12px 10px; border-bottom: 1px solid var(--border); vertical-align: top; }
    th { color: var(--muted); font-weight: 600; font-size: 12px; text-transform: uppercase; letter-spacing: 0.04em; }
    tr:hover td { background: rgba(255,255,255,0.02); }
    .pill { display: inline-block; padding: 2px 8px; background: var(--pill); border-radius: 999px; font-size: 12px; color: var(--muted); margin-right: 4px; }
    .muted { color: var(--muted); font-size: 13px; }
    .truncate { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; max-width: 420px; display: inline-block; vertical-align: bottom; }
    .pagination { display: flex; gap: 8px; margin-top: 24px; }
    .pagination .pill.active { background: var(--accent); color: #0c0d10; }
    .card { background: var(--panel); border: 1px solid var(--border); border-radius: 8px; padding: 20px; margin-bottom: 16px; }
    .card h2 { margin: 0 0 8px 0; font-size: 18px; }
    .card .meta { color: var(--muted); font-size: 13px; margin-bottom: 14px; }
    .kv { display: grid; grid-template-columns: 160px 1fr; row-gap: 8px; column-gap: 16px; margin: 16px 0; }
    .kv dt { color: var(--muted); font-size: 13px; }
    .kv dd { margin: 0; font-size: 14px; word-break: break-word; }
    pre { background: var(--bg); border: 1px solid var(--border); padding: 12px; border-radius: 6px; overflow-x: auto; font-size: 12px; color: var(--muted); }
    .toolbar { display: flex; justify-content: space-between; align-items: center; margin-bottom: 12px; gap: 16px; flex-wrap: wrap; }
    .empty { color: var(--muted); padding: 40px 0; text-align: center; }
  </style>
</head>
<body>
  <header>
    <h1><a href="/">tg-fetcher</a></h1>
    <span class="stats">{{ total }} entries</span>
    <form class="search" method="get" action="/">
      <input type="text" name="q" placeholder="Search title, description, author, tags..." value="{{ q or '' }}">
      <button type="submit">Search</button>
    </form>
  </header>
  <main>
    {{ body|safe }}
  </main>
</body>
</html>"""


LIST_BODY_TEMPLATE = """
{% if rows %}
<table>
  <thead>
    <tr>
      <th>ID</th>
      <th>Source</th>
      <th>Title</th>
      <th>Tags</th>
      <th>Saved</th>
    </tr>
  </thead>
  <tbody>
  {% for r in rows %}
    <tr>
      <td><a href="/link/{{ r.id }}">#{{ r.id }}</a></td>
      <td><span class="pill">{{ r.source or 'web' }}</span></td>
      <td>
        <a href="/link/{{ r.id }}" class="truncate" title="{{ r.title or r.url }}">{{ r.title or r.url }}</a><br>
        <a href="{{ r.url }}" class="muted truncate" target="_blank" rel="noopener">{{ r.domain or r.url }}</a>
      </td>
      <td>
        {% for t in r.tags[:5] %}<span class="pill">{{ t }}</span>{% endfor %}
        {% if r.tags|length > 5 %}<span class="muted">+{{ r.tags|length - 5 }}</span>{% endif %}
      </td>
      <td class="muted">{{ r.created_at.strftime('%Y-%m-%d %H:%M') if r.created_at else '' }}</td>
    </tr>
  {% endfor %}
  </tbody>
</table>
{% if total_pages > 1 %}
<div class="pagination">
  {% for p in range(1, total_pages + 1) %}
    {% if p == page %}
      <span class="pill active">{{ p }}</span>
    {% else %}
      <a class="pill" href="?page={{ p }}{% if q %}&q={{ q }}{% endif %}">{{ p }}</a>
    {% endif %}
  {% endfor %}
</div>
{% endif %}
{% else %}
<div class="empty">
  {% if q %}No matches for <b>{{ q }}</b>.{% else %}No entries yet. Send a link to your bot.{% endif %}
</div>
{% endif %}
"""


DETAIL_BODY_TEMPLATE = """
<div class="toolbar">
  <a href="/" class="btn secondary">&larr; Back</a>
  <form method="post" action="/link/{{ r.id }}/delete" onsubmit="return confirm('Delete #{{ r.id }}?');">
    <button type="submit" class="btn danger">Delete</button>
  </form>
</div>
<div class="card">
  <h2><a href="{{ r.url }}" target="_blank" rel="noopener">{{ r.title or r.url }}</a></h2>
  <div class="meta">
    <span class="pill">{{ r.source or 'web' }}</span>
    <span>{{ r.domain or '' }}</span>
    {% if r.created_at %}&middot; saved {{ r.created_at.strftime('%Y-%m-%d %H:%M UTC') }}{% endif %}
  </div>
  {% if r.description %}<p>{{ r.description }}</p>{% endif %}
  {% if r.tags %}
    <div>{% for t in r.tags %}<span class="pill">{{ t }}</span>{% endfor %}</div>
  {% endif %}
  <dl class="kv">
    <dt>URL</dt><dd><a href="{{ r.url }}" target="_blank" rel="noopener">{{ r.url }}</a></dd>
    {% if r.final_url and r.final_url != r.url %}<dt>Final URL</dt><dd><a href="{{ r.final_url }}" target="_blank" rel="noopener">{{ r.final_url }}</a></dd>{% endif %}
    <dt>Author</dt><dd>{{ r.author or '(unknown)' }}</dd>
    <dt>Language</dt><dd>{{ r.language or '?' }}</dd>
    <dt>Captured</dt><dd>{{ r.captured_at.strftime('%Y-%m-%d %H:%M UTC') if r.captured_at else '' }}</dd>
  </dl>
  {% if r.extra %}
    <h3>Extra fields</h3>
    <pre>{{ extra_json }}</pre>
  {% endif %}
  {% if r.content %}
    <h3>Captured content</h3>
    <pre>{{ r.content }}</pre>
  {% endif %}
</div>
"""


def _basic_auth_required(cfg: Config):
    expected = "Basic " + base64.b64encode(
        f"{cfg.web_ui_user}:{cfg.web_ui_password}".encode()
    ).decode()

    @web.middleware
    async def middleware(request: web.Request, handler):
        if request.path == "/healthz":
            return await handler(request)
        got = request.headers.get("Authorization", "")
        if not hmac.compare_digest(got, expected):
            return web.Response(
                status=401,
                text="Auth required.",
                headers={"WWW-Authenticate": 'Basic realm="tg-fetcher"'},
            )
        return await handler(request)

    return middleware


async def _index(request: web.Request) -> web.Response:
    db: Database = request.app["db"]
    q = (request.query.get("q") or "").strip()
    try:
        page = max(1, int(request.query.get("page", "1")))
    except ValueError:
        page = 1

    if q:
        rows = await db.search(q, limit=200)
        total = len(rows)
        total_pages = max(1, math.ceil(total / PAGE_SIZE))
        page = min(page, total_pages)
        rows = rows[(page - 1) * PAGE_SIZE : page * PAGE_SIZE]
    else:
        total = await db.count()
        total_pages = max(1, math.ceil(total / PAGE_SIZE))
        page = min(page, total_pages)
        rows = await db.list_recent(limit=PAGE_SIZE, offset=(page - 1) * PAGE_SIZE)

    body = aiohttp_jinja2.render_string(
        "list_body.html",
        request,
        {"rows": rows, "page": page, "total_pages": total_pages, "q": q},
    )
    html_text = aiohttp_jinja2.render_string(
        "base.html",
        request,
        {"title": "Saved links", "total": total, "q": q, "body": body},
    )
    return web.Response(text=html_text, content_type="text/html")


async def _detail(request: web.Request) -> web.Response:
    db: Database = request.app["db"]
    try:
        link_id = int(request.match_info["id"])
    except ValueError:
        raise web.HTTPNotFound
    row = await db.get(link_id)
    if not row:
        raise web.HTTPNotFound

    extra_json = json.dumps(row.extra, indent=2, ensure_ascii=False, default=_json_default)
    body = aiohttp_jinja2.render_string(
        "detail_body.html",
        request,
        {"r": row, "extra_json": extra_json},
    )
    total = await db.count()
    html_text = aiohttp_jinja2.render_string(
        "base.html",
        request,
        {"title": f"#{row.id}", "total": total, "q": "", "body": body},
    )
    return web.Response(text=html_text, content_type="text/html")


async def _delete(request: web.Request) -> web.Response:
    db: Database = request.app["db"]
    try:
        link_id = int(request.match_info["id"])
    except ValueError:
        raise web.HTTPNotFound
    await db.delete(link_id)
    raise web.HTTPFound("/")


async def _healthz(_request: web.Request) -> web.Response:
    return web.Response(text="ok")


def _json_default(o: Any) -> Any:
    if isinstance(o, datetime):
        return o.isoformat()
    raise TypeError


def build_web_app(cfg: Config, db: Database) -> web.Application:
    app = web.Application(middlewares=[_basic_auth_required(cfg)])
    app["db"] = db
    aiohttp_jinja2.setup(
        app,
        loader=jinja2.DictLoader(
            {
                "base.html": BASE_TEMPLATE,
                "list_body.html": LIST_BODY_TEMPLATE,
                "detail_body.html": DETAIL_BODY_TEMPLATE,
            }
        ),
        autoescape=True,
    )
    app.router.add_get("/healthz", _healthz)
    app.router.add_get("/", _index)
    app.router.add_get("/link/{id}", _detail)
    app.router.add_post("/link/{id}/delete", _delete)
    return app
