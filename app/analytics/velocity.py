"""Mention velocity and sentiment aggregation across curated news and GDELT GKG articles."""
from __future__ import annotations

import json
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import func
from sqlmodel import Session, select

from app.cache import cache_get, cache_set
from app.models import (
    CuratedItem,
    CuratedItemOfficial,
    GkgArticle,
    GkgArticleOfficial,
    Official,
    utcnow,
)


def _aware_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _sentiment_label(score: float) -> str:
    if score >= 0.05:
        return "positive"
    if score <= -0.05:
        return "negative"
    return "neutral"


def _normalize_gkg_tone(tone: float) -> float:
    return max(-1.0, min(1.0, float(tone) / 10.0))


def trending_officials(session: Session, *, days: int = 7, limit: int = 10) -> list[dict[str, Any]]:
    """Return top verified officials ranked by recent mention velocity across RSS/Google News and GDELT."""
    window_days = max(1, int(days))
    safe_limit = max(1, int(limit))

    cache_key: str | None = None
    if window_days == 7:
        curated_links_count = session.exec(select(func.count(CuratedItemOfficial.id))).one()
        gkg_links_count = session.exec(select(func.count(GkgArticleOfficial.id))).one()
        cache_key = f"analytics:velocity:d7:l{safe_limit}:c{curated_links_count}:g{gkg_links_count}"
        cached = cache_get(cache_key)
        if isinstance(cached, str):
            try:
                loaded = json.loads(cached)
                if isinstance(loaded, list):
                    return loaded
            except ValueError:
                pass

    now = utcnow()
    cutoff_window = now - timedelta(days=window_days)
    cutoff_24h = now - timedelta(hours=24)

    verified_officials = {
        o.id: o
        for o in session.exec(
            select(Official).where(Official.active == True, Official.publication_status == "verified")  # noqa: E712
        )
        if o.id is not None
    }
    if not verified_officials:
        return []

    mentions_window: dict[int, int] = defaultdict(int)
    mentions_24h: dict[int, int] = defaultdict(int)
    sentiment_scores: dict[int, list[float]] = defaultdict(list)

    curated_rows = session.exec(
        select(CuratedItemOfficial.official_id, CuratedItem.published_at, CuratedItem.fetched_at, CuratedItem.sentiment_score)
        .join(CuratedItem, CuratedItemOfficial.item_id == CuratedItem.id)
    )
    for official_id, published_at, fetched_at, score in curated_rows:
        if official_id not in verified_officials:
            continue
        ts = _aware_utc(published_at or fetched_at)
        if ts is None or ts < cutoff_window:
            continue
        mentions_window[official_id] += 1
        if ts >= cutoff_24h:
            mentions_24h[official_id] += 1
        sentiment_scores[official_id].append(float(score or 0.0))

    gkg_rows = session.exec(
        select(GkgArticleOfficial.official_id, GkgArticle.published_at, GkgArticle.fetched_at, GkgArticle.tone)
        .join(GkgArticle, GkgArticleOfficial.article_id == GkgArticle.id)
    )
    for official_id, published_at, fetched_at, tone in gkg_rows:
        if official_id not in verified_officials:
            continue
        ts = _aware_utc(published_at or fetched_at)
        if ts is None or ts < cutoff_window:
            continue
        mentions_window[official_id] += 1
        if ts >= cutoff_24h:
            mentions_24h[official_id] += 1
        sentiment_scores[official_id].append(_normalize_gkg_tone(float(tone or 0.0)))

    results: list[dict[str, Any]] = []
    for official_id, count_window in mentions_window.items():
        if count_window <= 0:
            continue
        official = verified_officials[official_id]
        scores = sentiment_scores.get(official_id) or []
        avg_sentiment = round(sum(scores) / len(scores), 4) if scores else 0.0
        results.append(
            {
                "official": official.model_dump(mode="json"),
                "mentions_7d": count_window,
                "mentions_24h": mentions_24h.get(official_id, 0),
                "avg_sentiment": avg_sentiment,
                "label": _sentiment_label(avg_sentiment),
            }
        )

    results.sort(
        key=lambda row: (row["mentions_7d"], row["mentions_24h"], row["avg_sentiment"]),
        reverse=True,
    )
    trimmed = results[:safe_limit]

    if cache_key is not None:
        cache_set(cache_key, json.dumps(trimmed, ensure_ascii=False), ttl_seconds=60)

    return trimmed
