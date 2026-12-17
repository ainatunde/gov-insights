"""Direct RSS and official-bulletin feed ingestion with cross-source deduplication."""
from __future__ import annotations

import hashlib
import logging
import re
from collections.abc import Callable
from datetime import UTC, datetime
from html import unescape
from typing import Any
from urllib.parse import urlsplit

import feedparser
import httpx
from sqlmodel import Session, select

from app.curation.entity_linking import link_item_to_officials
from app.curation.google_news import existing_dedup_keys, normalize_publisher_domain, title_dedup_key
from app.models import CuratedItem, Source, SourceType, utcnow
from app.sentiment.analyzer import analyze_sentiment

log = logging.getLogger("curation.rss")

_HTML_TAG_RE = re.compile(r"<[^>]+>")
_ALLOWED_TYPES = (SourceType.RSS.value, SourceType.OFFICIAL.value)


def _clean_text(text: str | None, limit: int) -> str:
    stripped = _HTML_TAG_RE.sub(" ", text or "")
    return " ".join(unescape(stripped).split())[:limit]


def _default_fetch(url: str) -> bytes:
    with httpx.Client(
        timeout=15.0,
        follow_redirects=True,
        headers={"User-Agent": "gov-insights/0.1 (+rss-curation)"},
    ) as client:
        response = client.get(url)
        response.raise_for_status()
        return response.content


def parse_rss_entries(raw_bytes: bytes | str, *, default_domain: str = "") -> list[dict[str, Any]]:
    """Parse RSS/Atom bytes with ``feedparser`` into normalized item dicts."""
    parsed = feedparser.parse(raw_bytes)
    entries: list[dict[str, Any]] = []
    for entry in parsed.entries:
        link = str(entry.get("link") or "").strip()
        title = _clean_text(entry.get("title"), 300)
        if not link.startswith(("http://", "https://")) or not title:
            continue

        published_at: datetime | None = None
        stamp = entry.get("published_parsed") or entry.get("updated_parsed")
        if stamp:
            published_at = datetime(*stamp[:6], tzinfo=UTC)

        summary = _clean_text(entry.get("summary") or entry.get("description"), 800) or None
        pub_domain = normalize_publisher_domain(link) or default_domain
        entries.append(
            {
                "external_id": str(entry.get("id") or entry.get("guid") or "")[:200] or None,
                "title": title,
                "url": link[:1000],
                "publisher_domain": pub_domain[:120],
                "summary": summary,
                "published_at": published_at,
            }
        )
    return entries


def ingest_rss_sources(
    session: Session,
    *,
    fetcher: Callable[[str], bytes] | None = None,
) -> dict[str, Any]:
    """Fetch and store items from all active RSS and official sources."""
    sources = list(
        session.exec(
            select(Source).where(
                Source.active == True,
                Source.source_type.in_(_ALLOWED_TYPES),
            )
        )
    )
    summary: dict[str, Any] = {"status": "ok", "sources": len(sources), "fetched": 0, "stored": 0, "errors": []}
    if not sources:
        return summary

    fetch_fn = fetcher or _default_fetch
    seen_pairs, seen_urls = existing_dedup_keys(session)

    for source in sources:
        source_domain = normalize_publisher_domain(source.url) or (urlsplit(source.url).hostname or "").lower()
        try:
            raw_bytes = fetch_fn(source.url)
            entries = parse_rss_entries(raw_bytes, default_domain=source_domain)
        except Exception as exc:  # noqa: BLE001
            err_msg = f"{type(exc).__name__}: {exc}"[:180]
            log.warning("RSS ingest failed for %s: %s", source.slug, err_msg)
            source.last_error = err_msg
            source.last_fetched_at = utcnow()
            session.add(source)
            summary["errors"].append({"source": source.slug, "error": err_msg})
            continue

        category = "official_bulletin" if source.source_type == SourceType.OFFICIAL.value else "governance"
        for entry in entries:
            summary["fetched"] += 1
            tkey = title_dedup_key(entry["title"])
            pair = (tkey, entry["publisher_domain"])
            if not tkey or pair in seen_pairs or entry["url"] in seen_urls:
                continue

            score, label = analyze_sentiment(f"{entry['title']} {entry.get('summary') or ''}")
            ext_id = entry["external_id"] or ("rss:" + hashlib.sha1(entry["url"].encode("utf-8")).hexdigest()[:20])
            item = CuratedItem(
                source_id=source.id,  # type: ignore[arg-type]
                external_id=ext_id,
                title=entry["title"],
                url=entry["url"],
                publisher_domain=entry["publisher_domain"],
                summary=entry.get("summary"),
                published_at=entry.get("published_at"),
                sentiment_score=score,
                sentiment_label=label,
                country_code=source.country_code or "NG",
                category=category,
            )
            session.add(item)
            session.flush()
            link_item_to_officials(session, item)

            seen_pairs.add(pair)
            seen_urls.add(entry["url"])
            summary["stored"] += 1

        source.last_fetched_at = utcnow()
        source.last_error = None
        session.add(source)

    session.commit()
    return summary
