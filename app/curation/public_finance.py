"""Deterministic, idempotent open-data CSV importers for public finance and elections."""
from __future__ import annotations

import csv
import io
import logging
import math
import re
from datetime import date
from typing import Any

from sqlmodel import Session, select

from app.models import (
    BUDGET_STAGES,
    ELECTION_KINDS,
    INSTITUTION_KINDS,
    PROJECT_STATUSES,
    AdminRegion,
    BudgetAllocation,
    ElectionResult,
    GovernmentProject,
    Institution,
    OfficeSeat,
    Official,
    Position,
    ProcurementAward,
    utcnow,
)
from app.people.normalize import fold_ascii, normalize_name, slugify

log = logging.getLogger("curation.public_finance")

_VALID_INST_KINDS = frozenset(INSTITUTION_KINDS)
_VALID_BUDGET_STAGES = frozenset(BUDGET_STAGES)
_VALID_PROJECT_STATUSES = frozenset(PROJECT_STATUSES)
_VALID_ELECTION_KINDS = frozenset(ELECTION_KINDS)

_NGN_AMOUNT_RE = re.compile(
    r"([+-]?(?:\d+(?:\.\d*)?|\.\d+))\s*(billion|bn|b|million|mn|m|thousand|k)?",
    re.IGNORECASE,
)
_BOOL_TRUE_VALUES = frozenset({"true", "1", "yes", "y", "won", "disputed"})


def _empty_stats() -> dict[str, Any]:
    return {
        "rows_processed": 0,
        "created": 0,
        "updated": 0,
        "skipped": 0,
        "errors": [],
    }


def _build_csv_reader(csv_text: str) -> csv.DictReader[str] | None:
    """Create a DictReader with BOM stripped and case-insensitive trimmed headers."""
    text = (csv_text or "").lstrip("\ufeff")
    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames:
        return None
    reader.fieldnames = [re.sub(r"[\s\-]+", "_", (h or "").strip().lower()) for h in reader.fieldnames]
    return reader


def _clean_row(raw_row: dict[str | None, str | None]) -> dict[str, str]:
    return {k: (v or "").strip() for k, v in raw_row.items() if k}


def _row_source(row: dict[str, str], default_name: str, default_url: str) -> tuple[str, str | None]:
    src_name = row.get("source_name") or default_name
    src_url = row.get("source_url") or default_url or None
    return src_name, src_url


def _eq_nullable(column: Any, value: Any) -> Any:
    return column.is_(None) if value is None else column == value


def _strip_suffix(text: str, suffixes: tuple[str, ...]) -> str:
    lowered = text.casefold()
    for suffix in suffixes:
        if lowered.endswith(suffix):
            return text[: len(text) - len(suffix)].strip()
    return text


def _parse_ngn(value: str | None) -> float | None:
    """Parse Nigerian Naira amounts including ₦/NGN/N prefixes and B/M/K suffixes."""
    if value is None:
        return None
    text = value.strip()
    if not text:
        return None
    text = text.replace("₦", "").replace(",", "")
    text = re.sub(r"\bngn\b", "", text, flags=re.IGNORECASE).strip()
    text = re.sub(r"^(?:ngn|n)\s*(?=[+-]?(?:\d|\.\d))", "", text, flags=re.IGNORECASE).strip()
    match = _NGN_AMOUNT_RE.fullmatch(text)
    if not match:
        return None
    num = float(match.group(1))
    if not math.isfinite(num):
        return None
    suffix = (match.group(2) or "").lower()
    multiplier = 1.0
    if suffix in {"b", "bn", "billion"}:
        multiplier = 1e9
    elif suffix in {"m", "mn", "million"}:
        multiplier = 1e6
    elif suffix in {"k", "thousand"}:
        multiplier = 1e3
    result = num * multiplier
    return result if math.isfinite(result) else None


