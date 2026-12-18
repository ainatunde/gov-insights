"""Mention velocity, story deduplication, and sentiment aggregation across curated news and GDELT GKG."""
from __future__ import annotations

import json
import re
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlparse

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

_OUTLET_NAMES = (
    "channels television",
    "channels tv",
    "channelstv",
    "premium times nigeria",
    "premium times",
    "punch newspapers",
    "the punch",
    "punch",
    "vanguard news",
    "vanguard nigeria",
    "vanguard",
    "daily trust nigeria",
    "daily trust",
    "thecable",
    "the cable",
    "sahara reporters",
    "saharareporters",
    "arise news",
    "arise tv",
    "leadership newspaper",
    "leadership",
    "daily post nigeria",
    "daily post",
    "dailypost",
    "the nation newspaper",
    "the nation",
    "thenation",
    "thisday live",
    "thisday",
    "this day",
    "nigerian tribune",
    "tribune online",
    "tribune",
    "the guardian nigeria",
    "guardian nigeria",
    "the guardian",
    "guardian",
    "nairametrics",
    "businessday ng",
    "businessday",
    "business day",
    "peoples gazette",
    "blueprint newspapers",
    "blueprint",
    "daily independent",
    "independent nigeria",
    "the sun nigeria",
    "the sun",
    "sun news",
    "politics nigeria",
    "pulse nigeria",
    "legit\\.ng",
    "legit",
    "news agency of nigeria",
    "reuters",
    "bbc news",
    "bbc",
    "al jazeera",
    "associated press",
    "ap news",
    "cnn",
    "afp",
    "tvc news",
    "ait live",
    "ait",
)
_OUTLET_ALTERNATION = "|".join(_OUTLET_NAMES)
_TRAILING_OUTLET_RE = re.compile(
    rf"(?:\s*(?:-|—|–|\||::)\s*(?:{_OUTLET_ALTERNATION})(?:\.[a-z.]{{2,6}})?)\s*$",
    re.IGNORECASE,
)
_LEADING_OUTLET_RE = re.compile(
    rf"^\s*(?:(?:{_OUTLET_ALTERNATION})(?:\.[a-z.]{{2,6}})?\s*(?::|-|—|–|\|)\s*)+",
    re.IGNORECASE,
)
_BRACKET_TAG_RE = re.compile(
    r"(?:\[(?:updated?|breaking|just in|photos?|videos?|watch|exclusive|opinion|editorial)\]"
    r"|\((?:updated?|breaking|just in|photos?|videos?|watch|exclusive)\))",
    re.IGNORECASE,
)
_LEADING_PREFIX_RE = re.compile(
    r"^\s*(?:(?:updated?|breaking|just\s+in|exclusive|opinion|editorial|watch|video)\s*[:\-–—]\s*)+",
    re.IGNORECASE,
)
_NON_ALNUM_SPACE_RE = re.compile(r"[^a-z0-9\s]+")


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


def _normalize_domain(domain: str | None, url: str | None = None) -> str:
    """Normalize a publisher domain from explicit domain field or article URL."""
    raw = (domain or "").strip().lower()
    if not raw and url:
        try:
            raw = (urlparse(url.strip()).netloc or "").strip().lower()
        except ValueError:
            raw = ""
    if not raw:
        return ""
    if ":" in raw:
        raw = raw.split(":", 1)[0]
    if raw.startswith("www."):
        raw = raw[4:]
    return raw.strip(".")


def _story_fingerprint(title: str) -> str:
    """Return a canonical headline signature so syndicated duplicates map to one story."""
    cleaned = (title or "").strip().lower()
    if not cleaned:
        return ""

    cleaned = _BRACKET_TAG_RE.sub(" ", cleaned)
    cleaned = _LEADING_PREFIX_RE.sub("", cleaned)
    cleaned = _LEADING_OUTLET_RE.sub("", cleaned)

    while True:
        updated = _TRAILING_OUTLET_RE.sub("", cleaned).strip()
        if updated == cleaned:
            break
        cleaned = updated

    cleaned = _NON_ALNUM_SPACE_RE.sub(" ", cleaned)
    tokens = cleaned.split()
    if not tokens:
        return ""
    return " ".join(tokens)


