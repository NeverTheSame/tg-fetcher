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
    .btn-mini { padding: 4px 10px; font-size: 12px; border-radius: 5px; border: none; cursor: pointer; font-weight: 600; text-decoration: none; display: inline-block; }
    .btn-mini.secondary { background: var(--pill); color: var(--text); }
    .btn-mini.danger { background: var(--danger); color: #1a0707; }
    .row-actions { display: flex; gap: 6px; align-items: center; }
    .field { display: block; margin-bottom: 14px; }
    .field label { display: block; color: var(--muted); font-size: 13px; margin-bottom: 4px; }
    .field input[type=text], .field input[type=url], .field textarea {
      width: 100%; padding: 8px 12px; background: var(--bg); border: 1px solid var(--border);
      color: var(--text); border-radius: 6px; font: inherit;
    }
    .field textarea { resize: vertical; font-family: inherit; }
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
<div class="toolbar">
  <div class="muted">
    Showing {{ rows|length }} of {{ total }}{% if show_hidden %} (incl. hidden){% endif %}
  </div>
  <div>
    {% if show_hidden %}
      <a class="btn secondary" href="?{% if q %}q={{ q }}&{% endif %}">Hide hidden</a>
    {% else %}
      <a class="btn secondary" href="?{% if q %}q={{ q }}&{% endif %}show_hidden=1">Show hidden</a>
    {% endif %}
  </div>
</div>
{% if rows %}
<table>
  <thead>
    <tr>
      <th>ID</th>
      <th>Source</th>
      <th>Title</th>
      <th>Tags</th>
      <th>Saved</th>
      <th>Actions</th>
    </tr>
  </thead>
  <tbody>
  {% for r in rows %}
    <tr {% if r.hidden %}style="opacity:0.5"{% endif %}>
      <td><a href="/link/{{ r.id }}">#{{ r.id }}</a></td>
      <td><span class="pill">{{ r.source or 'web' }}</span>{% if r.hidden %} <span class="pill">hidden</span>{% endif %}</td>
      <td>
        <a href="/link/{{ r.id }}" class="truncate" title="{{ r.title or r.url }}">{{ r.title or r.url }}</a><br>
        <a href="{{ r.url }}" class="muted truncate" target="_blank" rel="noopener">{{ r.domain or r.url }}</a>
      </td>
      <td>
        {% for t in r.tags[:5] %}<span class="pill">{{ t }}</span>{% endfor %}
        {% if r.tags|length > 5 %}<span class="muted">+{{ r.tags|length - 5 }}</span>{% endif %}
      </td>
      <td class="muted">{{ r.created_at.strftime('%Y-%m-%d %H:%M') if r.created_at else '' }}</td>
      <td>
        <div class="row-actions">
          <a href="/link/{{ r.id }}/edit" class="btn-mini secondary">Edit</a>
          <form method="post" action="/link/{{ r.id }}/hide" style="display:inline">
            <button type="submit" class="btn-mini secondary">{{ 'Unhide' if r.hidden else 'Hide' }}</button>
          </form>
          <form method="post" action="/link/{{ r.id }}/delete" style="display:inline" onsubmit="return confirm('Delete #{{ r.id }}?');">
            <button type="submit" class="btn-mini danger">Delete</button>
          </form>
        </div>
      </td>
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
      <a class="pill" href="?page={{ p }}{% if q %}&q={{ q }}{% endif %}{% if show_hidden %}&show_hidden=1{% endif %}">{{ p }}</a>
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
  <div style="display:flex;gap:8px">
    <a href="/link/{{ r.id }}/edit" class="btn secondary">Edit</a>
    <form method="post" action="/link/{{ r.id }}/hide" style="display:inline">
      <button type="submit" class="btn secondary">{{ 'Unhide' if r.hidden else 'Hide' }}</button>
    </form>
    <form method="post" action="/link/{{ r.id }}/delete" onsubmit="return confirm('Delete #{{ r.id }}?');" style="display:inline">
      <button type="submit" class="btn danger">Delete</button>
    </form>
  </div>
</div>
<div class="card">
  <h2><a href="{{ r.url }}" target="_blank" rel="noopener">{{ r.title or r.url }}</a></h2>
  <div class="meta">
    <span class="pill">{{ r.source or 'web' }}</span>
    {% if r.hidden %}<span class="pill" style="background:#5a2222;color:#ffd6d6">hidden</span>{% endif %}
    <span>{{ r.domain or '' }}</span>
    {% if r.created_at %}&middot; saved {{ r.created_at.strftime('%Y-%m-%d %H:%M UTC') }}{% endif %}
  </div>
  {% if r.description %}<p style="white-space:pre-wrap">{{ r.description }}</p>{% endif %}
  {% if r.tags %}
    <div>{% for t in r.tags %}<span class="pill">{{ t }}</span>{% endfor %}</div>
  {% endif %}
  <dl class="kv">
    <dt>URL</dt><dd><a href="{{ r.url }}" target="_blank" rel="noopener">{{ r.url }}</a></dd>
    {% if r.final_url and r.final_url != r.url %}<dt>Final URL</dt><dd><a href="{{ r.final_url }}" target="_blank" rel="noopener">{{ r.final_url }}</a></dd>{% endif %}
    <dt>Author</dt><dd>{{ r.author or '(unknown)' }}</dd>
    <dt>Language</dt><dd>{{ r.language or '?' }}</dd>
    <dt>Captured</dt><dd>{{ r.captured_at.strftime('%Y-%m-%d %H:%M UTC') if r.captured_at else '' }}</dd>
    {% if r.updated_at %}<dt>Updated</dt><dd>{{ r.updated_at.strftime('%Y-%m-%d %H:%M UTC') }}</dd>{% endif %}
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


EDIT_BODY_TEMPLATE = """
<div class="toolbar">
  <a href="/link/{{ r.id }}" class="btn secondary">&larr; Cancel</a>
</div>
<form method="post" action="/link/{{ r.id }}/edit" class="card">
  <h2>Edit #{{ r.id }}</h2>
  {% if error %}<div style="color:var(--danger);margin-bottom:12px">{{ error }}</div>{% endif %}
  <div class="field">
    <label for="title">Title</label>
    <input type="text" id="title" name="title" value="{{ r.title or '' }}">
  </div>
  <div class="field">
    <label for="url">URL</label>
    <input type="url" id="url" name="url" value="{{ r.url }}" required>
  </div>
  <div class="field">
    <label for="description">Description</label>
    <textarea id="description" name="description" rows="10">{{ r.description or '' }}</textarea>
  </div>
  <div class="field">
    <label for="tags">Tags (comma-separated)</label>
    <input type="text" id="tags" name="tags" value="{{ r.tags|join(', ') }}">
  </div>
  <div style="display:flex;gap:8px;margin-top:16px">
    <button type="submit" class="btn">Save</button>
    <a href="/link/{{ r.id }}" class="btn secondary">Cancel</a>
  </div>
</form>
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
    show_hidden = request.query.get("show_hidden") in ("1", "true", "yes")
    try:
        page = max(1, int(request.query.get("page", "1")))
    except ValueError:
        page = 1

    if q:
        rows = await db.search(q, limit=200, include_hidden=show_hidden)
        total = len(rows)
        total_pages = max(1, math.ceil(total / PAGE_SIZE))
        page = min(page, total_pages)
        rows = rows[(page - 1) * PAGE_SIZE : page * PAGE_SIZE]
    else:
        total = await db.count(include_hidden=show_hidden)
        total_pages = max(1, math.ceil(total / PAGE_SIZE))
        page = min(page, total_pages)
        rows = await db.list_recent(
            limit=PAGE_SIZE,
            offset=(page - 1) * PAGE_SIZE,
            include_hidden=show_hidden,
        )

    body = aiohttp_jinja2.render_string(
        "list_body.html",
        request,
        {
            "rows": rows,
            "page": page,
            "total_pages": total_pages,
            "q": q,
            "show_hidden": show_hidden,
            "total": total,
        },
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


async def _hide_toggle(request: web.Request) -> web.Response:
    db: Database = request.app["db"]
    try:
        link_id = int(request.match_info["id"])
    except ValueError:
        raise web.HTTPNotFound
    row = await db.get(link_id)
    if not row:
        raise web.HTTPNotFound
    await db.set_hidden(link_id, not row.hidden)
    # Return to the page they came from
    referer = request.headers.get("Referer", "/")
    raise web.HTTPFound(referer)


async def _edit_form(request: web.Request) -> web.Response:
    db: Database = request.app["db"]
    try:
        link_id = int(request.match_info["id"])
    except ValueError:
        raise web.HTTPNotFound
    row = await db.get(link_id)
    if not row:
        raise web.HTTPNotFound
    return _render_edit(request, row, error=None)


async def _edit_submit(request: web.Request) -> web.Response:
    db: Database = request.app["db"]
    try:
        link_id = int(request.match_info["id"])
    except ValueError:
        raise web.HTTPNotFound
    row = await db.get(link_id)
    if not row:
        raise web.HTTPNotFound

    data = await request.post()
    title = (data.get("title") or "").strip() or None
    description = (data.get("description") or "").strip() or None
    url = (data.get("url") or "").strip() or None
    tags_raw = (data.get("tags") or "").strip()
    tags = [t.strip().lower() for t in tags_raw.split(",") if t.strip()]

    if not url:
        return _render_edit(request, row, error="URL is required.")
    if not (url.startswith("http://") or url.startswith("https://")):
        return _render_edit(request, row, error="URL must start with http:// or https://")

    try:
        await db.update_fields(
            link_id,
            title=title,
            description=description,
            tags=tags,
            url=url if url != row.url else None,
        )
    except Exception as e:  # noqa: BLE001
        log.exception("Edit failed for #%s", link_id)
        return _render_edit(request, row, error=f"Update failed: {e}")

    raise web.HTTPFound(f"/link/{link_id}")


def _render_edit(request: web.Request, row: LinkRow, *, error: str | None) -> web.Response:
    body = aiohttp_jinja2.render_string(
        "edit_body.html",
        request,
        {"r": row, "error": error},
    )
    html_text = aiohttp_jinja2.render_string(
        "base.html",
        request,
        {"title": f"Edit #{row.id}", "total": 0, "q": "", "body": body},
    )
    return web.Response(text=html_text, content_type="text/html")


async def _healthz(_request: web.Request) -> web.Response:
    return web.Response(text="ok")


def _json_default(o: Any) -> Any:
    if isinstance(o, datetime):
        return o.isoformat()
    raise TypeError


def build_web_app(cfg: Config, db: Database) -> web.Application:
    middlewares = []
    if cfg.web_auth_enabled:
        middlewares.append(_basic_auth_required(cfg))
    else:
        log.warning("Web UI auth DISABLED (no WEB_UI_USER/WEB_UI_PASSWORD set).")
    app = web.Application(middlewares=middlewares)
    app["db"] = db
    aiohttp_jinja2.setup(
        app,
        loader=jinja2.DictLoader(
            {
                "base.html": BASE_TEMPLATE,
                "list_body.html": LIST_BODY_TEMPLATE,
                "detail_body.html": DETAIL_BODY_TEMPLATE,
                "edit_body.html": EDIT_BODY_TEMPLATE,
            }
        ),
        autoescape=True,
    )
    app.router.add_get("/healthz", _healthz)
    app.router.add_get("/", _index)
    app.router.add_get("/link/{id}", _detail)
    app.router.add_get("/link/{id}/edit", _edit_form)
    app.router.add_post("/link/{id}/edit", _edit_submit)
    app.router.add_post("/link/{id}/hide", _hide_toggle)
    app.router.add_post("/link/{id}/delete", _delete)
    return app