def _parse_int(value: str | None) -> int | None:
    """Parse an integer after stripping commas and whitespace."""
    if value is None:
        return None
    text = value.replace(",", "").strip()
    if not text:
        return None
    try:
        return int(text)
    except ValueError:
        return None


def _parse_float(value: str | None) -> float | None:
    """Parse a float after stripping %, commas, and whitespace."""
    if value is None:
        return None
    text = value.replace("%", "").replace(",", "").strip()
    if not text:
        return None
    try:
        val = float(text)
    except ValueError:
        return None
    return val if math.isfinite(val) else None


def _parse_bool(value: str | None) -> bool:
    """Parse truthy electoral/civic boolean flags."""
    return (value or "").strip().lower() in _BOOL_TRUE_VALUES


def _parse_date(value: str | None) -> date | None:
    """Parse ISO YYYY-MM-DD, DD/MM/YYYY, or YYYY date strings."""
    if value is None:
        return None
    text = value.strip()
    if not text:
        return None
    if re.fullmatch(r"\d{4}", text):
        try:
            return date(int(text), 1, 1)
        except ValueError:
            return None
    iso_match = re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})(?:[T\s].*)?", text)
    if iso_match:
        try:
            return date(int(iso_match.group(1)), int(iso_match.group(2)), int(iso_match.group(3)))
        except ValueError:
            return None
    dmy_match = re.fullmatch(r"(\d{1,2})/(\d{1,2})/(\d{4})", text)
    if dmy_match:
        try:
            return date(int(dmy_match.group(3)), int(dmy_match.group(2)), int(dmy_match.group(1)))
        except ValueError:
            return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def _resolve_region(session: Session, state: str, lga: str) -> AdminRegion | None:
    """Resolve an AdminRegion, preferring LGA under matched state and falling back to state."""
    state_raw = (state or "").strip()
    lga_raw = (lga or "").strip()
    if not state_raw and not lga_raw:
        return None

    regions = list(session.exec(select(AdminRegion)))
    states = [r for r in regions if r.kind == "state"]
    lgas = [r for r in regions if r.kind == "lga"]

    state_obj: AdminRegion | None = None
    if state_raw:
        state_candidates = [state_raw, _strip_suffix(state_raw, (" state",))]
        if state_raw.casefold() in {"abuja", "federal capital territory", "fct abuja"}:
            state_candidates.append("fct")
        for cand in state_candidates:
            c_fold = cand.casefold()
            c_slug = slugify(cand).casefold()
            state_obj = next(
                (
                    s
                    for s in states
                    if s.slug.casefold() == c_slug
                    or s.name.casefold() == c_fold
                    or (s.code is not None and s.code.casefold() == c_fold)
                ),
                None,
            )
            if state_obj is not None:
                break

    if lga_raw:
        lga_clean = _strip_suffix(
            lga_raw,
            (" local government area", " local government", " area council", " lga"),
        )
        lga_candidates = [lga_raw, lga_clean] if lga_clean != lga_raw else [lga_raw]
        if state_obj is not None:
            pool = [r for r in lgas if r.parent_id == state_obj.id]
            for cand in lga_candidates:
                c_fold = cand.casefold()
                c_slug = slugify(cand).casefold()
                prefixed_slug = f"{state_obj.slug.casefold()}-{c_slug}"
                lga_obj = next(
                    (
                        r
                        for r in pool
                        if r.name.casefold() == c_fold
                        or r.slug.casefold() == c_slug
                        or r.slug.casefold() == prefixed_slug
                    ),
                    None,
                )
                if lga_obj is not None:
                    return lga_obj
        else:
            for cand in lga_candidates:
                c_fold = cand.casefold()
                c_slug = slugify(cand).casefold()
                matches = [
                    r
                    for r in lgas
                    if r.name.casefold() == c_fold or r.slug.casefold() == c_slug
                ]
                if len(matches) == 1:
                    return matches[0]

    return state_obj


