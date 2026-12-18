"""Deterministic-first career move extraction for Nigerian executive, judicial, and LGA news."""
from __future__ import annotations

import json
import logging
import re
from typing import Any

from sqlmodel import Session, select

from app.config import get_settings
from app.models import (
    BRANCHES,
    INSTITUTION_KINDS,
    MOVE_KINDS,
    CuratedItem,
    Institution,
    OfficeMove,
    Official,
    Position,
)
from app.people.moves import MoveError, MoveInput, submit_move
from app.people.normalize import fold_ascii, normalize_name, official_slug, slugify, strip_honorifics

log = logging.getLogger("curation.career_news")

_SPACE_RE = re.compile(r"\s+")
_NON_ALNUM_RE = re.compile(r"[^\w\s-]+")
_TITLE_STOPWORDS = frozenset(
    {"of", "the", "for", "and", "in", "on", "at", "to", "as", "a", "an", "by", "from", "with", "de"}
)

# Strip trailing journalistic clauses from extracted role/institution spans.
_TRAILING_CLAUSE_RE = re.compile(
    r"\s*(?:,|;|\b(?:amid|after|following|effective|with immediate effect|ahead of|pending|in a bid|over|to replace)\b).*$",
    re.IGNORECASE,
)

# Honorifics allowed inside person spans (non-greedy so verbs are never swallowed).
_PERSON_SPAN = r"([A-Z][A-Za-z.'\-]+(?:\s+(?:[A-Z][A-Za-z.'\-]+|de|van|al|bin)){1,5}?)"
_ROLE_SPAN = r"([A-Za-z0-9][A-Za-z0-9\s,'&./\-]{2,110}?)"

_PATTERNS: tuple[tuple[re.Pattern[str], str, str], ...] = (
    # "NJC recommends Justice Y for appointment as Chief Judge of Lagos State" / "for Supreme Court"
    (
        re.compile(
            rf"^(?:the\s+)?(?:NJC|National Judicial Council)\s+recommends?\s+{_PERSON_SPAN}\s+"
            rf"(?:for\s+appointment\s+as|for|as)\s+{_ROLE_SPAN}$",
            re.IGNORECASE,
        ),
        "appointment",
        "njc",
    ),
    # "Senate confirms Justice Y as ..." / "House of Assembly confirms Y as ..."
    (
        re.compile(
            rf"^(?:the\s+)?(?:Nigerian\s+)?(?:Senate|National Assembly|House of Assembly|[A-Za-z]+\s+Assembly)\s+"
            rf"confirms?\s+{_PERSON_SPAN}\s+as\s+{_ROLE_SPAN}$",
            re.IGNORECASE,
        ),
        "confirmation",
        "confirm",
    ),
    # "President Tinubu appoints Y as ..." / "Governor X sacks Y as ..." / "Tinubu suspends Y as ..."
    (
        re.compile(
            rf"^(?:President|Vice President|Governor|Gov\.|Minister|Chief Justice|CJN|Speaker|Senate President|"
            rf"[A-Z][A-Za-z.\-]+(?:\s+[A-Z][A-Za-z.\-]+){{0,2}})\s+"
            rf"(appoints?|reappoints?|names?|confirms?|sacks?|removes?|dismisses?|suspends?|impeaches?)\s+"
            rf"{_PERSON_SPAN}\s+as\s+{_ROLE_SPAN}$",
            re.IGNORECASE,
        ),
        "verb_group",
        "subject_verb",
    ),
    # "Y sworn in as Governor of Edo State" / "Y inaugurated as ..."
    (
        re.compile(
            rf"^{_PERSON_SPAN}\s+(?:is\s+|was\s+)?(?:sworn[- ]in|inaugurated)\s+as\s+{_ROLE_SPAN}$",
            re.IGNORECASE,
        ),
        "swearing_in",
        "passive_subject",
    ),
    # "Y elected Chairman of Ikeja Local Government" / "Y wins ... election as ..."
    (
        re.compile(
            rf"^{_PERSON_SPAN}\s+(?:is\s+|was\s+)?elected\s+(?:as\s+)?{_ROLE_SPAN}$",
            re.IGNORECASE,
        ),
        "election",
        "passive_subject",
    ),
    # "Y resigns as ..." / "Y steps down as ..."
    (
        re.compile(
            rf"^{_PERSON_SPAN}\s+(?:resigns?|stepped\s+down|steps\s+down)\s+(?:as|from)\s+{_ROLE_SPAN}$",
            re.IGNORECASE,
        ),
        "resignation",
        "passive_subject",
    ),
    # "Y retires as Justice of ..."
    (
        re.compile(
            rf"^{_PERSON_SPAN}\s+retires?\s+(?:as|from)\s+{_ROLE_SPAN}$",
            re.IGNORECASE,
        ),
        "retirement",
        "passive_subject",
    ),
    # "Y transferred/redeployed as ..."
    (
        re.compile(
            rf"^{_PERSON_SPAN}\s+(?:is\s+|was\s+)?(?:transferred|redeployed)\s+(?:as|to)\s+{_ROLE_SPAN}$",
            re.IGNORECASE,
        ),
        "transfer",
        "passive_subject",
    ),
)

