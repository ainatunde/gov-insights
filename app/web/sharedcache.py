"""Generation-keyed shared response cache backed by Redis with in-memory fallback."""
from __future__ import annotations

import json
import threading
from collections.abc import Callable
from typing import Any

from app.cache import cache_clear, cache_get, cache_set

_gen_lock = threading.Lock()
_GEN_KEY = "govinsights:cache_generation"


def current_generation() -> int:
    raw = cache_get(_GEN_KEY)
    if raw is None:
        return 1
    try:
        return int(raw)
    except (TypeError, ValueError):
        return 1


def bump_generation() -> int:
    """Increment the cache generation so all previously cached payloads become invisible at once."""
    with _gen_lock:
        nxt = current_generation() + 1
        cache_set(_GEN_KEY, str(nxt), ttl_seconds=86400 * 7)
        return nxt


def reset_shared_cache() -> None:
    cache_clear()


def cached_json_or_compute(namespace: str, key_parts: str, compute: Callable[[], Any], *, ttl_seconds: int = 120) -> Any:
    gen = current_generation()
    full_key = f"govinsights:g{gen}:{namespace}:{key_parts}"
    hit = cache_get(full_key)
    if isinstance(hit, str):
        try:
            return json.loads(hit)
        except json.JSONDecodeError:
            pass
    value = compute()
    cache_set(full_key, json.dumps(value, default=str), ttl_seconds=ttl_seconds)
    return value
