"""Deterministic + fuzzy entity linking and position corroboration from curated news."""
from __future__ import annotations

import json
import re
from datetime import UTC

from rapidfuzz import fuzz
from sqlmodel import Session, select

from app.models import (
    CuratedItem,
    CuratedItemOfficial,
    Institution,
    Official,
    Position,
    PositionEvidence,
    Source,
    SourceType,
    utcnow,
)
from app.people.normalize import fold_ascii, normalize_name
from app.people.temporal import STICKY_BASES, is_knowledge_graph

_NON_ALNUM_RE = re.compile(r"[^\w\s-]+")
_SPACE_RE = re.compile(r"\s+")
_DISQUALIFIER_RE = re.compile(
    r"\b(?:former|ex-|immediate past|outgone|outgoing|late|deceased|retired|sacked|removed|dismissed|resigned|erstwhile|defunct)\b",
    re.IGNORECASE,
)

# Ordered longest-first so compound deputy/vice roles don't collapse into principal keywords.
_CORE_ROLE_KEYWORDS: tuple[str, ...] = (
    "chief justice",
    "attorney general",
    "deputy governor",
    "vice president",
    "senate president",
    "deputy speaker",
    "chief judge",
    "managing director",
    "director general",
    "executive secretary",
    "inspector general",
    "permanent secretary",
    "solicitor general",
    "accountant general",
    "auditor general",
    "special adviser",
    "chief of staff",
    "minister",
    "governor",
    "senator",
    "justice",
    "judge",
    "chairman",
    "chairperson",
    "director",
    "commissioner",
    "president",
    "speaker",
    "secretary",
    "comptroller",
    "ambassador",
    "registrar",
    "chancellor",
    "councillor",
)

# Common single-word Nigerian titles/places that should never match on their own.
_AMBIGUOUS_SINGLE_TOKENS = frozenset(
    {
        "nigeria",
        "lagos",
        "abuja",
        "kano",
        "kaduna",
        "rivers",
        "ogun",
        "oyo",
        "delta",
        "senate",
        "house",
        "court",
        "minister",
        "governor",
        "chairman",
        "president",
        "justice",
        "chief",
        "prince",
        "alhaji",
        "pastor",
        "bishop",
        "general",
    }
)


def _normalize_haystack(text: str) -> str:
    ascii_text = fold_ascii(text or "").lower()
    ascii_text = _NON_ALNUM_RE.sub(" ", ascii_text)
    return _SPACE_RE.sub(" ", ascii_text).strip()


def _parse_aliases(aliases_json: str | None) -> list[str]:
    if not aliases_json:
        return []
    try:
        loaded = json.loads(aliases_json)
    except (ValueError, TypeError):
        return []
    if not isinstance(loaded, list):
        return []
    return [str(a).strip() for a in loaded if isinstance(a, str) and a.strip()]


def _candidate_forms(official: Official) -> list[tuple[str, str]]:
    """Return ``(normalized_phrase, source_kind)`` pairs ordered strongest-first."""
    forms: list[tuple[str, str]] = []
    seen: set[str] = set()

    def add(raw: str, kind: str) -> None:
        norm = normalize_name(raw)
        if not norm or norm in seen:
            return
        tokens = norm.split()
        if len(tokens) == 1:
            if len(tokens[0]) < 6 or tokens[0] in _AMBIGUOUS_SINGLE_TOKENS:
                return
        elif len(norm) < 5:
            return
        seen.add(norm)
        forms.append((norm, kind))

    add(official.name, "exact")
    for alias in _parse_aliases(official.aliases_json):
        add(alias, "alias")

    # Also allow "First Last" when official has 3+ name tokens (e.g. Bola Ahmed Tinubu -> Bola Tinubu).
    primary_tokens = normalize_name(official.name).split()
    if len(primary_tokens) >= 3:
        add(f"{primary_tokens[0]} {primary_tokens[-1]}", "first_last")

    return forms


def _fuzzy_match_score(candidate: str, haystack_tokens: list[str]) -> float | None:
    """Sliding n-gram RapidFuzz ratio check for multi-token candidate names."""
    cand_tokens = candidate.split()
    if len(cand_tokens) < 2 or len(candidate) < 8 or len(haystack_tokens) < len(cand_tokens):
        return None
    width = len(cand_tokens)
    best = 0.0
    for window_size in {width, max(2, width - 1), min(len(haystack_tokens), width + 1)}:
        if window_size > len(haystack_tokens):
            continue
        for idx in range(len(haystack_tokens) - window_size + 1):
            phrase = " ".join(haystack_tokens[idx : idx + window_size])
            score = fuzz.ratio(candidate, phrase)
            best = max(best, score)
    return best if best >= 90.0 else None


def _match_official_in_text(official: Official, padded_haystack: str, haystack_tokens: list[str]) -> tuple[str, float] | None:
    forms = _candidate_forms(official)
    for phrase, kind in forms:
        if f" {phrase} " in padded_haystack:
            if kind == "exact":
                return "exact", 1.0
            if kind == "alias":
                return "alias", 0.95
            return "first_last", 0.90

    for phrase, _kind in forms:
        score = _fuzzy_match_score(phrase, haystack_tokens)
        if score is not None:
            return "fuzzy", round(score / 100.0, 3)
    return None


def _institution_variants(inst_name: str) -> list[str]:
    norm = _normalize_haystack(inst_name)
    if not norm:
        return []
    variants = [norm]
    for suffix in (" of nigeria", " nigeria", " state"):
        if norm.endswith(suffix) and len(norm) - len(suffix) >= 8:
            variants.append(norm[: -len(suffix)].strip())
    for prefix in ("federal ministry of ", "ministry of "):
        if norm.startswith(prefix) and len(norm) - len(prefix) >= 6:
            variants.append(norm[len(prefix) :].strip())
    return [v for v in dict.fromkeys(variants) if len(v) >= 6 and (len(v.split()) >= 2 or len(v) >= 8)]


