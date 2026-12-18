"""Deterministic Wikipedia infobox + lead-prose parser and official enrichment."""
from __future__ import annotations

import html
import re
from datetime import date
from typing import Any

from sqlmodel import Session, select

from app.models import EducationRecord, Institution, Official, PartyMembership, utcnow
from app.people.normalize import normalize_name, slugify

WIKIPEDIA_SOURCE_NAME = "Wikipedia"

_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_REF_PAIR_RE = re.compile(r"<ref\b[^>]*>.*?</ref>", re.DOTALL | re.IGNORECASE)
_REF_SELF_RE = re.compile(r"<ref\b[^>]*/\s*>", re.IGNORECASE)
_BR_RE = re.compile(r"<br\s*/?>", re.IGNORECASE)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_FILE_LINK_RE = re.compile(r"\[\[(?:File|Image):[^\]]+\]\]", re.IGNORECASE)
_WIKILINK_RE = re.compile(r"\[\[(?:[^|\]]*\|)?([^\]]+)\]\]")
_YEAR_RE = re.compile(r"\b((?:18|19|20)\d{2})\b")
_INFOBOX_START_RE = re.compile(r"\{\{\s*Infobox\b", re.IGNORECASE)

_LIST_TEMPLATES = frozenset(
    {
        "ubl",
        "unbulleted list",
        "hlist",
        "bulleted list",
        "flatlist",
        "plainlist",
        "collapsible list",
    }
)
_PASS_THROUGH_TEMPLATES = frozenset({"nowrap", "small", "big", "lang", "abbr", "circa", "c."})

_DEGREE_ONLY_RE = re.compile(
    r"^(?:B\.?A\.?|B\.?Sc\.?|M\.?A\.?|M\.?Sc\.?|M\.?B\.?A\.?|LL\.?B\.?|LL\.?M\.?|Ph\.?D\.?|B\.?L\.?|J\.?D\.?|S\.?J\.?D\.?)$",
    re.IGNORECASE,
)
_TRAILING_QUALIFIER_RE = re.compile(
    r"\s*\([^)]*(?:\b(?:19|20)\d{2}\b|\b(?:LL\.?[BM]|B\.?Sc|B\.?A|M\.?Sc|M\.?A|M\.?B\.?A|Ph\.?D|B\.?L)\b)[^)]*\)\s*$",
    re.IGNORECASE,
)

_BAR_CALL_PATTERNS = (
    re.compile(
        r"called\s+to\s+the\s+(?:Nigerian\s+)?[Bb]ar(?:\s+of\s+Nigeria)?[^.\n;]{0,50}?\b((?:19|20)\d{2})\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"admitted\s+to\s+the\s+(?:Nigerian\s+)?[Bb]ar(?:\s+of\s+Nigeria)?[^.\n;]{0,50}?\b((?:19|20)\d{2})\b",
        re.IGNORECASE,
    ),
    re.compile(r"\bbar\s+call\s*(?:year)?\s*[:=-]?\s*\b((?:19|20)\d{2})\b", re.IGNORECASE),
)

_PROSE_BORN_RE = re.compile(
    r"\bborn\s+(?:on\s+)?(?:\d{1,2}\s+[A-Za-z]+\s+|[A-Za-z]+\s+\d{1,2},?\s+)?((?:18|19|20)\d{2})\b",
    re.IGNORECASE,
)
_PROSE_DIED_RE = re.compile(
    r"\bdied\s+(?:on\s+)?(?:\d{1,2}\s+[A-Za-z]+\s+|[A-Za-z]+\s+\d{1,2},?\s+)?((?:19|20)\d{2})\b",
    re.IGNORECASE,
)
_PROSE_LIFESPAN_RE = re.compile(
    r"\(\s*(?:\d{1,2}\s+[A-Za-z]+\s+|[A-Za-z]+\s+\d{1,2},?\s+)?((?:18|19|20)\d{2})\s*[–—-]\s*"
    r"(?:\d{1,2}\s+[A-Za-z]+\s+|[A-Za-z]+\s+\d{1,2},?\s+)?((?:19|20)\d{2})\s*\)",
)
_PROSE_HOMETOWN_RE = re.compile(
    r"\b(?:hails\s+from|native\s+of|indigene\s+of)\s+([A-Z][A-Za-z\s'-]{1,50}(?:,\s*[A-Z][A-Za-z\s'-]{1,40})?)",
)

