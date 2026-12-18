"""In-memory sliding-window rate limiter dependency for FastAPI routes."""
from __future__ import annotations

import threading
import time
from collections import defaultdict, deque
from collections.abc import Callable

from fastapi import HTTPException, Request

from app.config import get_settings

_lock = threading.Lock()
_windows: dict[tuple[str, str], deque[float]] = defaultdict(deque)


def _client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        first = forwarded.split(",", 1)[0].strip()
        if first:
            return first
    if request.client and request.client.host:
        return request.client.host
    return "unknown"


def rate_limit(
    bucket: str,
    max_requests: int | None = None,
    window_seconds: int = 60,
) -> Callable[[Request], None]:
    """Return a FastAPI dependency enforcing a per-IP sliding-window rate limit."""

    def _dependency(request: Request) -> None:
        limit = max_requests if max_requests is not None else get_settings().rate_limit_per_minute
        if limit <= 0 or window_seconds <= 0:
            return

        key = (bucket, _client_ip(request))
        now = time.monotonic()
        cutoff = now - window_seconds

        with _lock:
            if len(_windows) > 4096:
                stale_keys = [k for k, dq in _windows.items() if not dq or dq[-1] <= cutoff]
                for k in stale_keys:
                    _windows.pop(k, None)

            timestamps = _windows[key]
            while timestamps and timestamps[0] <= cutoff:
                timestamps.popleft()
            if len(timestamps) >= limit:
                raise HTTPException(status_code=429, detail="Rate limit exceeded")
            timestamps.append(now)

    return _dependency


def reset_rate_limits() -> None:
    """Clear all sliding-window rate limit counters (intended for unit tests)."""
    with _lock:
        _windows.clear()
