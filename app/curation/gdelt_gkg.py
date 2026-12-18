"""GDELT Global Knowledge Graph (GKG) collector for Nigerian governance intelligence."""
from __future__ import annotations

import html
import io
import json
import logging
import re
import tempfile
import zipfile
from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlparse

import httpx
from sqlmodel import Session, select

from app.models import GkgArticle, GkgArticleOfficial, Institution, Official, SystemSetting, utcnow
from app.people.normalize import normalize_name

log = logging.getLogger("curation.gdelt_gkg")

HOST = "data.gdeltproject.org"
BASE = f"https://{HOST}/gdeltv2/"
LAST_UPDATE = BASE + "lastupdate.txt"
CURSOR_KEY = "gdelt_gkg_cursor"

STEP = timedelta(minutes=15)
MAX_BACKLOG = timedelta(hours=24)
MAX_ZIP_BYTES = 40 * 1024 * 1024
MAX_TEXT_BYTES = 300 * 1024 * 1024
MAX_LINE_CHARS = 65536
BATCH_SIZE = 250
MAX_AGE = timedelta(days=3)

NIGERIA_FIPS = "NI"
NIGERIA_MENTIONS = 3
NIGERIA_SHARE = 0.4

_STAMP_RE = re.compile(r"(\d{14})\.gkg\.csv\.zip")
_TITLE_RE = re.compile(r"<PAGE_TITLE>(.*?)</PAGE_TITLE>", re.DOTALL)
_PUBLISHED_RE = re.compile(r"<PAGE_PRECISEPUBTIMESTAMP>(\d{14})</PAGE_PRECISEPUBTIMESTAMP>")

# GKG 2.1 tab-separated column indices.
COL_ID = 0
COL_DATE = 1
COL_DOMAIN = 3
COL_URL = 4
COL_THEMES = 8
COL_LOCATIONS = 10
COL_PERSONS = 12
COL_ORGANIZATIONS = 14
COL_TONE = 15
COL_EXTRAS = 26

FetchFn = Callable[[str, int], bytes | None]


def _moment(stamp: str) -> datetime | None:
    try:
        return datetime.strptime(stamp, "%Y%m%d%H%M%S").replace(tzinfo=UTC)
    except ValueError:
        return None


def _counted(field: str) -> Counter[str]:
    counts: Counter[str] = Counter()
    for part in (field or "").split(";"):
        name = part.rsplit(",", 1)[0].strip()
        if name:
            counts[name] += 1
    return counts


def _parse_locations(field: str) -> tuple[list[dict[str, Any]], int, int]:
    """Parse GKG locations into ``(top_places, nigeria_mentions, total_mentions)``."""
    places: Counter[tuple[str, str]] = Counter()
    nigeria = 0
    total = 0
    for part in (field or "").split(";"):
        bits = part.split("#")
        if len(bits) < 3 or not bits[1]:
            continue
        places[(bits[1], bits[2])] += 1
        total += 1
        if bits[2] == NIGERIA_FIPS:
            nigeria += 1
    top_places = [{"name": name, "country": country, "mentions": count} for (name, country), count in places.most_common(8)]
    return top_places, nigeria, total


def _parse_tone(field: str) -> float:
    try:
        first = (field or "").split(",", 1)[0].strip()
        return round(float(first), 4) if first else 0.0
    except ValueError:
        return 0.0


def is_nigeria_relevant(
    domain: str,
    locations_str: str,
    persons: list[str],
    orgs: list[str],
    tracked_names: set[str],
) -> bool:
    """Return True if article is ``.ng``, heavily mentions Nigeria, or names a tracked official/institution."""
    if (domain or "").strip().lower().endswith(".ng"):
        return True

    _, nigeria, total = _parse_locations(locations_str)
    if nigeria >= NIGERIA_MENTIONS and nigeria >= NIGERIA_SHARE * max(total, 1):
        return True

    if tracked_names:
        norm_tracked = {normalize_name(name) for name in tracked_names if name}
        norm_tracked.discard("")
        for candidate in (*persons, *orgs):
            if normalize_name(candidate) in norm_tracked:
                return True
    return False