_PARTY_PAREN_RE = re.compile(r"^(?P<name>.+?)\s*\((?P<range>[^()]+)\)\s*$")
_PARTY_RANGE_RE = re.compile(
    r"^(?P<start>(?:19|20)\d{2})\s*[–—-]\s*(?P<end>(?:19|20)\d{2}|present|now|incumbent|current)?$",
    re.IGNORECASE,
)
_PARTY_SINCE_RE = re.compile(r"^since\s+(?P<start>(?:19|20)\d{2})$", re.IGNORECASE)
_PARTY_UNTIL_RE = re.compile(r"^(?:until|to|before)\s+(?P<end>(?:19|20)\d{2})$", re.IGNORECASE)


def _strip_refs_and_comments(text: str) -> str:
    cleaned = _COMMENT_RE.sub("", text or "")
    cleaned = _REF_PAIR_RE.sub("", cleaned)
    cleaned = _REF_SELF_RE.sub("", cleaned)
    return cleaned


def _split_top_level(text: str, sep: str = "|") -> list[str]:
    """Split ``text`` on ``sep`` only at brace/bracket depth 0."""
    parts: list[str] = []
    buf: list[str] = []
    brace_depth = 0
    bracket_depth = 0
    i = 0
    n = len(text)
    while i < n:
        two = text[i : i + 2]
        if two == "{{":
            brace_depth += 1
            buf.append(two)
            i += 2
            continue
        if two == "}}" and brace_depth > 0:
            brace_depth -= 1
            buf.append(two)
            i += 2
            continue
        if two == "[[":
            bracket_depth += 1
            buf.append(two)
            i += 2
            continue
        if two == "]]" and bracket_depth > 0:
            bracket_depth -= 1
            buf.append(two)
            i += 2
            continue
        if text[i] == sep and brace_depth == 0 and bracket_depth == 0:
            parts.append("".join(buf))
            buf.clear()
            i += 1
            continue
        buf.append(text[i])
        i += 1
    parts.append("".join(buf))
    return parts


def _extract_infobox_fields(wikitext: str) -> tuple[dict[str, str], str]:
    """Return ``(fields_dict, prose_without_infobox)`` from cleaned wikitext."""
    cleaned = _strip_refs_and_comments(wikitext)
    match = _INFOBOX_START_RE.search(cleaned)
    if not match:
        return {}, cleaned

    start = match.start()
    depth = 0
    end = len(cleaned)
    i = start
    while i < len(cleaned) - 1:
        two = cleaned[i : i + 2]
        if two == "{{":
            depth += 1
            i += 2
            continue
        if two == "}}":
            depth -= 1
            i += 2
            if depth <= 0:
                end = i
                break
            continue
        i += 1

    infobox_body = cleaned[start + 2 : end - 2] if end > start + 4 else ""
    prose = (cleaned[:start] + "\n" + cleaned[end:]).strip()

    segments = _split_top_level(infobox_body, "|")
    fields: dict[str, str] = {}
    for seg in segments[1:]:
        if "=" not in seg:
            continue
        key, val = seg.split("=", 1)
        norm_key = re.sub(r"[\s_-]+", "_", key.strip().lower())
        if norm_key:
            fields[norm_key] = val.strip()
    return fields, prose