def _resolve_institution(
    session: Session,
    name: str,
    *,
    default_kind: str = "agency",
) -> Institution | None:
    """Resolve an existing Institution by slug or normalized_name, or create it cleanly."""
    clean_name = (name or "").strip()
    if not clean_name:
        return None

    base_slug = slugify(clean_name)
    norm = normalize_name(clean_name) or base_slug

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

    kind = default_kind if default_kind in _VALID_INST_KINDS else "agency"
    inst = Institution(
        slug=slug,
        name=clean_name,
        normalized_name=norm,
        kind=kind,
        country_code="NG",
        active=True,
    )
    session.add(inst)
    session.flush()
    return inst


def _resolve_contractor_institution(
    session: Session,
    contractor_name: str,
    contractor_rc_number: str | None,
) -> Institution | None:
    """Resolve or create a company Institution by RC registration number or normalized name."""
    clean_name = (contractor_name or "").strip()
    if not clean_name:
        return None

    clean_rc = (contractor_rc_number or "").strip() or None
    base_slug = slugify(clean_name)
    norm = normalize_name(clean_name) or base_slug

    inst: Institution | None = None
    if clean_rc is not None:
        inst = session.exec(
            select(Institution).where(Institution.registration_number == clean_rc)
        ).first()
    if inst is None:
        inst = session.exec(
            select(Institution).where(Institution.normalized_name == norm)
        ).first()

    if inst is not None:
        if clean_rc is not None and not inst.registration_number:
            inst.registration_number = clean_rc
            session.add(inst)
            session.flush()
        return inst

    slug = base_slug
    idx = 2
    while session.exec(select(Institution.id).where(Institution.slug == slug)).first() is not None:
        slug = f"{base_slug}-{idx}"
        idx += 1

    inst = Institution(
        slug=slug,
        name=clean_name,
        normalized_name=norm,
        kind="company",
        registration_number=clean_rc,
        country_code="NG",
        active=True,
    )
    session.add(inst)
    session.flush()
    return inst


def _resolve_project_by_slug(session: Session, raw_slug: str) -> GovernmentProject | None:
    clean_slug = (raw_slug or "").strip()
    if not clean_slug:
        return None
    project = session.exec(
        select(GovernmentProject).where(GovernmentProject.slug == clean_slug)
    ).first()
    if project is None:
        folded = slugify(clean_slug)
        if folded and folded != clean_slug:
            project = session.exec(
                select(GovernmentProject).where(GovernmentProject.slug == folded)
            ).first()
    return project


def _resolve_budget_by_code(
    session: Session,
    budget_code: str,
    *,
    fiscal_year: int | None = None,
) -> BudgetAllocation | None:
    clean_code = (budget_code or "").strip()
    if not clean_code:
        return None
    candidates = list(
        session.exec(select(BudgetAllocation).where(BudgetAllocation.budget_code == clean_code))
    )
    if not candidates:
        return None
    if fiscal_year is not None:
        year_matches = [b for b in candidates if b.fiscal_year == fiscal_year]
        if year_matches:
            candidates = year_matches
    stage_priority = {"revised": 0, "approved": 1, "proposed": 2}
    candidates.sort(key=lambda b: (stage_priority.get(b.stage, 9), -(b.fiscal_year or 0), b.id or 0))
    return candidates[0]


def _region_lga_and_state_ids(
    session: Session,
    region: AdminRegion | None,
    seat: OfficeSeat | None,
) -> tuple[int | None, int | None]:
    target_region = region
    if target_region is None and seat is not None and seat.region_id is not None:
        target_region = session.get(AdminRegion, seat.region_id)
    if target_region is None:
        return None, None
    if target_region.kind == "lga":
        return target_region.id, target_region.parent_id
    if target_region.kind == "state":
        return None, target_region.id
    return None, None


