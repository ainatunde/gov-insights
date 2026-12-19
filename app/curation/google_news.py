"""Google News RSS collectors for Nigerian governance, judiciary, LGA, and oversight beats."""
from __future__ import annotations

import hashlib
import logging
import re
import time
import xml.etree.ElementTree as ET
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from urllib.parse import quote_plus, urlsplit

import httpx
from sqlmodel import Session, select

from app.curation.entity_linking import link_item_to_officials
from app.models import CuratedItem, Official, Source, SourceType, SystemSetting, utcnow
from app.people.normalize import normalize_name
from app.sentiment.analyzer import analyze_sentiment

log = logging.getLogger("curation.google_news")

BEATS_SOURCE_SLUG = "google-news-beats"
TARGETED_SOURCE_SLUG = "google-news-targeted"
OFFICIAL_CURSOR_KEY = "google_news_official_cursor"

MAX_ITEMS_PER_FEED = 25
DEDUP_WINDOW_HOURS = 72
DEFAULT_DELAY_SECONDS = 0.5

MARKET_LOCALES: dict[str, tuple[str, str, str]] = {
    "NG": ("en-NG", "NG", "NG:en"),
}

# (category, query) pairs covering federal executive, NASS, governors, judiciary, LGAs, and anti-corruption.
NIGERIA_BEATS: list[tuple[str, str]] = [
    (
        "executive",
        '("Tinubu" OR "Federal Executive Council" OR "Minister of" OR "Presidency" OR "Secretary to the Government") Nigeria',
    ),
    (
        "legislature",
        '("Nigerian Senate" OR "House of Representatives" OR "National Assembly" OR "Senate President" OR "Speaker") Nigeria',
    ),
    (
        "governors",
        '("Governor" OR "Governors Forum" OR "State Executive Council" OR "Deputy Governor") Nigeria',
    ),
    (
        "judiciary",
        '("Supreme Court" OR "Court of Appeal" OR "Federal High Court" OR "National Judicial Council" OR "NJC" OR "Election Petition Tribunal") Nigeria',
    ),
    (
        "local_government",
        '("Local Government" OR "LGA chairman" OR "LGA elections" OR "SIEC" OR "local government autonomy" OR "LG autonomy") Nigeria',
    ),
    (
        "anti_corruption",
        '("EFCC" OR "ICPC" OR "INEC" OR "Code of Conduct Bureau" OR "Auditor General") Nigeria',
    ),
    (
        "appointments",
        '("appoints" OR "sworn in" OR "Senate confirms" OR "NJC recommends" OR "resigns as" OR "retires as") Nigeria',
    ),
    (
        "tribunals",
        '("tribunal" OR "Chief Judge" OR "Chief Justice of Nigeria" OR "Attorney General") Nigeria',
    ),
    (
        "infrastructure_projects",
        'Nigeria ("bridge" OR "highway" OR "rail" OR "airport" OR "deep sea port" OR "hydroelectric") ("approved" OR "groundbreaking" OR "commissioned" OR "delayed")',
    ),
    (
        "mou_investments",
        'Nigeria ("MoU" OR "memorandum of understanding" OR "bilateral agreement" OR "investment commitment" OR "FDI") ("signed" OR "billion" OR "million")',
    ),
    (
        "ppp_procurement",
        'Nigeria ("contract awarded" OR "PPP" OR "concession" OR "FEC approved" OR "BPP") ("infrastructure" OR "energy" OR "project")',
    ),
]

_TRAILING_PUBLISHER_RE = re.compile(r"\s+[-|–—]\s+([^|\-–—]{2,60})$")
_NORM_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
_DOMAIN_RE = re.compile(r"^[a-z0-9][a-z0-9.-]*\.[a-z]{2,}$")
_HTML_TAG_RE = re.compile(r"<[^>]+>")


def normalize_publisher_domain(raw: str | None) -> str:
    """Normalize a publisher URL or hostname to its canonical domain."""
    text = (raw or "").strip()
    if not text:
        return ""
    host = (urlsplit(text).hostname or "") if ("://" in text or "/" in text) else text
    host = host.strip().lower().lstrip(".")
    for prefix in ("www.", "m.", "mobile.", "amp.", "news."):
        if host.startswith(prefix) and host.count(".") >= 2:
            host = host[len(prefix) :]
    if host in ("google.com", "news.google.com"):
        return ""
    return host if _DOMAIN_RE.match(host) else ""


