"""Optional HTTP basic auth for the tg-fetcher UI.

Enabled when UI_PASSWORD env var is set. UI_USERNAME defaults to 'admin'.
For compat with the existing bot deployment, WEB_UI_USER / WEB_UI_PASSWORD
are accepted as fallbacks. /health is always public so Fly health checks
don't need credentials.
"""
from __future__ import annotations

import hmac
import os

from flask import Response, request


def _required_creds() -> tuple[str, str] | None:
    pwd = (os.environ.get("UI_PASSWORD") or os.environ.get("WEB_UI_PASSWORD") or "").strip()
    if not pwd:
        return None
    user = (
        os.environ.get("UI_USERNAME")
        or os.environ.get("WEB_UI_USER")
        or "admin"
    )
    return user, pwd


def _check(auth) -> bool:
    creds = _required_creds()
    if creds is None:
        return True
    if auth is None:
        return False
    user, pwd = creds
    return (
        hmac.compare_digest(auth.username or "", user)
        and hmac.compare_digest(auth.password or "", pwd)
    )


def init_auth(app):
    @app.before_request
    def _guard():
        if request.path == "/health":
            return None
        if _check(request.authorization):
            return None
        if _required_creds() is None:
            return None
        return Response(
            "Authentication required",
            401,
            {"WWW-Authenticate": 'Basic realm="tg-fetcher-ui"'},
        )

    return app