def _match_verified_official(
    session: Session,
    full_name: str,
    *,
    region: AdminRegion | None = None,
    seat: OfficeSeat | None = None,
) -> Official | None:
    """Match an active verified Official without ever conflating homonyms."""
    norm = normalize_name(full_name)
    if not norm:
        return None

    candidates = list(
        session.exec(
            select(Official).where(
                Official.normalized_name == norm,
                Official.active == True,  # noqa: E712
                Official.publication_status == "verified",
                Official.merged_into_id.is_(None),
            )
        )
    )
    if not candidates:
        return None
    if len(candidates) == 1:
        return candidates[0]

    pool = candidates

    if seat is not None and seat.id is not None:
        seat_matches: list[Official] = []
        for cand in pool:
            positions = list(session.exec(select(Position).where(Position.official_id == cand.id)))
            if any(p.seat_id == seat.id or (p.seat_slug and p.seat_slug == seat.slug) for p in positions):
                seat_matches.append(cand)
        if len(seat_matches) == 1:
            return seat_matches[0]
        if seat_matches:
            pool = seat_matches

    target_lga_id, target_state_id = _region_lga_and_state_ids(session, region, seat)

    if target_lga_id is not None:
        lga_matches = [c for c in pool if c.lga_region_id == target_lga_id]
        if len(lga_matches) == 1:
            return lga_matches[0]
        if lga_matches:
            pool = lga_matches

    if target_state_id is not None:
        state_matches = [c for c in pool if c.state_region_id == target_state_id]
        if len(state_matches) == 1:
            return state_matches[0]

    return None


def _resolve_election_seat(
    session: Session,
    *,
    seat_slug_raw: str,
    election_kind: str,
    region: AdminRegion | None,
) -> OfficeSeat | None:
    if seat_slug_raw:
        clean_slug = slugify(seat_slug_raw)
        seat = session.exec(select(OfficeSeat).where(OfficeSeat.slug == clean_slug)).first()
        if seat is not None:
            return seat

    if region is None:
        return None

    if election_kind == "gubernatorial":
        state_slug: str | None = None
        if region.kind == "state":
            state_slug = region.slug
        elif region.kind == "lga" and region.parent_id is not None:
            parent_state = session.get(AdminRegion, region.parent_id)
            if parent_state is not None:
                state_slug = parent_state.slug
        if state_slug:
            return session.exec(select(OfficeSeat).where(OfficeSeat.slug == f"governor-{state_slug}")).first()

    if election_kind == "lga_chairmanship" and region.kind == "lga":
        return session.exec(select(OfficeSeat).where(OfficeSeat.slug == f"chairman-{region.slug}")).first()

    return None


