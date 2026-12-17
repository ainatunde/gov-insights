"""Admin authentication dependencies for /admin and privileged API routes."""
from __future__ import annotations

import secrets

from fastapi import Header, HTTPException, Request

from app.config import get_settings


def require_admin(request: Request, x_api_key: str | None = Header(default=None)) -> None:
    """Allow in debug mode when no ADMIN_API_KEY is set; enforce key otherwise."""
    settings = get_settings()
    configured = (settings.admin_api_key or "").strip()
    if not configured:
        if settings.debug:
            return
        raise HTTPException(status_code=403, detail="Admin access requires ADMIN_API_KEY in non-debug mode")

    cookie_key = request.cookies.get("gov_admin_key", "")
    candidate = x_api_key or cookie_key
    if not candidate or not secrets.compare_digest(candidate, configured):
        raise HTTPException(status_code=401, detail="Invalid or missing admin credentials")