def parse_gkg_line(
    line: str,
    tracked_names: set[str],
    *,
    now: datetime | None = None,
) -> dict[str, Any] | None:
    """Parse one GKG 2.1 TSV line into a metadata dict, or ``None`` if malformed, stale, or irrelevant."""
    if not line or not line.strip() or len(line) > MAX_LINE_CHARS:
        return None
    cells = line.rstrip("\r\n").split("\t")
    if len(cells) <= COL_TONE or not cells[COL_ID] or not cells[COL_URL].startswith(("http://", "https://")):
        return None

    seen = _moment(cells[COL_DATE][:14])
    if seen is None:
        return None

    extras = cells[COL_EXTRAS] if len(cells) > COL_EXTRAS else ""
    published = seen
    precise = _PUBLISHED_RE.search(extras)
    if precise:
        exact_dt = _moment(precise.group(1))
        if exact_dt is not None:
            published = min(exact_dt, seen)

    ref_now = now or utcnow()
    if ref_now.tzinfo is None:
        ref_now = ref_now.replace(tzinfo=UTC)
    else:
        ref_now = ref_now.astimezone(UTC)
    if ref_now - published > MAX_AGE:
        return None

    domain = (cells[COL_DOMAIN] or urlparse(cells[COL_URL]).hostname or "")[:200].lower()
    persons = [n for n, _ in _counted(cells[COL_PERSONS]).most_common(12)]
    orgs = [n for n, _ in _counted(cells[COL_ORGANIZATIONS]).most_common(12)]
    locations_raw = cells[COL_LOCATIONS]

    if not is_nigeria_relevant(domain, locations_raw, persons, orgs, tracked_names):
        return None

    places, nigeria_mentions, _ = _parse_locations(locations_raw)
    title_match = _TITLE_RE.search(extras)
    title = " ".join(html.unescape(title_match.group(1)).split())[:300] if title_match else ""

    return {
        "gkg_record_id": cells[COL_ID][:64],
        "published_at": published,
        "domain": domain,
        "url": cells[COL_URL][:1000],
        "title": title,
        "themes": [t for t, _ in _counted(cells[COL_THEMES]).most_common(15)],
        "locations": places,
        "persons": persons,
        "organizations": orgs,
        "tone": _parse_tone(cells[COL_TONE]),
        "nigeria_mentions": nigeria_mentions,
    }


def load_tracked_names(session: Session) -> set[str]:
    """Collect normalized names of active officials and institutions for GKG entity matching."""
    names: set[str] = set()
    for off_name in session.exec(select(Official.name).where(Official.active == True)):
        norm = normalize_name(off_name)
        if " " in norm and len(norm) >= 7:
            names.add(norm)
    for inst_name in session.exec(select(Institution.name).where(Institution.active == True)):
        norm = normalize_name(inst_name)
        if len(norm) >= 6:
            names.add(norm)
    return names


class BoundedByteCountingReader(io.RawIOBase):
    """Wrap a raw binary stream and abort if decompressed data exceeds ``max_bytes``."""

    def __init__(self, raw_stream: Any, max_bytes: int = MAX_TEXT_BYTES) -> None:
        self.raw = raw_stream
        self.max_bytes = max_bytes
        self.bytes_read = 0

    def readinto(self, b: bytearray | memoryview) -> int:
        n = self.raw.readinto(b)
        if n:
            self.bytes_read += n
            if self.bytes_read > self.max_bytes:
                raise ValueError(f"Decompressed GKG stream exceeded {self.max_bytes} bytes")
        return n or 0

    def readable(self) -> bool:
        return True


def _default_fetch(url: str, max_bytes: int = MAX_ZIP_BYTES) -> bytes | None:
    parsed = urlparse(url)
    if parsed.scheme != "https" or parsed.hostname != HOST or parsed.port not in (None, 443):
        raise ValueError("GKG downloads are restricted to data.gdeltproject.org over HTTPS")
    with httpx.Client(
        timeout=90.0,
        headers={"User-Agent": "gov-insights/0.1 (+gkg)"},
        follow_redirects=False,
    ) as client, client.stream("GET", url) as response:
        if response.status_code == 404:
            return None
        response.raise_for_status()
        buf = bytearray()
        for chunk in response.iter_bytes():
            buf.extend(chunk)
            if len(buf) > max_bytes:
                raise ValueError("GKG download exceeded maximum allowed size")
        return bytes(buf)


def _store_batch(session: Session, batch: list[dict[str, Any]]) -> list[GkgArticle]:
    if not batch:
        return []
    ids = [row["gkg_record_id"] for row in batch]
    existing = set(session.exec(select(GkgArticle.gkg_record_id).where(GkgArticle.gkg_record_id.in_(ids))))
    created: list[GkgArticle] = []
    for row in batch:
        rid = row["gkg_record_id"]
        if rid in existing:
            continue
        existing.add(rid)
        article = GkgArticle(
            gkg_record_id=rid,
            published_at=row["published_at"],
            domain=row["domain"],
            url=row["url"],
            title=row["title"],
            themes_json=json.dumps(row["themes"]),
            locations_json=json.dumps(row["locations"]),
            persons_json=json.dumps(row["persons"]),
            organizations_json=json.dumps(row["organizations"]),
            tone=row["tone"],
            nigeria_mentions=row["nigeria_mentions"],
        )
        session.add(article)
        created.append(article)
    if created:
        session.flush()
    return created


def _name_variants(raw_name: str) -> set[str]:
    norm = normalize_name(raw_name)
    if not norm:
        return set()
    variants = {norm}
    if "-" in norm:
        variants.add(" ".join(norm.replace("-", " ").split()))
    return variants