_JUDICIAL_RE = re.compile(
    r"\b(?:justice|chief judge|chief justice|judge|njc|national judicial council|supreme court|"
    r"court of appeal|federal high court|high court|industrial court|tribunal|magistrate|kadi)\b",
    re.IGNORECASE,
)
_LGA_RE = re.compile(
    r"\b(?:lga|local government|area council|council chairman|siec|councillor)\b",
    re.IGNORECASE,
)
_LEGISLATIVE_RE = re.compile(
    r"\b(?:senator|senate president|speaker|house of representatives|house of assembly|national assembly|lawmaker)\b",
    re.IGNORECASE,
)
_ELECTED_ROLE_RE = re.compile(
    r"\b(?:president|vice president|governor|deputy governor|senator|chairman of .*?(?:lga|local government))\b",
    re.IGNORECASE,
)


def _fold(text: str) -> str:
    ascii_text = fold_ascii(text or "").lower()
    ascii_text = _NON_ALNUM_RE.sub(" ", ascii_text)
    return _SPACE_RE.sub(" ", ascii_text).strip()


def _meaningful_title_tokens(text: str) -> set[str]:
    return {tok for tok in _fold(text).split() if len(tok) >= 2 and tok not in _TITLE_STOPWORDS}


def _title_match_score(pos_title: str, role_title: str) -> int:
    norm_pos = _fold(pos_title)
    norm_role = _fold(role_title)
    if not norm_pos or not norm_role:
        return 0
    if norm_pos == norm_role:
        return 1000
    overlap = len(_meaningful_title_tokens(norm_pos) & _meaningful_title_tokens(norm_role))
    return overlap if overlap >= 2 else 0


def _match_departure_position_id(
    open_positions: list[Position],
    to_institution_id: int | None,
    role_title: str,
) -> int | None:
    """Match an open position strictly by institution or >=2 shared meaningful title tokens."""
    if to_institution_id is not None:
        inst_matches = [p for p in open_positions if p.institution_id == to_institution_id and p.id is not None]
        if inst_matches:
            best = max(inst_matches, key=lambda p: _title_match_score(p.title, role_title))
            return best.id

    scored = [
        (score, p)
        for p in open_positions
        if p.id is not None and (score := _title_match_score(p.title, role_title)) > 0
    ]
    if scored:
        best_score, best_pos = max(scored, key=lambda pair: pair[0])
        if best_score > 0:
            return best_pos.id
    return None


def _map_verb_move_kind(verb: str) -> str:
    v = verb.lower()
    if v.startswith(("appoint", "reappoint", "name")):
        return "appointment"
    if v.startswith("confirm"):
        return "confirmation"
    if v.startswith("suspend"):
        return "suspension"
    if v.startswith(("sack", "remove", "dismiss", "impeach")):
        return "removal"
    return "appointment"


def _infer_branch_and_mandate(role_title: str, institution_hint: str, move_kind: str, context: str) -> tuple[str, str]:
    combined = f"{role_title} {institution_hint} {context}"
    if _JUDICIAL_RE.search(combined):
        mandate = "career" if move_kind == "retirement" else "appointed"
        return "judicial", mandate
    if _LGA_RE.search(combined):
        mandate = "elected" if (move_kind == "election" or "chairman" in role_title.lower()) else "appointed"
        return "local_government", mandate
    if _LEGISLATIVE_RE.search(combined):
        mandate = "elected" if (move_kind == "election" or "senator" in role_title.lower()) else "appointed"
        return "legislative", mandate
    if move_kind == "election" or _ELECTED_ROLE_RE.search(role_title):
        return "executive", "elected"
    return "executive", "appointed"