def _expand_templates(text: str) -> str:
    """Recursively unwrap common Wikipedia list/formatting templates into newline-separated text."""
    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        if text[i : i + 2] == "{{":
            depth = 1
            j = i + 2
            while j < n - 1 and depth > 0:
                two = text[j : j + 2]
                if two == "{{":
                    depth += 1
                    j += 2
                elif two == "}}":
                    depth -= 1
                    j += 2
                else:
                    j += 1
            inner = text[i + 2 : j - 2] if depth == 0 else text[i + 2 :]
            parts = _split_top_level(inner, "|")
            tpl_name = parts[0].strip().lower() if parts else ""
            args = parts[1:]

            if tpl_name in _LIST_TEMPLATES:
                items: list[str] = []
                for arg in args:
                    stripped = arg.strip()
                    if not stripped:
                        continue
                    if "=" in stripped and not stripped.startswith(("http://", "https://", "[[")):
                        k, v = stripped.split("=", 1)
                        if k.strip().lower() in {"class", "style", "list_style", "liststyle", "framestyle", "title", "1", "2"}:
                            if k.strip() not in {"1", "2"}:
                                continue
                            stripped = v.strip()
                    items.append(_expand_templates(stripped))
                out.append("\n".join(item for item in items if item))
            elif tpl_name in _PASS_THROUGH_TEMPLATES:
                content = [a.strip() for a in args if a.strip() and "=" not in a.split("[[")[0]]
                if content:
                    out.append(_expand_templates(content[0]))
            elif tpl_name.startswith("flag") and args:
                if tpl_name != "flagicon":
                    out.append(_expand_templates(args[0].strip()))
            else:
                # Drop metadata templates (e.g. birth date) in plain text expansion
                pass
            i = j
        else:
            out.append(text[i])
            i += 1
    return "".join(out)


def _clean_wikitext_fragment(text: str) -> str:
    cleaned = _FILE_LINK_RE.sub("", text or "")
    cleaned = _BR_RE.sub("\n", cleaned)
    cleaned = _expand_templates(cleaned)
    for _ in range(2):
        cleaned = _WIKILINK_RE.sub(r"\1", cleaned)
    cleaned = cleaned.replace("'''", "").replace("''", "")
    cleaned = _HTML_TAG_RE.sub("", cleaned)
    return html.unescape(cleaned)


def _split_list_items(raw_value: str) -> list[str]:
    if not raw_value:
        return []
    cleaned = _clean_wikitext_fragment(raw_value)
    items: list[str] = []
    for line in cleaned.splitlines():
        for chunk in line.split(";"):
            item = re.sub(r"^\s*[*•\-–]+\s*", "", chunk).strip()
            item = re.sub(r"\s+", " ", item).strip(" ,")
            if item:
                items.append(item)
    return items


def _clean_school_name(raw_item: str) -> str:
    name = _TRAILING_QUALIFIER_RE.sub("", raw_item).strip(" ,;")
    return re.sub(r"\s+", " ", name).strip()


def _parse_year_from_field(raw_value: str) -> int | None:
    if not raw_value:
        return None
    m = _YEAR_RE.search(raw_value)
    if not m:
        return None
    year = int(m.group(1))
    return year if 1800 <= year <= 2100 else None


def _parse_birth_year_from_death_template(raw_death: str) -> int | None:
    m = re.search(r"\{\{\s*(?:death\s+date\s+and\s+age|dda)\s*\|([^}]+)\}\}", raw_death, re.IGNORECASE)
    if not m:
        return None
    years = [int(y) for y in _YEAR_RE.findall(m.group(1)) if 1800 <= int(y) <= 2100]
    return years[1] if len(years) >= 2 else None


def _parse_party_entries(raw_values: list[str]) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    seen: set[tuple[str, int | None, int | None]] = set()

    for raw in raw_values:
        for line in _split_list_items(raw):
            segments = re.split(r"(?<=\))\s*,\s*", line)
            for seg in segments:
                seg = seg.strip()
                if not seg or seg.lower() in {"none", "n/a", "unknown"}:
                    continue

                party_name = seg
                start_year: int | None = None
                end_year: int | None = None

                m_paren = _PARTY_PAREN_RE.match(seg)
                if m_paren:
                    candidate_range = m_paren.group("range").strip()
                    m_range = _PARTY_RANGE_RE.match(candidate_range)
                    m_since = _PARTY_SINCE_RE.match(candidate_range)
                    m_until = _PARTY_UNTIL_RE.match(candidate_range)
                    if m_range:
                        party_name = m_paren.group("name").strip()
                        start_year = int(m_range.group("start"))
                        end_raw = (m_range.group("end") or "").strip().lower()
                        if end_raw and end_raw.isdigit():
                            end_year = int(end_raw)
                    elif m_since:
                        party_name = m_paren.group("name").strip()
                        start_year = int(m_since.group("start"))
                    elif m_until:
                        party_name = m_paren.group("name").strip()
                        end_year = int(m_until.group("end"))
                    elif candidate_range.isdigit() and len(candidate_range) == 4:
                        party_name = m_paren.group("name").strip()
                        start_year = int(candidate_range)

                party_name = re.sub(r"\s+", " ", party_name).strip(" ,;-")
                if not party_name:
                    continue
                p_slug = slugify(party_name)
                key = (p_slug, start_year, end_year)
                if key in seen:
                    continue
                seen.add(key)
                entries.append(
                    {
                        "party_name": party_name,
                        "party_slug": p_slug,
                        "start_year": start_year,
                        "end_year": end_year,
                    }
                )
    return entries