def strip_publisher_suffix(title: str, publisher: str | None = None) -> str:
    """Strip Google News's trailing `` - Publisher Name`` suffix from a headline."""
    text = " ".join((title or "").split())
    if not text:
        return ""
    pub = " ".join((publisher or "").split())
    if pub:
        for sep in (" - ", " – ", " — ", " | "):
            suffix = sep + pub
            if text.casefold().endswith(suffix.casefold()) and len(text) > len(suffix) + 10:
                return text[: -len(suffix)].strip()
    match = _TRAILING_PUBLISHER_RE.search(text)
    if match and len(text[: match.start()].strip()) >= 18:
        return text[: match.start()].strip()
    return text


def extract_publisher_domain(item_elem: ET.Element) -> tuple[str, str | None]:
    """Extract ``(publisher_domain, publisher_name)`` from a RSS ``<item>`` element."""
    source_el = item_elem.find("source")
    publisher_name: str | None = None
    source_url = ""
    if source_el is not None:
        raw_name = " ".join((source_el.text or "").split())
        publisher_name = raw_name[:120] if raw_name else None
        source_url = (source_el.attrib.get("url") or "").strip()

    domain = normalize_publisher_domain(source_url)
    if not domain:
        link = (item_elem.findtext("link") or "").strip()
        domain = normalize_publisher_domain(link)
    return domain[:120], publisher_name


def title_dedup_key(title: str) -> str:
    """Canonical lowercase alphanumeric key for cross-source title deduplication."""
    return _NORM_NON_ALNUM_RE.sub(" ", (title or "").lower()).strip()


def build_google_news_url(query: str, *, market: str = "NG", when: str | None = "2d") -> str:
    """Build a localised Google News RSS search URL."""
    hl, gl, ceid = MARKET_LOCALES.get(market.upper(), MARKET_LOCALES["NG"])
    full_query = f"{query} when:{when}" if when and "when:" not in query else query
    return f"https://news.google.com/rss/search?q={quote_plus(full_query)}&hl={hl}&gl={gl}&ceid={ceid}"


def _parse_rfc2822(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = parsedate_to_datetime(value.strip())
        if dt.tzinfo is None:
            return dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC)
    except (TypeError, ValueError):
        return None


def parse_google_news_rss(xml_bytes: bytes | str) -> list[dict]:
    """Parse Google News RSS XML into dicts with real publisher domains."""
    if not xml_bytes:
        return []
    raw = xml_bytes.decode("utf-8", errors="replace") if isinstance(xml_bytes, bytes) else xml_bytes
    try:
        root = ET.fromstring(raw)
    except ET.ParseError:
        return []

    entries: list[dict] = []
    for item in root.findall(".//item"):
        link = (item.findtext("link") or "").strip()
        if not link.startswith(("http://", "https://")):
            continue

        publisher_domain, publisher_name = extract_publisher_domain(item)
        raw_title = item.findtext("title") or ""
        title = strip_publisher_suffix(raw_title, publisher_name)
        if not title:
            continue

        raw_desc = item.findtext("description") or ""
        summary = " ".join(_HTML_TAG_RE.sub(" ", raw_desc).split())[:800] or None
        published_at = _parse_rfc2822(item.findtext("pubDate"))
        entries.append(
            {
                "title": title[:300],
                "url": link[:1000],
                "published_at": published_at,
                "publisher_name": publisher_name,
                "publisher_domain": publisher_domain,
                "summary": summary,
            }
        )
    return entries


def _default_fetch(url: str) -> bytes:
    with httpx.Client(
        timeout=15.0,
        follow_redirects=True,
        headers={"User-Agent": "gov-insights/0.1 (+curation-google-news)"},
    ) as client:
        resp = client.get(url)
        resp.raise_for_status()
        return resp.content