def _extract_institution_hint(role_title: str, full_text: str) -> str:
    """Derive the most specific institution phrase present in ``role_title`` or ``full_text``."""
    # e.g. "Chairman of Ikeja LGA" -> "Ikeja LGA"
    # e.g. "Justice of the Supreme Court" -> "Supreme Court"
    # e.g. "Minister of Finance" -> "Ministry of Finance" if present, else "Finance"
    m_court = re.search(
        r"\b(Supreme Court(?: of Nigeria)?|Court of Appeal|Federal High Court|"
        r"(?:[A-Z][A-Za-z\-]+\s+)?State High Court|National Industrial Court|Election Petition Tribunal)\b",
        f"{role_title} {full_text}",
    )
    if m_court:
        return m_court.group(1).strip()

    m_lga = re.search(
        r"\b([A-Z][A-Za-z\-]+(?:\s+[A-Z][A-Za-z\-]+){0,2}\s+(?:LGA|Local Government(?: Area)?|Area Council))\b",
        f"{role_title} {full_text}",
    )
    if m_lga:
        return m_lga.group(1).strip()

    m_ministry = re.search(
        r"\b((?:Federal\s+)?Ministry of [A-Z][A-Za-z,\s&\-]{2,50}|"
        r"(?:EFCC|ICPC|INEC|CBN|Central Bank of Nigeria|Nigeria Police Force|NCC|NNPC))\b",
        f"{role_title} {full_text}",
    )
    if m_ministry:
        return m_ministry.group(1).strip()

    m_of = re.search(r"\b(?:of|for)\s+(?:the\s+)?([A-Z][A-Za-z0-9\s,&\-]{2,60})$", role_title)
    if m_of:
        return m_of.group(1).strip()
    return ""


def _clean_role_span(raw_role: str) -> str:
    cleaned = _TRAILING_CLAUSE_RE.sub("", raw_role or "").strip(" .,:;-")
    return _SPACE_RE.sub(" ", cleaned)


def extract_move_deterministic(headline: str, summary: str = "") -> dict[str, Any] | None:
    """Parse Nigerian political, judicial, and LGA move headlines deterministically."""
    candidates = [s.strip() for s in re.split(r"[.?!;\n]+", headline or "") if s.strip()]
    if summary:
        candidates.extend(s.strip() for s in re.split(r"[.?!;\n]+", summary) if s.strip())

    full_text = f"{headline} {summary}".strip()
    for sentence in candidates:
        clean_sent = _SPACE_RE.sub(" ", sentence).strip()
        if len(clean_sent) < 12:
            continue
        for pattern, kind_tag, mode in _PATTERNS:
            match = pattern.match(clean_sent)
            if not match:
                continue

            if mode == "subject_verb":
                verb = match.group(1)
                person_raw = match.group(2)
                role_raw = match.group(3)
                move_kind = _map_verb_move_kind(verb)
            else:
                person_raw = match.group(1)
                role_raw = match.group(2)
                move_kind = kind_tag

            person_name = _SPACE_RE.sub(" ", person_raw).strip(" ,.")
            role_title = _clean_role_span(role_raw)
            if not person_name or not role_title or len(role_title) < 3:
                continue

            institution_hint = _extract_institution_hint(role_title, full_text)
            branch, mandate_kind = _infer_branch_and_mandate(role_title, institution_hint, move_kind, clean_sent)
            return {
                "person_name": person_name,
                "role_title": role_title[:160],
                "institution_hint": institution_hint[:160],
                "move_kind": move_kind if move_kind in MOVE_KINDS else "appointment",
                "branch": branch if branch in BRANCHES else "executive",
                "mandate_kind": mandate_kind,
            }
    return None