def trending_officials(
    session: Session,
    *,
    days: int = 7,
    limit: int = 10,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Return top verified officials ranked by deduplicated story velocity and coverage breadth."""
    window_days = max(1, int(days))
    safe_limit = max(1, int(limit))
    ref_now = _aware_utc(now) or utcnow()

    cache_key: str | None = None
    if window_days == 7 and now is None:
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

    cutoff_window = ref_now - timedelta(days=window_days)
    cutoff_24h = ref_now - timedelta(hours=24)
    cutoff_baseline_start = ref_now - timedelta(days=window_days + 21)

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
    window_stories: dict[int, set[str]] = defaultdict(set)
    window_publishers: dict[int, set[str]] = defaultdict(set)
    baseline_stories: dict[int, set[str]] = defaultdict(set)
    story_groups: dict[int, dict[str, dict[str, Any]]] = defaultdict(dict)

    def _record_mention(
        *,
        official_id: int,
        source_kind: str,
        record_id: int | None,
        title: str | None,
        url: str | None,
        domain: str | None,
        published_at: datetime | None,
        fetched_at: datetime | None,
        sentiment: float,
    ) -> None:
        if official_id not in verified_officials:
            return
        ts = _aware_utc(published_at or fetched_at)
        if ts is None or ts > ref_now or ts < cutoff_baseline_start:
            return

        clean_title = (title or "").strip()
        clean_url = (url or "").strip()
        fp = _story_fingerprint(clean_title)
        if not fp:
            fp = clean_url.lower() if clean_url else f"{source_kind}:{record_id or 0}"

        if ts < cutoff_window:
            baseline_stories[official_id].add(fp)
            return

        mentions_window[official_id] += 1
        if ts >= cutoff_24h:
            mentions_24h[official_id] += 1
        sentiment_scores[official_id].append(sentiment)
        window_stories[official_id].add(fp)

        pub_domain = _normalize_domain(domain, clean_url)
        if pub_domain:
            window_publishers[official_id].add(pub_domain)

        existing = story_groups[official_id].get(fp)
        if existing is None:
            story_groups[official_id][fp] = {
                "title": clean_title or clean_url or fp,
                "url": clean_url,
                "publisher": pub_domain,
                "published_at": ts,
                "count": 1,
            }
        else:
            existing["count"] += 1
            should_replace = False
            if not existing["title"] and clean_title:
                should_replace = True
            elif ts > existing["published_at"] and (clean_title or not existing["title"]):
                should_replace = True
            elif ts == existing["published_at"] and not existing["publisher"] and pub_domain:
                should_replace = True
            if should_replace:
                existing["title"] = clean_title or clean_url or existing["title"]
                existing["url"] = clean_url or existing["url"]
                existing["publisher"] = pub_domain or existing["publisher"]
                existing["published_at"] = ts

    curated_rows = session.exec(
        select(
            CuratedItemOfficial.official_id,
            CuratedItem.id,
            CuratedItem.title,
            CuratedItem.url,
            CuratedItem.publisher_domain,
            CuratedItem.published_at,
            CuratedItem.fetched_at,
            CuratedItem.sentiment_score,
        ).join(CuratedItem, CuratedItemOfficial.item_id == CuratedItem.id)
    )
    for official_id, item_id, title, url, publisher_domain, published_at, fetched_at, score in curated_rows:
        _record_mention(
            official_id=official_id,
            source_kind="curated",
            record_id=item_id,
            title=title,
            url=url,
            domain=publisher_domain,
            published_at=published_at,
            fetched_at=fetched_at,
            sentiment=float(score or 0.0),
        )

    gkg_rows = session.exec(
        select(
            GkgArticleOfficial.official_id,
            GkgArticle.id,
            GkgArticle.title,
            GkgArticle.url,
            GkgArticle.domain,
            GkgArticle.published_at,
            GkgArticle.fetched_at,
            GkgArticle.tone,
        ).join(GkgArticle, GkgArticleOfficial.article_id == GkgArticle.id)
    )
    for official_id, article_id, title, url, domain, published_at, fetched_at, tone in gkg_rows:
        _record_mention(
            official_id=official_id,
            source_kind="gkg",
            record_id=article_id,
            title=title,
            url=url,
            domain=domain,
            published_at=published_at,
            fetched_at=fetched_at,
            sentiment=_normalize_gkg_tone(float(tone or 0.0)),
        )

    results: list[dict[str, Any]] = []
    for official_id, count_window in mentions_window.items():
        if count_window <= 0:
            continue
        official = verified_officials[official_id]
        scores = sentiment_scores.get(official_id) or []
        avg_sentiment = round(sum(scores) / len(scores), 4) if scores else 0.0
        label_val = _sentiment_label(avg_sentiment)

        unique_stories_7d = len(window_stories.get(official_id, set()))
        independent_publishers_7d = len(window_publishers.get(official_id, set()))
        prior_21d_unique = len(baseline_stories.get(official_id, set()))
        baseline_weekly_avg = round(prior_21d_unique / 3.0, 2)
        velocity_ratio = round(unique_stories_7d / max(1.0, baseline_weekly_avg), 2)

        sorted_drivers = sorted(
            story_groups.get(official_id, {}).values(),
            key=lambda item: (item["count"], item["published_at"]),
            reverse=True,
        )[:3]
        drivers = [
            {
                "title": d["title"],
                "url": d["url"],
                "publisher": d["publisher"],
                "published_at": d["published_at"].isoformat(),
            }
            for d in sorted_drivers
        ]

        results.append(
            {
                "official": official.model_dump(mode="json"),
                "mentions_7d": count_window,
                "mentions_24h": mentions_24h.get(official_id, 0),
                "avg_sentiment": avg_sentiment,
                "label": label_val,
                "sentiment_label": label_val,
                "unique_stories_7d": unique_stories_7d,
                "independent_publishers_7d": independent_publishers_7d,
                "baseline_weekly_avg": baseline_weekly_avg,
                "velocity_ratio": velocity_ratio,
                "drivers": drivers,
            }
        )

    results.sort(
        key=lambda row: (
            row["unique_stories_7d"],
            row["independent_publishers_7d"],
            row["mentions_7d"],
            row["mentions_24h"],
            row["avg_sentiment"],
        ),
        reverse=True,
    )
    trimmed = results[:safe_limit]

    if cache_key is not None:
        cache_set(cache_key, json.dumps(trimmed, ensure_ascii=False), ttl_seconds=60)

    return trimmed
