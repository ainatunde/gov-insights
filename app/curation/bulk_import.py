"""Source-attributed CSV bulk importer for Nigerian officials, positions, education, and party history."""
from __future__ import annotations

import csv
import io
from datetime import date
from typing import Any

from sqlmodel import Session, select

from app.models import (
    BRANCHES,
    INSTITUTION_KINDS,
    MANDATE_KINDS,
    AdminRegion,
    EducationRecord,
    Institution,
    Official,
    PartyMembership,
    Position,
    utcnow,
)
from app.people.normalize import normalize_name, official_slug, slugify, strip_honorifics

_VALID_BRANCHES = frozenset(BRANCHES)
_VALID_MANDATES = frozenset(MANDATE_KINDS)
_VALID_INST_KINDS = frozenset(INSTITUTION_KINDS)

_BRANCH_TO_INST_KIND: dict[str, str] = {
    "executive": "ministry",
    "legislative": "legislature",
    "judicial": "judiciary",
    "local_government": "local_government",
    "agency": "agency",
    "party": "political_party",
    "military": "military_academy",
    "private": "company",
    "academic": "university",
}

_PARTY_ABBREVIATIONS: dict[str, str] = {
    "apc": "all-progressives-congress",
    "pdp": "peoples-democratic-party",
    "lp": "labour-party-nigeria",
    "nnpp": "new-nigeria-peoples-party",
    "apga": "all-progressives-grand-alliance",
    "sdp": "social-democratic-party-nigeria",
}


def _parse_int(raw: str | None) -> int | None:
    text = (raw or "").strip()
    if not text:
        return None
    try:
        return int(text)
    except ValueError:
        return None


def _parse_date(raw: str | None) -> date | None:
    text = (raw or "").strip()
    if not text:
        return None
    if len(text) == 4 and text.isdigit():
        return date(int(text), 1, 1)
    try:
        return date.fromisoformat(text)
    except ValueError:
        for fmt_sep in ("/", "-"):
            parts = text.split(fmt_sep)
            if len(parts) == 3 and all(p.isdigit() for p in parts):
                try:
                    if len(parts[0]) == 4:
                        return date(int(parts[0]), int(parts[1]), int(parts[2]))
                    if len(parts[2]) == 4:
                        return date(int(parts[2]), int(parts[1]), int(parts[0]))
                except ValueError:
                    return None
        return None


def _strip_suffix(text: str, suffixes: tuple[str, ...]) -> str:
    lowered = text.casefold()
    for suffix in suffixes:
        if lowered.endswith(suffix):
            return text[: len(text) - len(suffix)].strip()
    return text


def _resolve_regions(
    regions: list[AdminRegion],
    state_raw: str,
    lga_raw: str,
) -> tuple[AdminRegion | None, AdminRegion | None]:
    states = [r for r in regions if r.kind == "state"]
    lgas = [r for r in regions if r.kind == "lga"]

    state_obj: AdminRegion | None = None
    if state_raw:
        candidates = [state_raw, _strip_suffix(state_raw, (" state",))]
        if state_raw.casefold() in ("abuja", "federal capital territory"):
            candidates.append("fct")
        for cand in candidates:
            c_fold = cand.casefold()
            c_slug = slugify(cand)
            state_obj = next(
                (
                    s
                    for s in states
                    if s.slug == c_slug
                    or s.name.casefold() == c_fold
                    or (s.code and s.code.casefold() == c_fold)
                ),
                None,
            )
            if state_obj is not None:
                break

    lga_obj: AdminRegion | None = None
    if lga_raw:
        lga_clean = _strip_suffix(lga_raw, (" local government area", " local government", " area council", " lga"))
        lga_candidates = [lga_raw, lga_clean] if lga_clean != lga_raw else [lga_raw]

        if state_obj is not None:
            pool = [r for r in lgas if r.parent_id == state_obj.id]
            for cand in lga_candidates:
                c_fold = cand.casefold()
                c_slug = slugify(cand)
                prefixed_slug = f"{state_obj.slug}-{c_slug}"
                lga_obj = next(
                    (
                        r
                        for r in pool
                        if r.name.casefold() == c_fold or r.slug == c_slug or r.slug == prefixed_slug
                    ),
                    None,
                )
                if lga_obj is not None:
                    break
        else:
            for cand in lga_candidates:
                c_fold = cand.casefold()
                c_slug = slugify(cand)
                matches = [r for r in lgas if r.name.casefold() == c_fold or r.slug == c_slug]
                if len(matches) == 1:
                    lga_obj = matches[0]
                    if lga_obj.parent_id is not None:
                        state_obj = next((s for s in states if s.id == lga_obj.parent_id), None)
                    break

    return state_obj, lga_obj