def _get_or_create_source(session: Session, *, slug: str, name: str, url: str) -> Source | None:
    source = session.exec(select(Source).where(Source.slug == slug)).first()
    if source is None:
        source = Source(
            slug=slug,
            name=name,
            source_type=SourceType.GOOGLE_NEWS.value,
            url=url,
            country_code="NG",
            weight=1.0,
            active=True,
        )
        session.add(source)
        session.flush()
    if not source.active:
        return None
    return source


def existing_dedup_keys(session: Session, *, hours: int = DEDUP_WINDOW_HOURS) -> tuple[set[tuple[str, str]], set[str]]:
    """Return recent ``(normalized_title, publisher_domain)`` pairs and known item URLs."""
    cutoff = utcnow() - timedelta(hours=hours)
    rows = session.exec(
        select(CuratedItem.title, CuratedItem.publisher_domain, CuratedItem.url).where(
            CuratedItem.fetched_at >= cutoff
        )
    ).all()
    seen_pairs: set[tuple[str, str]] = set()
    seen_urls: set[str] = set()
    for title, pub_domain, url in rows:
        tkey = title_dedup_key(title or "")
        if tkey:
            seen_pairs.add((tkey, normalize_publisher_domain(pub_domain)))
        if url:
            seen_urls.add(url)
    # Also include older URLs to honor uq_curateditem_url cleanly.
    for url in session.exec(select(CuratedItem.url)):
        if url:
            seen_urls.add(url)
    return seen_pairs, seen_urls


def _external_id_for(entry: dict) -> str:
    tkey = title_dedup_key(entry["title"])
    basis = f"{entry['publisher_domain']}|{tkey}" if tkey else entry["url"]
    return "gnews:" + hashlib.sha1(basis.encode("utf-8")).hexdigest()[:20]


def _persist_entry(
    session: Session,
    source: Source,
    entry: dict,
    *,
    category: str,
    seen_pairs: set[tuple[str, str]],
    seen_urls: set[str],
) -> CuratedItem | None:
    tkey = title_dedup_key(entry["title"])
    pair = (tkey, entry["publisher_domain"])
    if not tkey or pair in seen_pairs or entry["url"] in seen_urls:
        return None

    score, label = analyze_sentiment(f"{entry['title']} {entry.get('summary') or ''}")
    item = CuratedItem(
        source_id=source.id,  # type: ignore[arg-type]
        external_id=_external_id_for(entry),
        title=entry["title"],
        url=entry["url"],
        publisher_domain=entry["publisher_domain"],
        summary=entry.get("summary"),
        published_at=entry.get("published_at"),
        sentiment_score=score,
        sentiment_label=label,
        country_code="NG",
        category=category,
    )
    session.add(item)
    session.flush()
    link_item_to_officials(session, item)

    seen_pairs.add(pair)
    seen_urls.add(entry["url"])
    return item


def ingest_google_news_beats(
    session: Session,
    *,
    fetcher: Callable[[str], bytes] | None = None,
    max_feeds: int = len(NIGERIA_BEATS),
    delay_seconds: float = 0.0,
) -> dict:
    """Ingest Nigeria governance, judicial, LGA, and oversight Google News RSS beats."""
    source = _get_or_create_source(
        session,
        slug=BEATS_SOURCE_SLUG,
        name="Google News Nigeria Beats",
        url="https://news.google.com/rss",
    )
    if source is None:
        return {"status": "disabled", "feeds": 0, "fetched": 0, "stored": 0, "errors": []}

    fetch_fn = fetcher or _default_fetch
    seen_pairs, seen_urls = existing_dedup_keys(session)
    beats = NIGERIA_BEATS[: max(0, max_feeds)]
    summary: dict = {"status": "ok", "feeds": 0, "fetched": 0, "stored": 0, "errors": []}

    for idx, (category, query) in enumerate(beats):
        if idx > 0 and delay_seconds > 0:
            time.sleep(delay_seconds)
        url = build_google_news_url(query, market="NG", when="2d")
        summary["feeds"] += 1
        try:
            xml_bytes = fetch_fn(url)
        except Exception as exc:  # noqa: BLE001
            log.warning("Google News beat %s failed: %s", category, exc)
            summary["errors"].append({"category": category, "error": f"{type(exc).__name__}: {exc}"[:180]})
            continue

        entries = parse_google_news_rss(xml_bytes)[:MAX_ITEMS_PER_FEED]
        for entry in entries:
            summary["fetched"] += 1
            if _persist_entry(
                session,
                source,
                entry,
                category=category,
                seen_pairs=seen_pairs,
                seen_urls=seen_urls,
            ):
                summary["stored"] += 1

    source.last_fetched_at = utcnow()
    source.last_error = summary["errors"][0]["error"] if summary["errors"] else None
    session.add(source)
    session.commit()
    return summary


