"""Safe portrait downloading and local WebP caching for officials."""
from __future__ import annotations

import inspect
import logging
from collections.abc import Callable
from urllib.parse import urljoin

import httpx
from sqlmodel import Session

from app.media.store import ImageRejected, store_webp_bytes
from app.models import Official, utcnow
from app.net.safe_url import UnsafeUrlError, validate_public_https_url

log = logging.getLogger("media.portraits")

MAX_PORTRAIT_BYTES = 6 * 1024 * 1024
MAX_REDIRECTS = 5

FetchFn = Callable[..., bytes | None]


def _default_fetch(url: str, max_bytes: int = MAX_PORTRAIT_BYTES) -> bytes | None:
    current_url = validate_public_https_url(url)
    with httpx.Client(
        timeout=20.0,
        headers={"User-Agent": "gov-insights/0.1 (+portrait-cache)"},
        follow_redirects=False,
    ) as client:
        for _ in range(MAX_REDIRECTS + 1):
            with client.stream("GET", current_url) as response:
                if response.status_code in (301, 302, 303, 307, 308):
                    location = response.headers.get("location")
                    if not location:
                        return None
                    current_url = validate_public_https_url(urljoin(current_url, location))
                    continue
                response.raise_for_status()
                buf = bytearray()
                for chunk in response.iter_bytes():
                    buf.extend(chunk)
                    if len(buf) > max_bytes:
                        raise ValueError("Portrait download exceeded 6 MB limit")
                return bytes(buf)
    return None


def _invoke_fetcher(fetcher: FetchFn, url: str) -> bytes | None:
    try:
        params = [
            p
            for p in inspect.signature(fetcher).parameters.values()
            if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]
        if len(params) >= 2:
            return fetcher(url, MAX_PORTRAIT_BYTES)
    except (TypeError, ValueError):
        pass
    return fetcher(url)


def cache_official_portrait(
    session: Session,
    official: Official,
    *,
    fetcher: FetchFn | None = None,
) -> str | None:
    """Download, validate, convert to WebP, and cache an official's portrait locally."""
    if official.portrait_path:
        return official.portrait_path
    url = (official.portrait_url or "").strip()
    if not url:
        return None

    try:
        if fetcher is None:
            raw_bytes = _default_fetch(url, MAX_PORTRAIT_BYTES)
        else:
            raw_bytes = _invoke_fetcher(fetcher, url)
        if not raw_bytes or len(raw_bytes) > MAX_PORTRAIT_BYTES:
            return None
        local_path = store_webp_bytes(raw_bytes)
    except (UnsafeUrlError, ImageRejected, httpx.HTTPError, ValueError) as exc:
        log.warning("Portrait cache failed for official %s (%s): %s", official.slug, url, exc)
        return None
    except Exception as exc:  # noqa: BLE001
        log.warning("Unexpected portrait cache error for official %s: %s", official.slug, exc)
        return None

    official.portrait_path = local_path
    official.updated_at = utcnow()
    session.add(official)
    session.commit()
    return local_path
