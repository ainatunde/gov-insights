"""Admin authentication dependencies for /admin and privileged API routes."""
from __future__ import annotations

import secrets

from fastapi import Header, HTTPException, Request

from app.config import get_settings

ADMIN_COOKIE_NAME = "gov_admin_key"


class AdminLoginRequired(Exception):
    """Raised when an interactive browser visits /admin without an authenticated session."""


def verify_admin_key(candidate: str | None) -> bool:
    settings = get_settings()
    configured = (settings.admin_api_key or "").strip()
    if not configured:
        return settings.debug
    return bool(candidate and secrets.compare_digest(candidate, configured))


def require_admin(request: Request, x_api_key: str | None = Header(default=None)) -> None:
    """Allow in debug mode when no ADMIN_API_KEY is set; enforce key otherwise."""
    settings = get_settings()
    configured = (settings.admin_api_key or "").strip()
    if not configured:
        if settings.debug:
            return
        raise HTTPException(status_code=403, detail="Admin access requires ADMIN_API_KEY in non-debug mode")

    cookie_key = request.cookies.get(ADMIN_COOKIE_NAME, "")
    candidate = x_api_key or cookie_key
    if not candidate or not secrets.compare_digest(candidate, configured):
        accept = request.headers.get("accept", "")
        if request.method == "GET" and "text/html" in accept and x_api_key is None:
            raise AdminLoginRequired()
        raise HTTPException(status_code=401, detail="Invalid or missing admin credentials")