def parse_wikipedia_infobox(wikitext: str, *, title: str = "") -> dict[str, Any]:
    """Deterministically parse Wikipedia infobox fields and lead prose cues."""
    fields, prose = _extract_infobox_fields(wikitext or "")
    plain_prose = _clean_wikitext_fragment(prose)

    # Alma mater
    alma_mater: list[str] = []
    seen_schools: set[str] = set()
    raw_alma = fields.get("alma_mater") or ""
    candidates = _split_list_items(raw_alma)
    if not candidates and fields.get("education"):
        candidates = [c for c in _split_list_items(fields["education"]) if not _DEGREE_ONLY_RE.match(c)]

    for item in candidates:
        school = _clean_school_name(item)
        if not school or _DEGREE_ONLY_RE.match(school):
            continue
        norm = normalize_name(school)
        if norm and norm not in seen_schools:
            seen_schools.add(norm)
            alma_mater.append(school)

    # Birth / death years
    birth_year = _parse_year_from_field(fields.get("birth_date", ""))
    death_year = _parse_year_from_field(fields.get("death_date", ""))
    if birth_year is None and fields.get("death_date"):
        birth_year = _parse_birth_year_from_death_template(fields["death_date"])

    lead_window = plain_prose[:2500]
    if birth_year is None or death_year is None:
        m_span = _PROSE_LIFESPAN_RE.search(lead_window)
        if m_span:
            if birth_year is None:
                birth_year = int(m_span.group(1))
            if death_year is None:
                death_year = int(m_span.group(2))
    if birth_year is None:
        m_born = _PROSE_BORN_RE.search(lead_window)
        if m_born:
            birth_year = int(m_born.group(1))
    if death_year is None:
        m_died = _PROSE_DIED_RE.search(lead_window)
        if m_died:
            death_year = int(m_died.group(1))

    # Birth place / hometown
    raw_bp = fields.get("birth_place") or fields.get("birthplace") or ""
    bp_parts = _split_list_items(raw_bp)
    birth_place = ", ".join(bp_parts) if bp_parts else None

    raw_ht = fields.get("hometown") or fields.get("origin") or ""
    ht_parts = _split_list_items(raw_ht)
    hometown = ", ".join(ht_parts) if ht_parts else None
    if hometown is None:
        m_ht = _PROSE_HOMETOWN_RE.search(lead_window)
        if m_ht:
            hometown = re.sub(r"\s+", " ", m_ht.group(1)).strip(" ,.;") or None

    # Bar call year
    bar_call_year: int | None = None
    for bar_key in ("bar_admission", "called_to_bar", "call_to_bar", "year_called"):
        if fields.get(bar_key):
            bar_call_year = _parse_year_from_field(fields[bar_key])
            if bar_call_year is not None:
                break
    if bar_call_year is None:
        for pat in _BAR_CALL_PATTERNS:
            m_bar = pat.search(plain_prose)
            if m_bar:
                yr = int(m_bar.group(1))
                if 1900 <= yr <= 2100:
                    bar_call_year = yr
                    break

    # Party history
    party_raws = [fields[k] for k in ("party", "otherparty", "other_party", "political_party") if fields.get(k)]
    party_history = _parse_party_entries(party_raws)

    return {
        "title": title,
        "alma_mater": alma_mater,
        "bar_call_year": bar_call_year,
        "birth_place": birth_place,
        "hometown": hometown,
        "birth_year": birth_year,
        "death_year": death_year,
        "party_history": party_history,
    }