def ingest_budgets_csv(
    session: Session,
    csv_text: str,
    *,
    source_name: str = "Budget Office of the Federation",
    source_url: str = "",
) -> dict[str, Any]:
    """Ingest public budget allocation, release, and expenditure records from CSV."""
    reader = _build_csv_reader(csv_text)
    if reader is None:
        return _empty_stats()

    stats = _empty_stats()
    errors: list[str] = stats["errors"]

    for row_num, raw_row in enumerate(reader, start=2):
        row = _clean_row(raw_row)
        if not any(row.values()):
            continue

        stats["rows_processed"] += 1
        fiscal_year = _parse_int(row.get("fiscal_year"))
        title = row.get("title", "")
        if fiscal_year is None or not title:
            errors.append(f"Row {row_num}: missing valid 'fiscal_year' or 'title'.")
            stats["skipped"] += 1
            continue

        raw_stage = re.sub(r"[\s\-]+", "_", (row.get("stage") or "").strip().lower())
        if not raw_stage:
            stage = "approved"
        elif raw_stage in _VALID_BUDGET_STAGES:
            stage = raw_stage
        else:
            errors.append(
                f"Row {row_num}: invalid budget 'stage' {row.get('stage')!r}; expected one of {BUDGET_STAGES}."
            )
            stats["skipped"] += 1
            continue

        region = _resolve_region(session, row.get("state", ""), row.get("lga", ""))
        institution = _resolve_institution(session, row.get("institution", ""))
        project = _resolve_project_by_slug(session, row.get("project_slug", ""))
        institution_id = institution.id if institution is not None else None
        region_id = region.id if region is not None else None
        project_id = project.id if project is not None else None

        sector = row.get("sector") or "general"
        budget_code = row.get("budget_code") or None
        allocated_val = _parse_ngn(row.get("allocated_ngn"))
        allocated_ngn = allocated_val if allocated_val is not None else 0.0
        released_ngn = _parse_ngn(row.get("released_ngn"))
        expended_ngn = _parse_ngn(row.get("expended_ngn"))
        row_source_name, row_source_url = _row_source(row, source_name, source_url)

        stmt = select(BudgetAllocation).where(
            BudgetAllocation.fiscal_year == fiscal_year,
            BudgetAllocation.stage == stage,
            _eq_nullable(BudgetAllocation.institution_id, institution_id),
            _eq_nullable(BudgetAllocation.region_id, region_id),
        )
        if budget_code is not None:
            stmt = stmt.where(BudgetAllocation.budget_code == budget_code)
        else:
            stmt = stmt.where(BudgetAllocation.budget_code.is_(None), BudgetAllocation.title == title)

        existing = session.exec(stmt).first()
        if existing is not None:
            existing.title = title
            existing.stage = stage
            existing.sector = sector
            existing.budget_code = budget_code
            if "project_slug" in row:
                existing.project_id = project_id
            existing.allocated_ngn = allocated_ngn
            existing.released_ngn = released_ngn
            existing.expended_ngn = expended_ngn
            existing.source_name = row_source_name
            existing.source_url = row_source_url
            session.add(existing)
            stats["updated"] += 1
        else:
            record = BudgetAllocation(
                fiscal_year=fiscal_year,
                stage=stage,
                institution_id=institution_id,
                region_id=region_id,
                project_id=project_id,
                sector=sector,
                budget_code=budget_code,
                title=title,
                allocated_ngn=allocated_ngn,
                released_ngn=released_ngn,
                expended_ngn=expended_ngn,
                source_name=row_source_name,
                source_url=row_source_url,
            )
            session.add(record)
            session.flush()
            stats["created"] += 1

    session.commit()
    return stats


