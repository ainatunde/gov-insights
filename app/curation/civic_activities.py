"""Deterministic civic activity ingestion from linked CuratedItem records."""
from __future__ import annotations

import logging
import re
from typing import Any

from sqlmodel import Session, select

from app.models import (
    ACTIVITY_KINDS,
    ACTIVITY_STATUSES,
    ActivityEvent,
    CuratedItem,
    CuratedItemOfficial,
    Official,
    Position,
    Source,
)
from app.people.normalize import fold_ascii, strip_honorifics

log = logging.getLogger("curation.civic_activities")

_SPACE_RE = re.compile(r"\s+")

# Ordered from most specific civic context to broader patterns.
_KIND_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "tribunal",
        re.compile(
            r"\b(?:election\s+petition(?:\s+tribunal)?|election\s+tribunal|petition\s+court|tribunal)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "probe",
        re.compile(
            r"\b(?:efcc|icpc|code\s+of\s+conduct\s+bureau|probes?|probing|probed|"
            r"investigation|investigating|investigated|arraigns?|arraigned|"
            r"alleged(?:ly)?|allegations?|accused|indict(?:ed|ment)?|summoned\s+by)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "hearing",
        re.compile(
            r"\b(?:public\s+hearing|committee\s+hearing|screening|budget\s+defen[cs]e|committee\s+sitting)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "bill",
        re.compile(
            r"\b(?:bill\s+pass(?:es|ed)?|pass(?:es|ed)?\s+(?:the\s+|a\s+)?bill|second\s+reading|"
            r"third\s+reading|first\s+reading|sponsored\s+(?:a\s+|the\s+)?bill|appropriation\s+bill|"
            r"amendment\s+bill|executive\s+bill|private\s+member\s+bill|finance\s+bill|"
            r"electoral\s+bill|tax\s+reform\s+bill|bill\s+for\s+an\s+act|bill\s+seeking\s+to|"
            r"signed\s+(?:the\s+[\w\s-]{0,40}\s+)?bill\s+into\s+law|"
            r"assented\s+to\s+(?:the\s+[\w\s-]{0,40}\s+)?bill)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "ruling",
        re.compile(
            r"\b(?:supreme\s+court\s+ruled|supreme\s+court|court\s+of\s+appeal|"
            r"federal\s+high\s+court|high\s+court|industrial\s+court|delivered\s+judgm?ent|"
            r"ruling|ruled|struck\s+out|upheld\s+(?:the\s+)?election|verdict|"
            r"dismissed\s+(?:the\s+)?(?:suit|appeal|petition|case))\b",
            re.IGNORECASE,
        ),
    ),
    (
        "hearing",
        re.compile(
            r"\b(?:senate\s+committee|house\s+committee)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "declaration",
        re.compile(
            r"\b(?:executive\s+order|policy\s+directive|directive|declared|declares|"
            r"proclaimed|proclaims|proclamation)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "statement",
        re.compile(
            r"\b(?:press\s+statement|official\s+statement|issued\s+a\s+statement|"
            r"joint\s+statement|communiqu[eé])\b",
            re.IGNORECASE,
        ),
    ),
)

_PROBE_NOT_CONVICTED_RE = re.compile(
    r"\b(?:not\s+(?:yet\s+)?convicted|never\s+convicted|yet\s+to\s+be\s+convicted)\b",
    re.IGNORECASE,
)
_PROBE_CONVICTED_RE = re.compile(r"\b(?:convicted|sentenced)\b", re.IGNORECASE)
_PROBE_ACQUITTED_RE = re.compile(r"\b(?:acquitted|discharged)\b", re.IGNORECASE)
_PROBE_CHARGED_RE = re.compile(r"\b(?:arraigned|arraigns|charged|remanded|docked)\b", re.IGNORECASE)

_RULING_ONGOING_RE = re.compile(
    r"\b(?:adjourned|adjourns|hearing\s+continues|reserves?\s+judgm?ent|ongoing)\b",
    re.IGNORECASE,
)
_RULING_CONCLUDED_RE = re.compile(
    r"\b(?:upheld|dismissed|delivered\s+judgm?ent|verdict|struck\s+out|ruled|affirmed|nullified|set\s+aside)\b",
    re.IGNORECASE,
)

_BILL_ONGOING_RE = re.compile(
    r"\b(?:second\s+reading|committee\s+stage|referred\s+to\s+(?:the\s+)?committee|ongoing)\b",
    re.IGNORECASE,
)
_BILL_PASSED_RE = re.compile(
    r"\b(?:bill\s+pass(?:es|ed)|pass(?:es|ed)\s+(?:the\s+|a\s+)?bill|third\s+reading|"
    r"assented|signed\s+(?:the\s+[\w\s-]{0,40}\s+)?into\s+law|passed\s+by\s+(?:the\s+)?(?:senate|house|assembly))\b",
    re.IGNORECASE,
)
_BILL_INTRODUCED_RE = re.compile(
    r"\b(?:introduced|introduces|sponsored|sponsors|first\s+reading)\b",
    re.IGNORECASE,
)

_HEARING_ONGOING_RE = re.compile(
    r"\b(?:adjourned|adjourns|ongoing|continues|commences|begins|holds)\b",
    re.IGNORECASE,
)
_HEARING_CONCLUDED_RE = re.compile(
    r"\b(?:concluded|concludes|ended|wrapped\s+up|cleared|confirmed)\b",
    re.IGNORECASE,
)

_JUDICIAL_MARKER_RE = re.compile(
    r"\b(?:justice|judge|chief\s+judge|cjn|kadi|magistrate|jca|jsc|president\s+of\s+the\s+court\s+of\s+appeal)\b",
    re.IGNORECASE,
)
_CHAIR_POS_RE = re.compile(
    r"\b(?:chairman|chairperson|chair\b.*\bcommittee|committee\b.*\bchair|senate\s+president|speaker)\b",
    re.IGNORECASE,
)
_CHAIR_TEXT_RE = re.compile(
    r"\b(?:committee\s+chair(?:man|person)?|panel\s+chair(?:man|person)?|chaired\s+by)\b",
    re.IGNORECASE,
)
_INVESTIGATOR_POS_RE = re.compile(
    r"\b(?:efcc|icpc|attorney\s+general|prosecutor|inspector\s+general|igp|code\s+of\s+conduct)\b",
    re.IGNORECASE,
)
_LAWMAKER_MARKER_RE = re.compile(
    r"\b(?:senator|sen\.|hon\.|honourable|rep\.|representative|lawmaker|member\s+of\s+(?:the\s+)?(?:house|assembly))\b",
    re.IGNORECASE,
)
_BILL_SPONSOR_PHRASE_RE = re.compile(
    r"\b(?:sponsored\s+(?:a\s+|the\s+)?bill|sponsored\s+bill|co-?sponsored)\b",
    re.IGNORECASE,
)
_BILL_ASSENT_RE = re.compile(r"\b(?:assented|signed\s+.*?into\s+law)\b", re.IGNORECASE)


def _normalize_text(text: str) -> str:
    return _SPACE_RE.sub(" ", fold_ascii(text or "").lower()).strip()


def classify_activity_kind(title: str, summary: str | None = None) -> str:
    """Deterministically classify a news item into a valid ACTIVITY_KINDS value."""
    text = _normalize_text(f"{title or ''} {summary or ''}")
    if not text:
        return "other"
    for kind, pattern in _KIND_PATTERNS:
        if pattern.search(text):
            return kind if kind in ACTIVITY_KINDS else "other"
    return "other"


def classify_activity_status(kind: str, title: str, summary: str | None = None) -> str:
    """Determine a valid ACTIVITY_STATUSES value with safeguards against premature conviction/conclusion."""
    text = _normalize_text(f"{title or ''} {summary or ''}")
    status = "reported"

    if kind == "probe":
        if _PROBE_CONVICTED_RE.search(text) and not _PROBE_NOT_CONVICTED_RE.search(text):
            status = "convicted"
        elif _PROBE_ACQUITTED_RE.search(text):
            status = "acquitted"
        elif _PROBE_CHARGED_RE.search(text):
            status = "charged"
        else:
            # Probes and allegations must never be marked "concluded" or "convicted".
            status = "allegation"
    elif kind in ("ruling", "tribunal"):
        if _RULING_ONGOING_RE.search(text):
            status = "ongoing"
        elif _RULING_CONCLUDED_RE.search(text):
            status = "concluded"
    elif kind == "bill":
        if _BILL_ONGOING_RE.search(text):
            status = "ongoing"
        elif _BILL_PASSED_RE.search(text):
            status = "passed"
        elif _BILL_INTRODUCED_RE.search(text):
            status = "introduced"
    elif kind == "hearing":
        if _HEARING_CONCLUDED_RE.search(text):
            status = "concluded"
        elif _HEARING_ONGOING_RE.search(text):
            status = "ongoing"

    return status if status in ACTIVITY_STATUSES else "reported"


def _name_tokens(official: Official) -> list[str]:
    stripped, _ = strip_honorifics(official.name or "")
    tokens = [tok for tok in _normalize_text(stripped).split() if len(tok) >= 3]
    if not tokens:
        tokens = [tok for tok in _normalize_text(official.name or "").split() if len(tok) >= 3]
    return tokens


def identify_participant_role(
    official: Official,
    current_position: Position | None,
    kind: str,
    title: str,
    summary: str | None = None,
) -> str:
    """Deterministically identify an official's participant role in a civic activity."""
    text = _normalize_text(f"{title or ''} {summary or ''}")
    identity_text = _normalize_text(
        " ".join(
            part
            for part in (
                official.honorifics or "",
                official.name or "",
                current_position.title if current_position else "",
            )
            if part
        )
    )
    pos_title = _normalize_text(current_position.title if current_position else "")
    tokens = _name_tokens(official)
    surname = tokens[-1] if tokens else ""

    if kind in ("ruling", "tribunal") and (
        _JUDICIAL_MARKER_RE.search(identity_text)
        or (
            surname
            and re.search(
                rf"\b(?:justice|judge)\s+(?:[a-z]+\s+){{0,3}}{re.escape(surname)}\b",
                text,
            )
        )
    ):
        return "presiding_judge"

    if kind in ("hearing", "probe", "bill") and (
        _CHAIR_POS_RE.search(pos_title)
        or (
            _CHAIR_TEXT_RE.search(text)
            and (
                not surname
                or re.search(
                    rf"(?:chair(?:man|person)?(?:\s+of)?\s+(?:[a-z]+\s+){{0,4}}{re.escape(surname)}|"
                    rf"{re.escape(surname)}\s+(?:[a-z]+\s+){{0,3}}chair)",
                    text,
                )
            )
        )
    ):
        return "chair"

    if kind == "bill":
        explicit_sponsor_match = bool(
            surname
            and re.search(
                rf"(?:sponsored\s+by\s+(?:[a-z.]+\s+){{0,4}}{re.escape(surname)}|"
                rf"{re.escape(surname)}\s+(?:sponsors?|sponsored|introduces?|introduced))",
                text,
            )
        )
        if explicit_sponsor_match:
            return "sponsor"
        if _BILL_SPONSOR_PHRASE_RE.search(text) and (
            _LAWMAKER_MARKER_RE.search(identity_text) or not _BILL_ASSENT_RE.search(text)
        ):
            return "sponsor"

    if kind == "probe":
        if _INVESTIGATOR_POS_RE.search(pos_title) or (
            surname
            and re.search(
                rf"\b(?:efcc|icpc)\s+(?:chairman|boss|spokesperson)\s+(?:[a-z]+\s+){{0,3}}{re.escape(surname)}\b",
                text,
            )
        ):
            return "commentator"
        return "subject"

    if kind == "tribunal":
        return "subject"

    return "commentator"


def extract_civic_activities_from_items(session: Session, *, limit: int = 100) -> dict[str, Any]:
    """Scan recent verified official links in CuratedItem and ingest structured ActivityEvent rows."""
    stmt = (
        select(CuratedItem, Official, Source)
        .join(CuratedItemOfficial, CuratedItemOfficial.item_id == CuratedItem.id)
        .join(Official, CuratedItemOfficial.official_id == Official.id)
        .join(Source, CuratedItem.source_id == Source.id)
        .where(
            Official.active == True,  # noqa: E712
            Official.publication_status == "verified",
        )
        .order_by(CuratedItem.fetched_at.desc(), CuratedItem.id.desc())
        .limit(limit)
    )
    rows = list(session.exec(stmt))

    scanned = 0
    created = 0
    skipped_duplicate = 0
    by_kind: dict[str, int] = {}
    by_role: dict[str, int] = {}

    if not rows:
        return {
            "scanned": scanned,
            "created": created,
            "skipped_duplicate": skipped_duplicate,
            "by_kind": by_kind,
            "by_role": by_role,
        }

    official_ids = {official.id for _, official, _ in rows if official.id is not None}

    current_positions: dict[int, Position] = {}
    if official_ids:
        pos_rows = list(
            session.exec(
                select(Position)
                .where(
                    Position.official_id.in_(official_ids),
                    Position.ended_on.is_(None),
                    Position.temporal_status == "current",
                )
                .order_by(Position.is_acting.asc(), Position.last_confirmed_at.desc(), Position.id.desc())
            )
        )
        for pos in pos_rows:
            current_positions.setdefault(pos.official_id, pos)

    existing_url_keys: set[tuple[int, str, str]] = set()
    existing_title_keys: set[tuple[int, str, str]] = set()
    if official_ids:
        existing_events = list(
            session.exec(select(ActivityEvent).where(ActivityEvent.official_id.in_(official_ids)))
        )
        for ev in existing_events:
            if ev.source_url is not None:
                existing_url_keys.add((ev.official_id, ev.kind, ev.source_url))
            else:
                existing_title_keys.add((ev.official_id, ev.kind, ev.title))

    for item, official, source in rows:
        scanned += 1
        if official.id is None:
            continue

        kind = classify_activity_kind(item.title, item.summary)
        if kind == "other":
            continue

        title = (item.title or "").strip()[:300]
        source_url = (item.url or "").strip() or None

        if source_url is not None:
            url_key = (official.id, kind, source_url)
            if url_key in existing_url_keys:
                skipped_duplicate += 1
                continue
            existing_url_keys.add(url_key)
        else:
            title_key = (official.id, kind, title)
            if title_key in existing_title_keys:
                skipped_duplicate += 1
                continue
            existing_title_keys.add(title_key)

        current_pos = current_positions.get(official.id)
        status = classify_activity_status(kind, item.title, item.summary)
        role = identify_participant_role(official, current_pos, kind, item.title, item.summary)

        summary_text = (item.summary or "").strip() or title
        formatted_summary = f"[Role: {role}] {summary_text}" if summary_text else f"[Role: {role}]"

        event_dt = item.published_at or item.fetched_at
        event_date = event_dt.date() if event_dt is not None else None

        session.add(
            ActivityEvent(
                official_id=official.id,
                institution_id=current_pos.institution_id if current_pos is not None else None,
                kind=kind,
                status=status,
                title=title,
                summary=formatted_summary,
                event_date=event_date,
                source_name=source.name,
                source_url=source_url,
            )
        )
        created += 1
        by_kind[kind] = by_kind.get(kind, 0) + 1
        by_role[role] = by_role.get(role, 0) + 1

    session.commit()
    return {
        "scanned": scanned,
        "created": created,
        "skipped_duplicate": skipped_duplicate,
        "by_kind": by_kind,
        "by_role": by_role,
    }