def _has_role_evidence(pos_title: str, padded_haystack: str) -> bool:
    """Require normalized role title or a core role keyword from ``pos_title`` in the item text."""
    norm_title = _normalize_haystack(pos_title)
    if not norm_title:
        return False
    if len(norm_title) >= 4 and f" {norm_title} " in padded_haystack:
        return True

    padded_title = f" {norm_title} "
    blocked: set[str] = set()
    if " deputy governor " in padded_title:
        blocked.add("governor")
    if " vice president " in padded_title or " senate president " in padded_title:
        blocked.add("president")
    if " deputy speaker " in padded_title:
        blocked.add("speaker")

    for kw in _CORE_ROLE_KEYWORDS:
        if kw in blocked:
            continue
        if f" {kw} " in padded_title and f" {kw} " in padded_haystack:
            return True
    return False


def corroborate_positions_from_item(
    session: Session,
    item: CuratedItem,
    official_ids: list[int],
) -> int:
    """Confirm open positions when a non-KG news item explicitly evidences current office tenure."""
    if not official_ids:
        return 0
    source = session.get(Source, item.source_id) if item.source_id else None
    if source is not None and (
        source.source_type == SourceType.WIKIDATA.value or is_knowledge_graph(source.name)
    ):
        return 0

    raw_text = f"{item.title} {item.summary or ''}"
    if _DISQUALIFIER_RE.search(raw_text):
        return 0

    haystack = _normalize_haystack(raw_text)
    if not haystack:
        return 0
    padded = f" {haystack} "

    positions = list(
        session.exec(
            select(Position).where(
                Position.official_id.in_(official_ids),
                Position.ended_on.is_(None),
            )
        )
    )
    if not positions:
        return 0

    officials = {
        off.id: off
        for off in session.exec(select(Official).where(Official.id.in_(official_ids)))
        if off.id is not None
    }
    inst_ids = list({p.institution_id for p in positions})
    institutions = {
        inst.id: inst
        for inst in session.exec(select(Institution).where(Institution.id.in_(inst_ids)))
        if inst.id is not None
    }
    pos_ids = [p.id for p in positions if p.id is not None]
    existing_evidence_pos_ids = {
        ev.position_id
        for ev in session.exec(
            select(PositionEvidence).where(
                PositionEvidence.position_id.in_(pos_ids),
                PositionEvidence.source_url == item.url,
            )
        )
    } if pos_ids else set()

    ev_source_name = (
        (source.name if source and source.name else None)
        or item.publisher_domain
        or "curated-news"
    )
    now = utcnow()
    updated = 0
    for pos in positions:
        if pos.id is None:
            continue
        if pos.temporal_status in ("historical", "former") or pos.temporal_basis == "deceased":
            continue
        official = officials.get(pos.official_id)
        if official is not None and official.death_year is not None:
            continue
        inst = institutions.get(pos.institution_id)
        if not inst:
            continue
        variants = _institution_variants(inst.name)
        if not any(f" {variant} " in padded for variant in variants):
            continue
        if not _has_role_evidence(pos.title, padded):
            continue

        changed = False
        if pos.id not in existing_evidence_pos_ids:
            session.add(
                PositionEvidence(
                    position_id=pos.id,
                    source_name=ev_source_name,
                    source_url=item.url,
                    excerpt=(item.title or "")[:300],
                    stance="corroborates_current",
                    published_at=item.published_at,
                )
            )
            existing_evidence_pos_ids.add(pos.id)
            changed = True

        last_conf = pos.last_confirmed_at
        if last_conf is not None and last_conf.tzinfo is None:
            last_conf = last_conf.replace(tzinfo=UTC)
        if last_conf is None or last_conf < now:
            pos.last_confirmed_at = now
            changed = True
        if pos.temporal_basis not in STICKY_BASES and (
            pos.temporal_status != "current" or pos.temporal_basis != "corroborated"
        ):
            pos.temporal_status = "current"
            pos.temporal_basis = "corroborated"
            changed = True
        if changed:
            session.add(pos)
            updated += 1

    if updated:
        session.flush()
    return updated


def link_item_to_officials(session: Session, item: CuratedItem) -> list[CuratedItemOfficial]:
    """Match ``item`` against active officials and persist ``CuratedItemOfficial`` links idempotently."""
    if item.id is None:
        session.flush()
    if item.id is None:
        return []

    haystack = _normalize_haystack(f"{item.title} {item.summary or ''}")
    if not haystack:
        return []
    padded = f" {haystack} "
    haystack_tokens = haystack.split()

    officials = list(
        session.exec(
            select(Official).where(
                Official.active == True,
                Official.merged_into_id.is_(None),
                Official.publication_status != "rejected",
            )
        )
    )
    if not officials:
        return []

    existing = {
        row.official_id: row
        for row in session.exec(select(CuratedItemOfficial).where(CuratedItemOfficial.item_id == item.id))
    }

    linked: list[CuratedItemOfficial] = []
    matched_ids: list[int] = []
    for official in officials:
        if official.id is None:
            continue
        match = _match_official_in_text(official, padded, haystack_tokens)
        if match is None:
            continue
        method, confidence = match
        matched_ids.append(official.id)
        if official.id in existing:
            linked.append(existing[official.id])
            continue
        row = CuratedItemOfficial(
            item_id=item.id,
            official_id=official.id,
            match_method=method,
            confidence=confidence,
        )
        session.add(row)
        existing[official.id] = row
        linked.append(row)

    session.flush()
    if matched_ids:
        corroborate_positions_from_item(session, item, matched_ids)
    return linked