def ingest_procurement_csv(
    session: Session,
    csv_text: str,
    *,
    source_name: str = "Bureau of Public Procurement",
    source_url: str = "",
) -> dict[str, Any]:
    """Ingest public procurement award records from CSV."""
    reader = _build_csv_reader(csv_text)
    if reader is None:
        return _empty_stats()

    stats = _empty_stats()
    errors: list[str] = stats["errors"]

    for row_num, raw_row in enumerate(reader, start=2):
        row = _clean_row(raw_row)
        if not any(row.values()):
            continue

        stats["rows_processed"] += 1
        title = row.get("title", "")
        contractor_name = row.get("contractor_name", "")
        if not title or not contractor_name:
            errors.append(f"Row {row_num}: missing required 'title' or 'contractor_name'.")
            stats["skipped"] += 1
            continue

        reference_code = row.get("reference_code") or None
        contractor_rc_number = row.get("contractor_rc_number") or None
        raw_currency = (row.get("currency") or "").strip().upper()
        currency = raw_currency[:8] if raw_currency else "NGN"
        fx_parsed = _parse_float(row.get("fx_rate_to_ngn"))
        fx_rate_to_ngn = fx_parsed if (fx_parsed is not None and fx_parsed > 0) else None
        amount_val = _parse_ngn(row.get("amount_ngn"))
        if amount_val is None:
            orig_val = _parse_ngn(row.get("amount") or row.get("amount_original"))
            if orig_val is not None:
                if currency != "NGN" and fx_rate_to_ngn is not None:
                    amount_val = round(orig_val * fx_rate_to_ngn, 2)
                elif currency == "NGN":
                    amount_val = orig_val
        amount_ngn = amount_val if amount_val is not None else 0.0
        award_date = _parse_date(row.get("award_date"))
        procurement_method = row.get("procurement_method") or "open_competitive"
        status = row.get("status") or "awarded"
        row_source_name, row_source_url = _row_source(row, source_name, source_url)

        region = _resolve_region(session, row.get("state", ""), row.get("lga", ""))
        institution = _resolve_institution(session, row.get("institution", ""))
        contractor_inst = _resolve_contractor_institution(
            session,
            contractor_name,
            contractor_rc_number,
        )
        project = _resolve_project_by_slug(session, row.get("project_slug", ""))
        budget_alloc = _resolve_budget_by_code(
            session,
            row.get("budget_code", ""),
            fiscal_year=award_date.year if award_date is not None else None,
        )
        approving_official = _match_verified_official(
            session,
            row.get("approving_official", ""),
            region=region,
        )

        institution_id = institution.id if institution is not None else None
        contractor_institution_id = contractor_inst.id if contractor_inst is not None else None
        project_id = project.id if project is not None else None
        budget_allocation_id = budget_alloc.id if budget_alloc is not None else None
        region_id = region.id if region is not None else None
        approving_official_id = approving_official.id if approving_official is not None else None

        if reference_code is not None:
            stmt = select(ProcurementAward).where(
                ProcurementAward.reference_code == reference_code,
                ProcurementAward.contractor_name == contractor_name,
                _eq_nullable(ProcurementAward.award_date, award_date),
            )
        else:
            stmt = select(ProcurementAward).where(
                ProcurementAward.reference_code.is_(None),
                ProcurementAward.title == title,
                ProcurementAward.contractor_name == contractor_name,
                _eq_nullable(ProcurementAward.award_date, award_date),
            )

        existing = session.exec(stmt).first()
        if existing is not None:
            existing.title = title
            existing.institution_id = institution_id
            existing.contractor_institution_id = contractor_institution_id
            if "project_slug" in row:
                existing.project_id = project_id
            if "budget_code" in row:
                existing.budget_allocation_id = budget_allocation_id
            existing.region_id = region_id
            existing.approving_official_id = approving_official_id
            existing.contractor_rc_number = contractor_rc_number
            existing.currency = currency
            existing.fx_rate_to_ngn = fx_rate_to_ngn
            existing.amount_ngn = amount_ngn
            existing.procurement_method = procurement_method
            existing.status = status
            existing.source_name = row_source_name
            existing.source_url = row_source_url
            session.add(existing)
            stats["updated"] += 1
        else:
            record = ProcurementAward(
                reference_code=reference_code,
                title=title,
                institution_id=institution_id,
                contractor_institution_id=contractor_institution_id,
                budget_allocation_id=budget_allocation_id,
                project_id=project_id,
                region_id=region_id,
                approving_official_id=approving_official_id,
                contractor_name=contractor_name,
                contractor_rc_number=contractor_rc_number,
                currency=currency,
                fx_rate_to_ngn=fx_rate_to_ngn,
                amount_ngn=amount_ngn,
                award_date=award_date,
                procurement_method=procurement_method,
                status=status,
                source_name=row_source_name,
                source_url=row_source_url,
            )
            session.add(record)
            session.flush()
            stats["created"] += 1

    session.commit()
    return stats