def link_gkg_article_to_officials(session: Session, article: GkgArticle) -> int:
    """Match ``article.persons_json`` against verified ``Official`` names/aliases idempotently."""
    if article.id is None:
        session.flush()
    if article.id is None:
        return 0

    try:
        persons_raw = json.loads(article.persons_json or "[]")
    except (ValueError, TypeError):
        return 0
    if not isinstance(persons_raw, list) or not persons_raw:
        return 0

    person_keys: set[str] = set()
    for p in persons_raw:
        if isinstance(p, str) and p.strip():
            person_keys.update(_name_variants(p))
    if not person_keys:
        return 0

    officials = session.exec(
        select(Official.id, Official.name, Official.normalized_name, Official.aliases_json).where(
            Official.active == True,  # noqa: E712
            Official.merged_into_id.is_(None),
            Official.publication_status == "verified",
        )
    ).all()
    if not officials:
        return 0

    existing_ids = set(
        session.exec(
            select(GkgArticleOfficial.official_id).where(GkgArticleOfficial.article_id == article.id)
        )
    )

    added = 0
    for oid, off_name, off_norm, aliases_json in officials:
        if oid is None or oid in existing_ids:
            continue
        keys: set[str] = set()
        if off_norm:
            keys.add(off_norm)
            if "-" in off_norm:
                keys.add(" ".join(off_norm.replace("-", " ").split()))
        if off_name:
            keys.update(_name_variants(off_name))
        if aliases_json:
            try:
                aliases = json.loads(aliases_json)
            except (ValueError, TypeError):
                aliases = []
            if isinstance(aliases, list):
                for alias in aliases:
                    if isinstance(alias, str) and alias.strip():
                        keys.update(_name_variants(alias))

        if keys & person_keys:
            session.add(GkgArticleOfficial(article_id=article.id, official_id=oid))
            existing_ids.add(oid)
            added += 1

    if added:
        session.flush()
    return added


def ingest_gdelt_latest(
    session: Session,
    *,
    fetcher: FetchFn | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Fetch and store the latest GDELT GKG 15-minute archive idempotently by ``gkg_record_id``."""
    fetch_fn = fetcher or _default_fetch
    ref_now = now or utcnow()
    summary: dict[str, Any] = {"status": "ok", "stamp": None, "rows": 0, "kept": 0, "stored": 0, "linked": 0, "error": None}

    try:
        listing = fetch_fn(LAST_UPDATE, 1_000_000)
        match = _STAMP_RE.search((listing or b"").decode("utf-8", errors="replace"))
        if not match:
            summary["status"] = "error"
            summary["error"] = "GDELT lastupdate.txt did not contain a GKG zip reference"
            return summary

        stamp = match.group(1)
        summary["stamp"] = stamp
        cursor_row = session.get(SystemSetting, CURSOR_KEY)
        if cursor_row and cursor_row.value == stamp:
            summary["status"] = "already_processed"
            return summary

        zip_blob = fetch_fn(f"{BASE}{stamp}.gkg.csv.zip", MAX_ZIP_BYTES)
        if zip_blob is None:
            summary["status"] = "missing_archive"
            return summary

        tracked = load_tracked_names(session)
        with tempfile.SpooledTemporaryFile(max_size=5 * 1024 * 1024) as tmp:
            tmp.write(zip_blob)
            tmp.seek(0)
            with zipfile.ZipFile(tmp) as archive:
                members = [m for m in archive.infolist() if m.filename.endswith(".csv")]
                if len(members) != 1 or members[0].file_size > MAX_TEXT_BYTES:
                    raise ValueError("Unexpected GKG zip archive layout")

                with archive.open(members[0], "r") as raw_csv:
                    bounded = BoundedByteCountingReader(raw_csv, max_bytes=MAX_TEXT_BYTES)
                    with io.TextIOWrapper(bounded, encoding="utf-8", errors="replace") as text_stream:
                        batch: list[dict[str, Any]] = []
                        for line in text_stream:
                            if not line.strip():
                                continue
                            summary["rows"] += 1
                            parsed = parse_gkg_line(line, tracked, now=ref_now)
                            if parsed is None:
                                continue
                            summary["kept"] += 1
                            batch.append(parsed)
                            if len(batch) >= BATCH_SIZE:
                                created = _store_batch(session, batch)
                                summary["stored"] += len(created)
                                for art in created:
                                    summary["linked"] += link_gkg_article_to_officials(session, art)
                                session.commit()
                                batch.clear()
                        if batch:
                            created = _store_batch(session, batch)
                            summary["stored"] += len(created)
                            for art in created:
                                summary["linked"] += link_gkg_article_to_officials(session, art)
                            session.commit()
                            batch.clear()

        if cursor_row is None:
            cursor_row = SystemSetting(key=CURSOR_KEY, value=stamp)
        else:
            cursor_row.value = stamp
            cursor_row.updated_at = utcnow()
        session.add(cursor_row)
        session.commit()
    except Exception as exc:  # noqa: BLE001
        session.rollback()
        summary["status"] = "error"
        summary["error"] = f"{type(exc).__name__}: {exc}"[:200]
        log.warning("GDELT GKG ingest failed: %s", summary["error"])

    return summary