def _infer_institution_kind(name: str, branch: str | None = None) -> str:
    lower = name.casefold()
    if "law school" in lower:
        return "law_school"
    if "university" in lower or "polytechnic" in lower:
        return "university"
    if "defence academy" in lower or "military" in lower or "nipss" in lower:
        return "military_academy"
    if "college" in lower or "school" in lower or "academy" in lower:
        return "school"
    if "supreme court" in lower or "court" in lower or "tribunal" in lower or "judicial" in lower:
        return "judiciary"
    if "senate" in lower or "house of representatives" in lower or "house of assembly" in lower or "assembly" in lower:
        return "legislature"
    if "local government" in lower or "area council" in lower or "lga" in lower:
        return "local_government"
    if "state government" in lower:
        return "state_government"
    if "ministry" in lower or "presidency" in lower:
        return "ministry"
    if "commission" in lower or "agency" in lower or "authority" in lower or "service" in lower or "bank" in lower:
        return "agency"
    if branch and branch in _BRANCH_TO_INST_KIND:
        kind = _BRANCH_TO_INST_KIND[branch]
        if kind in _VALID_INST_KINDS:
            return kind
    return "other"


def _get_or_create_institution(
    session: Session,
    name: str,
    *,
    kind: str,
    region_id: int | None = None,
) -> Institution:
    base_slug = slugify(name)
    norm = normalize_name(name) or base_slug
    inst = session.exec(select(Institution).where(Institution.slug == base_slug)).first()
    if inst is None:
        inst = session.exec(select(Institution).where(Institution.normalized_name == norm)).first()
    if inst is not None:
        return inst

    slug = base_slug
    idx = 2
    while session.exec(select(Institution.id).where(Institution.slug == slug)).first() is not None:
        slug = f"{base_slug}-{idx}"
        idx += 1

    safe_kind = kind if kind in _VALID_INST_KINDS else "other"
    inst = Institution(
        slug=slug,
        name=name,
        normalized_name=norm,
        kind=safe_kind,
        country_code="NG",
        region_id=region_id,
        active=True,
    )
    session.add(inst)
    session.flush()
    return inst


def _resolve_party_institution(session: Session, party_raw: str) -> Institution | None:
    p_slug = slugify(party_raw)
    mapped_slug = _PARTY_ABBREVIATIONS.get(p_slug, p_slug)
    inst = session.exec(select(Institution).where(Institution.slug == mapped_slug)).first()
    if inst is not None:
        return inst
    norm = normalize_name(party_raw)
    if norm:
        inst = session.exec(
            select(Institution).where(Institution.kind == "political_party", Institution.normalized_name == norm)
        ).first()
    return inst