def validate_verbatim_move(person_name: str, role_title: str, institution_name: str, text: str) -> bool:
    """Ensure person, role title, and institution name all appear in ``text``."""
    haystack = _fold(text)
    if not haystack:
        return False
    padded = f" {haystack} "
    for value in (person_name, role_title, institution_name):
        part = _fold(value)
        if not part or f" {part} " not in padded:
            return False
    return True


def extract_move_llm(headline: str, summary: str = "") -> dict[str, Any] | None:
    """Optional Anthropic fallback called only when ``anthropic_api_key`` is configured."""
    api_key = (get_settings().anthropic_api_key or "").strip()
    if not api_key:
        return None
    try:
        import anthropic
    except ImportError:
        return None

    prompt = (
        "Extract a Nigerian political, judicial, or local government career move from this news item. "
        "Return JSON only with keys: person_name, role_title, institution_hint, move_kind "
        f"(one of {MOVE_KINDS}), branch (one of {BRANCHES}), mandate_kind (elected|appointed|caretaker|career|other), "
        "or null if no move is reported.\n\n"
        f"Headline: {headline}\nSummary: {summary}"
    )
    try:
        client = anthropic.Anthropic(api_key=api_key)
        response = client.messages.create(
            model="claude-3-5-haiku-latest",
            max_tokens=300,
            messages=[{"role": "user", "content": prompt}],
        )
        raw = "".join(getattr(block, "text", "") for block in getattr(response, "content", [])).strip()
        if not raw or raw.lower() == "null":
            return None
        match = re.search(r"\{.*\}", raw, re.DOTALL)
        if not match:
            return None
        data = json.loads(match.group(0))
        if not isinstance(data, dict) or not data.get("person_name") or not data.get("role_title"):
            return None
        if data.get("move_kind") not in MOVE_KINDS:
            data["move_kind"] = "appointment"
        if data.get("branch") not in BRANCHES:
            data["branch"] = "executive"
        data.setdefault("mandate_kind", "appointed")
        data.setdefault("institution_hint", "")
        return data
    except Exception as exc:  # noqa: BLE001
        log.warning("LLM move extraction failed: %s", exc)
        return None


def _unique_official_slug(session: Session, base_slug: str) -> str:
    candidate = base_slug
    idx = 2
    while session.exec(select(Official.id).where(Official.slug == candidate)).first() is not None:
        candidate = f"{base_slug}-{idx}"
        idx += 1
    return candidate


def _unique_institution_slug(session: Session, base_slug: str) -> str:
    candidate = base_slug
    idx = 2
    while session.exec(select(Institution.id).where(Institution.slug == candidate)).first() is not None:
        candidate = f"{base_slug}-{idx}"
        idx += 1
    return candidate


def _resolve_official(session: Session, person_name: str) -> tuple[Official, bool]:
    norm = normalize_name(person_name)
    existing = session.exec(
        select(Official).where(Official.normalized_name == norm, Official.merged_into_id.is_(None))
    ).first()
    if existing is not None:
        verified = bool(existing.active and existing.publication_status == "verified")
        return existing, verified

    # Check aliases on active verified officials.
    for candidate in session.exec(select(Official).where(Official.active == True, Official.merged_into_id.is_(None))):
        try:
            aliases = json.loads(candidate.aliases_json or "[]")
        except ValueError:
            aliases = []
        if any(normalize_name(str(a)) == norm for a in aliases):
            return candidate, candidate.publication_status == "verified"

    clean_name, honorifics = strip_honorifics(person_name)
    slug = _unique_official_slug(session, official_slug(person_name))
    created = Official(
        slug=slug,
        name=(clean_name or person_name)[:160],
        normalized_name=norm or slug,
        honorifics=", ".join(honorifics) if honorifics else None,
        publication_status="pending_review",
        active=True,
    )
    session.add(created)
    session.flush()
    return created, False


def _institution_kind_for_branch(branch: str, hint: str) -> str:
    low = hint.lower()
    if branch == "judicial" or "court" in low or "tribunal" in low:
        return "tribunal" if "tribunal" in low else "judiciary"
    if branch == "local_government" or "lga" in low or "local government" in low:
        return "local_government"
    if branch == "legislative" or "senate" in low or "assembly" in low or "house of" in low:
        return "legislature"
    if "ministry" in low:
        return "ministry"
    if "state" in low or "governor" in low:
        return "state_government"
    return "agency" if "agency" in low or "commission" in low else "other"


