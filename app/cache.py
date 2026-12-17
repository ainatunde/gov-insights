"""Lightweight Redis cache with automatic in-memory TTL fallback."""
from __future__ import annotations

import threading
import time
from typing import Any

from app.config import get_settings

_lock = threading.Lock()
_mem: dict[str, tuple[float, Any]] = {}
_redis_client = None
_redis_checked = False


def _get_redis():
    global _redis_client, _redis_checked
    if _redis_checked:
        return _redis_client
    _redis_checked = True
    url = get_settings().redis_cache_url or get_settings().redis_url
    if not url:
        return None
    try:
        import redis

        client = redis.from_url(url, socket_timeout=0.5, socket_connect_timeout=0.5)
        client.ping()
        _redis_client = client
    except Exception:
        _redis_client = None
    return _redis_client


def cache_get(key: str) -> Any | None:
    client = _get_redis()
    if client is not None:
        try:
            raw = client.get(key)
            if raw is not None:
                return raw.decode("utf-8") if isinstance(raw, bytes) else raw
        except Exception:
            pass
    now = time.monotonic()
    with _lock:
        entry = _mem.get(key)
        if entry is None:
            return None
        expires_at, value = entry
        if expires_at <= now:
            _mem.pop(key, None)
            return None
        return value


def cache_set(key: str, value: Any, ttl_seconds: int = 120) -> None:
    client = _get_redis()
    if client is not None:
        try:
            client.setex(key, ttl_seconds, value)
            return
        except Exception:
            pass
    with _lock:
        if len(_mem) > 512:
            now = time.monotonic()
            for k in [k for k, (exp, _) in _mem.items() if exp <= now]:
                _mem.pop(k, None)
        _mem[key] = (time.monotonic() + max(1, ttl_seconds), value)


def cache_clear() -> None:
    with _lock:
        _mem.clear()