def _classify_school_kind(name: str) -> str:
    low = (name or "").lower()
    if "law school" in low:
        return "law_school"
    if "university" in low or "polytechnic" in low or "college of " in low:
        return "university"
    return "school"


def _get_or_create_school(session: Session, name: str) -> Institution:
    norm = normalize_name(name) or slugify(name)
    existing = session.exec(select(Institution).where(Institution.normalized_name == norm)).first()
    if existing is not None:
        return existing

    base_slug = slugify(name)
    slug = base_slug
    idx = 2
    while session.exec(select(Institution.id).where(Institution.slug == slug)).first() is not None:
        slug = f"{base_slug}-{idx}"
        idx += 1

    inst = Institution(
        slug=slug,
        name=name[:160],
        normalized_name=norm,
        kind=_classify_school_kind(name),
        country_code="NG",
        active=True,
    )
    session.add(inst)
    session.flush()
    return inst


def _match_party_institution_id(session: Session, party_name: str, party_slug: str) -> int | None:
    by_slug = session.exec(
        select(Institution.id).where(Institution.kind == "political_party", Institution.slug == party_slug)
    ).first()
    if by_slug is not None:
        return by_slug
    norm = normalize_name(party_name)
    if norm:
        by_norm = session.exec(
            select(Institution.id).where(Institution.kind == "political_party", Institution.normalized_name == norm)
        ).first()
        if by_norm is not None:
            return by_norm
    return None


def enrich_official_from_wikipedia(
    session: Session,
    official: Official,
    *,
    wikitext: str,
    page_url: str,
) -> dict[str, Any]:
    """Update missing biographical fields and idempotently insert EducationRecord and PartyMembership rows."""
    parsed = parse_wikipedia_infobox(wikitext, title=official.wikipedia_title or official.name)
    if official.id is None:
        session.add(official)
        session.flush()

    updated_fields: list[str] = []
    for field_name in ("bar_call_year", "hometown", "birth_year", "death_year", "birth_place"):
        val = parsed.get(field_name)
        if val is not None and not getattr(official, field_name):
            setattr(official, field_name, val)
            updated_fields.append(field_name)

    if updated_fields:
        official.updated_at = utcnow()
        session.add(official)
        session.flush()

    education_added = 0
    for school_name in parsed.get("alma_mater") or []:
        if official.id is None:
            continue
        inst = _get_or_create_school(session, school_name)
        if inst.id is None:
            continue
        dup = session.exec(
            select(EducationRecord.id).where(
                EducationRecord.official_id == official.id,
                EducationRecord.institution_id == inst.id,
            )
        ).first()
        if dup is None:
            session.add(
                EducationRecord(
                    official_id=official.id,
                    institution_id=inst.id,
                    source_name=WIKIPEDIA_SOURCE_NAME,
                    source_url=page_url,
                )
            )
            education_added += 1

    party_added = 0
    for party in parsed.get("party_history") or []:
        if official.id is None:
            continue
        p_slug = party["party_slug"]
        started_on = date(party["start_year"], 1, 1) if party.get("start_year") else None
        ended_on = date(party["end_year"], 1, 1) if party.get("end_year") else None

        stmt = select(PartyMembership.id).where(
            PartyMembership.official_id == official.id,
            PartyMembership.party_slug == p_slug,
            PartyMembership.started_on.is_(None) if started_on is None else PartyMembership.started_on == started_on,
            PartyMembership.ended_on.is_(None) if ended_on is None else PartyMembership.ended_on == ended_on,
        )
        if session.exec(stmt).first() is None:
            party_inst_id = _match_party_institution_id(session, party["party_name"], p_slug)
            session.add(
                PartyMembership(
                    official_id=official.id,
                    party_slug=p_slug,
                    party_institution_id=party_inst_id,
                    started_on=started_on,
                    ended_on=ended_on,
                    source_name=WIKIPEDIA_SOURCE_NAME,
                    source_url=page_url,
                )
            )
            party_added += 1

    session.commit()
    return {
        "updated_fields": updated_fields,
        "education_added": education_added,
        "party_memberships_added": party_added,
        "parsed": parsed,
    }