def _resolve_institution(session: Session, hint: str, branch: str, source_url: str) -> tuple[Institution | None, bool]:
    norm_hint = _fold(hint)
    if not norm_hint:
        return None, False

    all_insts = list(session.exec(select(Institution).where(Institution.active == True)))
    for inst in all_insts:
        if _fold(inst.name) == norm_hint or _fold(inst.normalized_name) == norm_hint:
            return inst, True

    if len(norm_hint) >= 6:
        for inst in all_insts:
            inst_norm = _fold(inst.name)
            if norm_hint in inst_norm or (len(inst_norm) >= 6 and inst_norm in norm_hint):
                return inst, True

    kind = _institution_kind_for_branch(branch, hint)
    if kind not in INSTITUTION_KINDS:
        kind = "other"
    slug = _unique_institution_slug(session, slugify(hint))
    created = Institution(
        slug=slug,
        name=hint[:160],
        normalized_name=norm_hint,
        kind=kind,
        country_code="NG",
        description=f"Extracted from move report: {source_url}"[:500],
        active=True,
    )
    session.add(created)
    session.flush()
    return created, False


def process_curated_moves(session: Session, *, items: list[CuratedItem] | None = None) -> dict[str, int]:
    """Extract career moves from curated items and submit them through ``app.people.moves``."""
    if items is None:
        items = list(session.exec(select(CuratedItem).order_by(CuratedItem.id.desc()).limit(200)))

    summary = {"scanned": 0, "extracted": 0, "auto_approved": 0, "pending": 0, "skipped": 0}
    existing_urls = {url for url in session.exec(select(OfficeMove.source_url)) if url}

    for item in items:
        summary["scanned"] += 1
        if item.url in existing_urls:
            summary["skipped"] += 1
            continue

        extracted = extract_move_deterministic(item.title, item.summary or "")
        if extracted is None and (get_settings().anthropic_api_key or "").strip():
            extracted = extract_move_llm(item.title, item.summary or "")
        if extracted is None:
            continue

        summary["extracted"] += 1
        official, official_verified = _resolve_official(session, extracted["person_name"])
        if official.id is None:
            continue

        inst, inst_verified = _resolve_institution(
            session,
            extracted.get("institution_hint") or "",
            extracted.get("branch") or "executive",
            item.url,
        )

        move_kind = extracted["move_kind"]
        is_departure = move_kind in ("resignation", "retirement", "removal", "suspension")
        from_pos_id: int | None = None
        if is_departure:
            open_positions = list(
                session.exec(
                    select(Position).where(
                        Position.official_id == official.id,
                        Position.ended_on.is_(None),
                    )
                )
            )
            from_pos_id = _match_departure_position_id(
                open_positions,
                inst.id if inst is not None else None,
                extracted["role_title"],
            )

        full_text = f"{item.title}. {item.summary or ''}".strip()
        excerpt = " ".join(full_text.split())[:600]
        verbatim_ok = bool(
            inst is not None
            and validate_verbatim_move(
                extracted["person_name"],
                extracted["role_title"],
                inst.name,
                full_text,
            )
        )
        can_auto = bool(
            official_verified
            and inst_verified
            and verbatim_ok
            and item.url
            and (not is_departure or from_pos_id is not None)
        )

        to_inst_id = None if (is_departure and can_auto) else (inst.id if inst else None)
        data = MoveInput(
            official_id=official.id,
            to_institution_id=to_inst_id,
            to_title=extracted["role_title"],
            to_branch=extracted["branch"],
            to_mandate_kind=extracted["mandate_kind"],
            move_kind=move_kind,
            from_position_id=from_pos_id,
            effective_on=item.published_at.date() if item.published_at else None,
            source_name=item.publisher_domain or "curated-news",
            source_url=item.url,
            source_excerpt=excerpt,
            origin="extraction",
            evidence_kind="reported",
            auto_approve=can_auto,
        )
        try:
            move = submit_move(session, data)
            existing_urls.add(item.url)
            if move.status == "approved":
                summary["auto_approved"] += 1
            else:
                summary["pending"] += 1
        except MoveError as exc:
            log.warning("Move submission skipped for %s: %s", item.url, exc)
            session.rollback()

    return summary