def ingest_projects_csv(
    session: Session,
    csv_text: str,
    *,
    source_name: str = "Tracka / Public Project Registry",
    source_url: str = "",
) -> dict[str, Any]:
    """Ingest public infrastructure and development projects from CSV."""
    reader = _build_csv_reader(csv_text)
    if reader is None:
        return _empty_stats()

    stats = _empty_stats()
    errors: list[str] = stats["errors"]

    for row_num, raw_row in enumerate(reader, start=2):
        row = _clean_row(raw_row)
        if not any(row.values()):
            continue

        stats["rows_processed"] += 1
        title = row.get("title", "")
        if not title:
            errors.append(f"Row {row_num}: missing required 'title'.")
            stats["skipped"] += 1
            continue

        state_raw = row.get("state", "")
        lga_raw = row.get("lga", "")
        region = _resolve_region(session, state_raw, lga_raw)
        institution = _resolve_institution(session, row.get("institution", ""))
        fiscal_year = _parse_int(row.get("fiscal_year"))

        raw_slug = row.get("slug", "")
        if raw_slug:
            proj_slug = slugify(raw_slug)
        else:
            slug_parts = [title]
            if region is not None:
                slug_parts.append(region.slug)
            elif state_raw:
                slug_parts.append(state_raw)
            if fiscal_year is not None:
                slug_parts.append(str(fiscal_year))
            proj_slug = slugify("-".join(slug_parts))

        raw_status = re.sub(r"[\s\-]+", "_", row.get("status", "").lower())
        if not raw_status:
            status = "announced"
        elif raw_status in _VALID_PROJECT_STATUSES:
            status = raw_status
        else:
            log.warning("Row %d (%s): unrecognized project status %r, defaulting to 'announced'", row_num, proj_slug, raw_status)
            status = "announced"

        pct_raw = _parse_float(row.get("completion_pct"))
        completion_pct = max(0, min(100, int(round(pct_raw)))) if pct_raw is not None else 0

        sector = row.get("sector") or "infrastructure"
        budgeted_val = _parse_ngn(row.get("budgeted_ngn"))
        budgeted_ngn = budgeted_val if budgeted_val is not None else 0.0
        disbursed_ngn = _parse_ngn(row.get("disbursed_ngn"))
        announced_on = _parse_date(row.get("announced_on"))
        expected_completion_on = _parse_date(row.get("expected_completion_on"))
        contractor_name = row.get("contractor_name") or None
        summary = row.get("summary") or None
        row_source_name, row_source_url = _row_source(row, source_name, source_url)

        overseeing_official = _match_verified_official(
            session,
            row.get("overseeing_official", ""),
            region=region,
        )

        institution_id = institution.id if institution is not None else None
        region_id = region.id if region is not None else None
        overseeing_official_id = overseeing_official.id if overseeing_official is not None else None
        verified_at = utcnow()

        existing = session.exec(select(GovernmentProject).where(GovernmentProject.slug == proj_slug)).first()
        if existing is not None:
            existing.title = title
            existing.sector = sector
            existing.institution_id = institution_id
            existing.region_id = region_id
            existing.overseeing_official_id = overseeing_official_id
            existing.fiscal_year = fiscal_year
            existing.budgeted_ngn = budgeted_ngn
            existing.disbursed_ngn = disbursed_ngn
            existing.completion_pct = completion_pct
            existing.status = status
            existing.announced_on = announced_on
            existing.expected_completion_on = expected_completion_on
            existing.contractor_name = contractor_name
            existing.summary = summary
            existing.source_name = row_source_name
            existing.source_url = row_source_url
            existing.last_verified_at = verified_at
            session.add(existing)
            stats["updated"] += 1
        else:
            record = GovernmentProject(
                slug=proj_slug,
                title=title,
                sector=sector,
                institution_id=institution_id,
                region_id=region_id,
                overseeing_official_id=overseeing_official_id,
                fiscal_year=fiscal_year,
                budgeted_ngn=budgeted_ngn,
                disbursed_ngn=disbursed_ngn,
                completion_pct=completion_pct,
                status=status,
                announced_on=announced_on,
                expected_completion_on=expected_completion_on,
                contractor_name=contractor_name,
                summary=summary,
                source_name=row_source_name,
                source_url=row_source_url,
                last_verified_at=verified_at,
            )
            session.add(record)
            session.flush()
            stats["created"] += 1

    session.commit()
    return stats


