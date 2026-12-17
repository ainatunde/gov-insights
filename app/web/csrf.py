"""Cross-site request forgery guard for /admin state-changing requests."""
from __future__ import annotations

import logging
import re
from urllib.parse import urlsplit

from starlette.responses import PlainTextResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from app.config import get_settings

log = logging.getLogger("gov_insights.csrf")

Origin = tuple[str, str, int]
_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "TRACE"})
_DEFAULT_PORT = {"http": 80, "https": 443}
_SERIALISED_ORIGIN = re.compile(r"(?i)(https?)://([^/?#@\s,\\]+)")
_HOST = re.compile(r"([A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?)(?::([0-9]{1,5}))?")
_IPV6_HOST = re.compile(r"\[([0-9A-Fa-f:.]+)\](?::([0-9]{1,5}))?")


def _host_port(hostport: str, scheme: str) -> tuple[str, int] | None:
    match = _IPV6_HOST.fullmatch(hostport) or _HOST.fullmatch(hostport)
    if match is None:
        return None
    host, port_text = match.group(1).lower(), match.group(2)
    port = int(port_text) if port_text is not None else _DEFAULT_PORT[scheme]
    if not 0 < port < 65536:
        return None
    return host, port


def parse_origin(value: str) -> Origin | None:
    match = _SERIALISED_ORIGIN.fullmatch((value or "").strip())
    if match is None:
        return None
    scheme = match.group(1).lower()
    parsed = _host_port(match.group(2), scheme)
    if parsed is None:
        return None
    return scheme, parsed[0], parsed[1]


def referer_origin(value: str) -> Origin | None:
    try:
        parts = urlsplit(value)
    except ValueError:
        return None
    if parts.scheme.lower() not in _DEFAULT_PORT or not parts.netloc or "@" in parts.netloc:
        return None
    return parse_origin(f"{parts.scheme}://{parts.netloc}")


def trusted_origins(raw: str) -> frozenset[Origin]:
    parsed: set[Origin] = set()
    for entry in (raw or "").split(","):
        entry = entry.strip()
        if not entry:
            continue
        origin = parse_origin(entry)
        if origin is not None:
            parsed.add(origin)
    return frozenset(parsed)


class AdminCsrfMiddleware:
    """Reject cross-origin POST/PUT/PATCH/DELETE requests to /admin."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        method = scope.get("method", "GET").upper()
        path = scope.get("path", "")
        if method in _SAFE_METHODS or not (path == "/admin" or path.startswith("/admin/")):
            await self.app(scope, receive, send)
            return

        headers = {k.decode("latin1").lower(): v.decode("latin1") for k, v in scope.get("headers", [])}
        scheme = (scope.get("scheme") or "http").lower()
        host_header = headers.get("host", "")
        self_origin = parse_origin(f"{scheme}://{host_header}") if host_header else None

        allowed = set(trusted_origins(get_settings().admin_trusted_origins))
        if self_origin is not None:
            allowed.add(self_origin)

        origin_hdr = headers.get("origin")
        referer_hdr = headers.get("referer")
        candidate = parse_origin(origin_hdr) if origin_hdr is not None else (
            referer_origin(referer_hdr) if referer_hdr is not None else None
        )
        # Allow programmatic X-API-Key automation without browser Origin header
        has_api_key = bool(headers.get("x-api-key"))
        if candidate is None and has_api_key:
            await self.app(scope, receive, send)
            return

        if candidate is None or candidate not in allowed:
            log.warning("CSRF rejected %s %s origin=%r referer=%r", method, path, origin_hdr, referer_hdr)
            resp = PlainTextResponse("CSRF origin check failed", status_code=403)
            await resp(scope, receive, send)
            return

        await self.app(scope, receive, send)