def _default_institution_for_row(
    session: Session,
    *,
    state_obj: AdminRegion | None,
    lga_obj: AdminRegion | None,
    branch: str,
) -> Institution:
    if lga_obj is not None:
        council_slug = f"{lga_obj.slug}-lga-council"
        existing = session.exec(select(Institution).where(Institution.slug == council_slug)).first()
        if existing is not None:
            return existing
        return _get_or_create_institution(
            session,
            f"{lga_obj.name} Local Government Council",
            kind="local_government",
            region_id=lga_obj.id,
        )
    if state_obj is not None:
        gov_slug = f"{state_obj.slug}-state-government"
        existing = session.exec(select(Institution).where(Institution.slug == gov_slug)).first()
        if existing is not None:
            return existing
        return _get_or_create_institution(
            session,
            f"{state_obj.name} State Government",
            kind="state_government",
            region_id=state_obj.id,
        )
    return _get_or_create_institution(
        session,
        "Federal Government of Nigeria",
        kind=_BRANCH_TO_INST_KIND.get(branch, "ministry"),
    )


def import_officials_csv(
    session: Session,
    csv_text: str,
    *,
    default_source_name: str = "Official Roster",
    default_source_url: str = "",
) -> dict[str, Any]:
    """Import source-attributed officials, positions, education, and party affiliations from CSV text."""
    text = (csv_text or "").lstrip("\ufeff")
    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames:
        return {"created_officials": 0, "updated_officials": 0, "positions_added": 0, "errors": []}

    reader.fieldnames = [(h or "").strip().lower() for h in reader.fieldnames]
    regions = list(session.exec(select(AdminRegion)))

    created_officials = 0
    updated_officials = 0
    positions_added = 0
    errors: list[str] = []

    for row_num, raw_row in enumerate(reader, start=2):
        row = {k: (v or "").strip() for k, v in raw_row.items() if k}
        if not any(row.values()):
            continue
        raw_name = row.get("name", "")
        source_url = row.get("source_url", "") or (default_source_url or "").strip()
        source_name = row.get("source_name", "") or (default_source_name or "Official Roster").strip()

        if not raw_name:
            errors.append(f"Row {row_num}: missing required 'name'.")
            continue
        if not source_url:
            errors.append(f"Row {row_num} ({raw_name}): missing required 'source_url'.")
            continue

        clean_name, honorifics = strip_honorifics(raw_name)
        norm_name = normalize_name(raw_name)
        if not norm_name:
            errors.append(f"Row {row_num}: could not normalize name {raw_name!r}.")
            continue

        state_obj, lga_obj = _resolve_regions(regions, row.get("state", ""), row.get("lga", ""))
        birth_year = _parse_int(row.get("birth_year"))
        bar_call_year = _parse_int(row.get("bar_call_year"))
        party_raw = row.get("party", "")
        party_slug = slugify(party_raw) if party_raw else None
        honorifics_str = ", ".join(honorifics) if honorifics else None

        official = session.exec(select(Official).where(Official.normalized_name == norm_name)).first()
        if official is not None and official.publication_status == "merged" and official.merged_into_id:
            target = session.get(Official, official.merged_into_id)
            if target is not None:
                official = target

        if official is None:
            base_slug = official_slug(raw_name)
            slug = base_slug
            idx = 2
            while session.exec(select(Official.id).where(Official.slug == slug)).first() is not None:
                slug = f"{base_slug}-{idx}"
                idx += 1
            official = Official(
                slug=slug,
                name=clean_name or raw_name,
                normalized_name=norm_name,
                honorifics=honorifics_str,
                birth_year=birth_year,
                state_region_id=state_obj.id if state_obj else None,
                lga_region_id=lga_obj.id if lga_obj else None,
                party_slug=party_slug,
                bar_call_year=bar_call_year,
                publication_status="verified",
                active=True,
            )
            session.add(official)
            session.flush()
            created_officials += 1
        else:
            if honorifics_str and not official.honorifics:
                official.honorifics = honorifics_str
            if birth_year is not None and official.birth_year is None:
                official.birth_year = birth_year
            if bar_call_year is not None and official.bar_call_year is None:
                official.bar_call_year = bar_call_year
            if state_obj is not None and official.state_region_id is None:
                official.state_region_id = state_obj.id
            if lga_obj is not None and official.lga_region_id is None:
                official.lga_region_id = lga_obj.id
            if party_slug and not official.party_slug:
                official.party_slug = party_slug
            official.publication_status = "verified"
            official.updated_at = utcnow()
            session.add(official)
            session.flush()
            updated_officials += 1

        if official.id is None:
            continue

        started_on = _parse_date(row.get("started_on"))
        ended_on = _parse_date(row.get("ended_on"))
        title = row.get("title", "")
        inst_name = row.get("institution", "")
        raw_branch = row.get("branch", "").lower()
        branch = raw_branch if raw_branch in _VALID_BRANCHES else "executive"
        raw_mandate = row.get("mandate_kind", "").lower()
        mandate_kind = raw_mandate if raw_mandate in _VALID_MANDATES else "appointed"

        if title:
            if inst_name:
                inst = _get_or_create_institution(
                    session,
                    inst_name,
                    kind=_infer_institution_kind(inst_name, branch),
                    region_id=lga_obj.id if lga_obj else (state_obj.id if state_obj else None),
                )
            else:
                inst = _default_institution_for_row(
                    session,
                    state_obj=state_obj,
                    lga_obj=lga_obj,
                    branch=branch,
                )

            if inst.id is not None:
                temporal_status = "former" if ended_on is not None else "current"
                temporal_basis = "source"
                existing_pos = session.exec(
                    select(Position).where(
                        Position.official_id == official.id,
                        Position.institution_id == inst.id,
                        Position.title == title,
                    )
                ).first()
                if existing_pos is None:
                    session.add(
                        Position(
                            official_id=official.id,
                            institution_id=inst.id,
                            title=title,
                            branch=branch,
                            mandate_kind=mandate_kind,
                            started_on=started_on,
                            ended_on=ended_on,
                            temporal_status=temporal_status,
                            temporal_basis=temporal_basis,
                            source_name=source_name,
                            source_url=source_url,
                            last_confirmed_at=utcnow(),
                        )
                    )
                    positions_added += 1
                else:
                    existing_pos.branch = branch
                    existing_pos.mandate_kind = mandate_kind
                    if started_on is not None:
                        existing_pos.started_on = started_on
                    if ended_on is not None:
                        existing_pos.ended_on = ended_on
                    existing_pos.temporal_status = temporal_status
                    existing_pos.temporal_basis = temporal_basis
                    existing_pos.source_name = source_name
                    existing_pos.source_url = source_url
                    existing_pos.last_confirmed_at = utcnow()
                    session.add(existing_pos)

        school_name = row.get("school", "")
        if school_name:
            school_kind = _infer_institution_kind(school_name)
            if school_kind not in ("school", "university", "law_school", "military_academy"):
                school_kind = "school"
            school_inst = _get_or_create_institution(session, school_name, kind=school_kind)
            if school_inst.id is not None:
                existing_edu = session.exec(
                    select(EducationRecord).where(
                        EducationRecord.official_id == official.id,
                        EducationRecord.institution_id == school_inst.id,
                    )
                ).first()
                if existing_edu is None:
                    session.add(
                        EducationRecord(
                            official_id=official.id,
                            institution_id=school_inst.id,
                            source_name=source_name,
                            source_url=source_url,
                        )
                    )

        if party_slug:
            existing_party = session.exec(
                select(PartyMembership).where(
                    PartyMembership.official_id == official.id,
                    PartyMembership.party_slug == party_slug,
                )
            ).first()
            if existing_party is None:
                party_inst = _resolve_party_institution(session, party_raw)
                session.add(
                    PartyMembership(
                        official_id=official.id,
                        party_slug=party_slug,
                        party_institution_id=party_inst.id if party_inst else None,
                        started_on=started_on,
                        ended_on=ended_on,
                        source_name=source_name,
                        source_url=source_url,
                    )
                )

    session.commit()
    return {
        "created_officials": created_officials,
        "updated_officials": updated_officials,
        "positions_added": positions_added,
        "errors": errors,
    }