def _official_mentioned(entry: dict, official: Official) -> bool:
    haystack = f" {normalize_name(entry['title'] + ' ' + (entry.get('summary') or ''))} "
    target = normalize_name(official.name)
    if target and f" {target} " in haystack:
        return True
    tokens = target.split()
    if len(tokens) >= 3:
        first_last = f"{tokens[0]} {tokens[-1]}"
        if f" {first_last} " in haystack:
            return True
    return False


def ingest_google_news_targeted(
    session: Session,
    *,
    fetcher: Callable[[str], bytes] | None = None,
    limit: int = 10,
    delay_seconds: float = 0.0,
) -> dict:
    """Rotate through tracked ``Official`` rows via targeted Google News RSS queries."""
    source = _get_or_create_source(
        session,
        slug=TARGETED_SOURCE_SLUG,
        name="Google News Targeted Officials",
        url="https://news.google.com/rss",
    )
    if source is None:
        return {"status": "disabled", "checked": 0, "fetched": 0, "stored": 0, "errors": []}

    cursor_row = session.get(SystemSetting, OFFICIAL_CURSOR_KEY)
    cursor = int(cursor_row.value) if cursor_row and (cursor_row.value or "").isdigit() else 0

    batch_size = max(1, limit)
    officials = list(
        session.exec(
            select(Official)
            .where(
                Official.active == True,
                Official.merged_into_id.is_(None),
                Official.publication_status != "rejected",
                Official.id > cursor,
            )
            .order_by(Official.id)
            .limit(batch_size)
        )
    )
    if not officials and cursor > 0:
        # Wrap around from the beginning.
        officials = list(
            session.exec(
                select(Official)
                .where(
                    Official.active == True,
                    Official.merged_into_id.is_(None),
                    Official.publication_status != "rejected",
                )
                .order_by(Official.id)
                .limit(batch_size)
            )
        )

    summary: dict = {"status": "ok", "checked": 0, "fetched": 0, "stored": 0, "errors": []}
    if not officials:
        return summary

    fetch_fn = fetcher or _default_fetch
    seen_pairs, seen_urls = existing_dedup_keys(session)
    last_id = cursor

    for idx, official in enumerate(officials):
        if idx > 0 and delay_seconds > 0:
            time.sleep(delay_seconds)
        query = f'"{official.name}" Nigeria'
        url = build_google_news_url(query, market="NG", when="7d")
        summary["checked"] += 1
        if official.id is not None:
            last_id = official.id
        try:
            xml_bytes = fetch_fn(url)
        except Exception as exc:  # noqa: BLE001
            log.warning("Targeted Google News failed for %s: %s", official.name, exc)
            summary["errors"].append({"official": official.name, "error": f"{type(exc).__name__}: {exc}"[:180]})
            continue

        entries = parse_google_news_rss(xml_bytes)[:MAX_ITEMS_PER_FEED]
        for entry in entries:
            summary["fetched"] += 1
            if not _official_mentioned(entry, official):
                continue
            if _persist_entry(
                session,
                source,
                entry,
                category="targeted_official",
                seen_pairs=seen_pairs,
                seen_urls=seen_urls,
            ):
                summary["stored"] += 1

    if cursor_row is None:
        cursor_row = SystemSetting(key=OFFICIAL_CURSOR_KEY, value=str(last_id))
    else:
        cursor_row.value = str(last_id)
        cursor_row.updated_at = utcnow()
    session.add(cursor_row)
    source.last_fetched_at = utcnow()
    source.last_error = summary["errors"][0]["error"] if summary["errors"] else None
    session.add(source)
    session.commit()
    return summary