def ingest_election_results_csv(
    session: Session,
    csv_text: str,
    *,
    source_name: str = "INEC Election Results",
    source_url: str = "",
) -> dict[str, Any]:
    """Ingest INEC electoral results linked to seats, regions, and verified officials."""
    reader = _build_csv_reader(csv_text)
    if reader is None:
        return _empty_stats()

    stats = _empty_stats()
    errors: list[str] = stats["errors"]

    for row_num, raw_row in enumerate(reader, start=2):
        row = _clean_row(raw_row)
        if not any(row.values()):
            continue

        stats["rows_processed"] += 1
        election_year = _parse_int(row.get("election_year"))
        candidate_name = row.get("candidate_name", "")
        state_raw = row.get("state", "")
        lga_raw = row.get("lga", "")
        constituency = row.get("constituency") or lga_raw or state_raw

        if election_year is None or not candidate_name or not constituency:
            errors.append(f"Row {row_num}: missing required 'election_year', 'candidate_name', or 'constituency'.")
            stats["skipped"] += 1
            continue

        raw_kind = re.sub(r"[\s\-]+", "_", row.get("election_kind", "").lower())
        if raw_kind in _VALID_ELECTION_KINDS:
            election_kind = raw_kind
        else:
            if raw_kind:
                log.warning("Row %d (%s): unrecognized election_kind %r, defaulting to 'gubernatorial'", row_num, candidate_name, raw_kind)
            election_kind = "gubernatorial"

        party_raw = row.get("party", "")
        if party_raw and re.search(r"[a-z0-9]", fold_ascii(party_raw).lower()):
            party_slug = slugify(party_raw)
        else:
            party_slug = "independent"

        region = _resolve_region(session, state_raw, lga_raw)
        seat = _resolve_election_seat(
            session,
            seat_slug_raw=row.get("seat_slug", ""),
            election_kind=election_kind,
            region=region,
        )
        official = _match_verified_official(session, candidate_name, region=region, seat=seat)

        election_date = _parse_date(row.get("election_date"))
        votes_val = _parse_int(row.get("votes"))
        votes = votes_val if votes_val is not None else 0
        vote_share_pct = _parse_float(row.get("vote_share_pct"))
        is_winner = _parse_bool(row.get("is_winner"))
        turnout_pct = _parse_float(row.get("turnout_pct"))
        disputed = _parse_bool(row.get("disputed"))
        row_source_name, row_source_url = _row_source(row, source_name, source_url)

        seat_id = seat.id if seat is not None else None
        region_id = region.id if region is not None else None
        official_id = official.id if official is not None else None

        existing = session.exec(
            select(ElectionResult).where(
                ElectionResult.election_year == election_year,
                ElectionResult.election_kind == election_kind,
                ElectionResult.constituency == constituency,
                ElectionResult.candidate_name == candidate_name,
                ElectionResult.party_slug == party_slug,
            )
        ).first()

        if existing is not None:
            existing.election_date = election_date
            existing.seat_id = seat_id
            existing.region_id = region_id
            existing.official_id = official_id
            existing.votes = votes
            existing.vote_share_pct = vote_share_pct
            existing.is_winner = is_winner
            existing.turnout_pct = turnout_pct
            existing.disputed = disputed
            existing.source_name = row_source_name
            existing.source_url = row_source_url
            session.add(existing)
            stats["updated"] += 1
        else:
            record = ElectionResult(
                election_year=election_year,
                election_date=election_date,
                election_kind=election_kind,
                constituency=constituency,
                seat_id=seat_id,
                region_id=region_id,
                official_id=official_id,
                candidate_name=candidate_name,
                party_slug=party_slug,
                votes=votes,
                vote_share_pct=vote_share_pct,
                is_winner=is_winner,
                turnout_pct=turnout_pct,
                disputed=disputed,
                source_name=row_source_name,
                source_url=row_source_url,
            )
            session.add(record)
            session.flush()
            stats["created"] += 1

    session.commit()
    return stats
