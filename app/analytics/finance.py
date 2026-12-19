"""Public finance, procurement, project delivery, electoral history, and regional intelligence analytics."""
from __future__ import annotations

from collections import defaultdict, deque
from collections.abc import Iterable
from datetime import date, datetime, timezone
from typing import Any

from sqlmodel import Session, select

from app.models import (
    BUDGET_STAGES,
    PROJECT_STATUSES,
    ActivityEvent,
    AdminRegion,
    BudgetAllocation,
    ElectionResult,
    GovernmentProject,
    Institution,
    OfficeMove,
    OfficeSeat,
    Official,
    Position,
    ProcurementAward,
    ProjectFinancialItem,
    ProjectOrganizationRole,
)
from app.people.normalize import normalize_name
from app.projects.registry import aggregate_financials_deduplicated

_FINANCE_LIMITATIONS: list[str] = [
    (
        "Budget allocations, procurement awards, and project disbursements reflect published public records "
        "captured in Gov Insights; figures may exclude unindexed sub-allocations or off-budget funds."
    ),
    (
        "Delivery-gap alerts flag stalled, abandoned, or high-disbursement/low-completion projects for civic "
        "scrutiny based on reported metrics and do not constitute audit findings or imply wrongdoing."
    ),
]


def _aware_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _iso_date(val: date | None) -> str | None:
    return val.isoformat() if val is not None else None


def _dedupe_citations(
    pairs: Iterable[tuple[str | None, str | None]],
    *,
    limit: int = 25,
) -> list[dict[str, str | None]]:
    seen: set[tuple[str, str]] = set()
    citations: list[dict[str, str | None]] = []
    for raw_name, raw_url in pairs:
        name = (raw_name or "").strip()
        url = (raw_url or "").strip() or None
        if not name and not url:
            continue
        key = (name.lower(), (url or "").lower())
        if key in seen:
            continue
        seen.add(key)
        citations.append({"source_name": name or (url or "Source"), "source_url": url})
        if len(citations) >= limit:
            break
    return citations


def _region_scope_ids(session: Session, region: AdminRegion) -> list[int]:
    """Return [region.id] plus child LGAs for states, or all descendants for zones."""
    if region.id is None:
        return []
    if region.kind == "state":
        child_ids = [
            rid
            for rid in session.exec(select(AdminRegion.id).where(AdminRegion.parent_id == region.id))
            if rid is not None and rid != region.id
        ]
        return [region.id, *child_ids]
    if region.kind == "zone":
        children_by_parent: dict[int, list[int]] = defaultdict(list)
        for rid, pid in session.exec(select(AdminRegion.id, AdminRegion.parent_id)):
            if rid is not None and pid is not None:
                children_by_parent[pid].append(rid)
        scope: list[int] = [region.id]
        seen: set[int] = {region.id}
        queue: deque[int] = deque([region.id])
        while queue:
            curr = queue.popleft()
            for child_id in children_by_parent.get(curr, []):
                if child_id not in seen:
                    seen.add(child_id)
                    scope.append(child_id)
                    queue.append(child_id)
        return scope
    return [region.id]


def _resolve_scope_ids(session: Session, region_slug: str | None) -> set[int] | None:
    if region_slug is None:
        return None
    clean = region_slug.strip()
    if not clean:
        return None
    region = session.exec(select(AdminRegion).where(AdminRegion.slug == clean)).first()
    if region is None:
        return set()
    return set(_region_scope_ids(session, region))


def _matches_region_and_institution(
    row_region_id: int | None,
    row_institution_id: int | None,
    scope_ids: set[int] | None,
    target_institution_id: int | None,
    institution_missing: bool,
    insts: dict[int, Institution],
) -> bool:
    if institution_missing:
        return False
    if target_institution_id is not None and row_institution_id != target_institution_id:
        return False
    if scope_ids is None:
        return True
    if not scope_ids:
        return False
    if row_region_id is not None:
        return row_region_id in scope_ids
    inst = insts.get(row_institution_id) if row_institution_id is not None else None
    return inst is not None and inst.region_id in scope_ids


def public_finance_summary(
    session: Session,
    *,
    fiscal_year: int | None = None,
    region_slug: str | None = None,
    institution_slug: str | None = None,
) -> dict[str, Any]:
    """Summarize budgets, procurement awards, projects, top contractors/MDAs, and delivery gaps."""
    insts = {i.id: i for i in session.exec(select(Institution)) if i.id is not None}
    scope_ids = _resolve_scope_ids(session, region_slug)

    target_inst_id: int | None = None
    inst_missing = False
    if institution_slug is not None and institution_slug.strip():
        inst_obj = session.exec(
            select(Institution).where(Institution.slug == institution_slug.strip())
        ).first()
        if inst_obj is None:
            inst_missing = True
        else:
            target_inst_id = inst_obj.id

    budgets = [
        b
        for b in session.exec(select(BudgetAllocation))
        if (fiscal_year is None or b.fiscal_year == fiscal_year)
        and _matches_region_and_institution(
            b.region_id, b.institution_id, scope_ids, target_inst_id, inst_missing, insts
        )
    ]

    awards = [
        a
        for a in session.exec(select(ProcurementAward))
        if (fiscal_year is None or (a.award_date is not None and a.award_date.year == fiscal_year))
        and _matches_region_and_institution(
            a.region_id, a.institution_id, scope_ids, target_inst_id, inst_missing, insts
        )
    ]

    projects = [
        p
        for p in session.exec(select(GovernmentProject))
        if (
            fiscal_year is None
            or p.fiscal_year == fiscal_year
            or (p.fiscal_year is None and p.announced_on is not None and p.announced_on.year == fiscal_year)
        )
        and _matches_region_and_institution(
            p.region_id, p.institution_id, scope_ids, target_inst_id, inst_missing, insts
        )
    ]

    allocated_ngn = round(sum(float(b.allocated_ngn or 0.0) for b in budgets), 2)
    released_ngn = round(sum(float(b.released_ngn or 0.0) for b in budgets), 2)
    expended_ngn = round(sum(float(b.expended_ngn or 0.0) for b in budgets), 2)
    budget_execution_pct = round((expended_ngn / allocated_ngn) * 100.0, 2) if allocated_ngn > 0 else 0.0

    procurement_total_ngn = round(sum(float(a.amount_ngn or 0.0) for a in awards), 2)
    projects_budgeted_ngn = round(sum(float(p.budgeted_ngn or 0.0) for p in projects), 2)
    projects_disbursed_ngn = round(sum(float(p.disbursed_ngn or 0.0) for p in projects), 2)
    avg_completion_pct = (
        round(sum(int(p.completion_pct or 0) for p in projects) / len(projects), 2)
        if projects
        else 0.0
    )

    totals: dict[str, Any] = {
        "allocated_ngn": allocated_ngn,
        "released_ngn": released_ngn,
        "expended_ngn": expended_ngn,
        "budget_execution_pct": budget_execution_pct,
        "procurement_count": len(awards),
        "procurement_total_ngn": procurement_total_ngn,
        "projects_count": len(projects),
        "projects_budgeted_ngn": projects_budgeted_ngn,
        "projects_disbursed_ngn": projects_disbursed_ngn,
        "avg_completion_pct": avg_completion_pct,
    }

    # Top contractors
    contractor_agg: dict[str, dict[str, Any]] = {}
    for award in awards:
        rc = (award.contractor_rc_number or "").strip() or None
        cname = (award.contractor_name or "").strip() or "Unnamed Contractor"
        key = rc.upper() if rc else cname.lower()
        bucket = contractor_agg.get(key)
        if bucket is None:
            bucket = {
                "contractor_name": cname,
                "contractor_rc_number": rc,
                "awards_count": 0,
                "total_ngn": 0.0,
            }
            contractor_agg[key] = bucket
        elif bucket["contractor_rc_number"] is None and rc is not None:
            bucket["contractor_rc_number"] = rc
        bucket["awards_count"] += 1
        bucket["total_ngn"] += float(award.amount_ngn or 0.0)

    top_contractors = sorted(
        (
            {
                **item,
                "total_ngn": round(item["total_ngn"], 2),
            }
            for item in contractor_agg.values()
        ),
        key=lambda item: (-item["total_ngn"], item["contractor_name"].lower()),
    )[:10]

    # Top MDAs
    mda_agg: dict[int, dict[str, Any]] = {}
    for award in awards:
        if award.institution_id is None:
            continue
        inst = insts.get(award.institution_id)
        if inst is None:
            continue
        bucket = mda_agg.get(award.institution_id)
        if bucket is None:
            bucket = {
                "institution_id": award.institution_id,
                "institution_name": inst.name,
                "awards_count": 0,
                "total_ngn": 0.0,
            }
            mda_agg[award.institution_id] = bucket
        bucket["awards_count"] += 1
        bucket["total_ngn"] += float(award.amount_ngn or 0.0)

    top_mdas = sorted(
        (
            {
                **item,
                "total_ngn": round(item["total_ngn"], 2),
            }
            for item in mda_agg.values()
        ),
        key=lambda item: (-item["total_ngn"], item["institution_name"].lower()),
    )[:10]

    # Projects by status
    projects_by_status: dict[str, int] = {status: 0 for status in PROJECT_STATUSES}
    for proj in projects:
        if proj.status in projects_by_status:
            projects_by_status[proj.status] += 1

    # Delivery gap alerts
    delivery_gap_alerts: list[dict[str, Any]] = []
    for proj in projects:
        budgeted = float(proj.budgeted_ngn or 0.0)
        disbursed = float(proj.disbursed_ngn or 0.0)
        disbursement_ratio = (disbursed / budgeted) if budgeted > 0 else 0.0
        is_gap = proj.status in ("stalled", "abandoned") or (
            budgeted > 0 and disbursement_ratio > 0.5 and proj.completion_pct < 50
        )
        if not is_gap:
            continue
        delivery_gap_alerts.append(
            {
                "slug": proj.slug,
                "title": proj.title,
                "status": proj.status,
                "budgeted_ngn": round(budgeted, 2),
                "disbursed_ngn": round(disbursed, 2),
                "disbursement_pct": round(disbursement_ratio * 100.0, 2),
                "completion_pct": int(proj.completion_pct),
                "contractor_name": proj.contractor_name,
                "source_name": proj.source_name,
                "source_url": proj.source_url,
            }
        )

    status_priority = {"abandoned": 0, "stalled": 1}
    delivery_gap_alerts.sort(
        key=lambda item: (
            status_priority.get(item["status"], 2),
            -item["disbursement_pct"],
            -item["budgeted_ngn"],
            item["slug"],
        )
    )

    citation_pairs: list[tuple[str | None, str | None]] = [
        *((b.source_name, b.source_url) for b in budgets),
        *((a.source_name, a.source_url) for a in awards),
        *((p.source_name, p.source_url) for p in projects),
    ]

    return {
        "totals": totals,
        "top_contractors": top_contractors,
        "top_mdas": top_mdas,
        "projects_by_status": projects_by_status,
        "delivery_gap_alerts": delivery_gap_alerts,
        "citations": _dedupe_citations(citation_pairs, limit=25),
        "limitations": list(_FINANCE_LIMITATIONS),
    }


def _serialize_election_result(row: ElectionResult) -> dict[str, Any]:
    return {
        "id": row.id,
        "election_year": row.election_year,
        "election_date": _iso_date(row.election_date),
        "election_kind": row.election_kind,
        "constituency": row.constituency,
        "seat_id": row.seat_id,
        "region_id": row.region_id,
        "official_id": row.official_id,
        "candidate_name": row.candidate_name,
        "party_slug": row.party_slug,
        "votes": row.votes,
        "vote_share_pct": round(row.vote_share_pct, 2) if row.vote_share_pct is not None else None,
        "is_winner": row.is_winner,
        "turnout_pct": round(row.turnout_pct, 2) if row.turnout_pct is not None else None,
        "disputed": row.disputed,
        "source_name": row.source_name,
        "source_url": row.source_url,
    }


def electoral_history_summary(
    session: Session,
    *,
    election_year: int | None = None,
    region_slug: str | None = None,
    seat_slug: str | None = None,
    party_slug: str | None = None,
) -> dict[str, Any]:
    """Summarize election results, contests ordered newest first, and cross-cycle party shifts."""
    scope_ids = _resolve_scope_ids(session, region_slug)
    seats_by_id = {s.id: s for s in session.exec(select(OfficeSeat)) if s.id is not None}
    insts = {i.id: i for i in session.exec(select(Institution)) if i.id is not None}

    target_seat_id: int | None = None
    seat_missing = False
    if seat_slug is not None and seat_slug.strip():
        seat_obj = session.exec(
            select(OfficeSeat).where(OfficeSeat.slug == seat_slug.strip())
        ).first()
        if seat_obj is None:
            seat_missing = True
        else:
            target_seat_id = seat_obj.id

    clean_party = party_slug.strip().lower() if party_slug and party_slug.strip() else None

    results: list[ElectionResult] = []
    for row in session.exec(select(ElectionResult)):
        if seat_missing:
            continue
        if election_year is not None and row.election_year != election_year:
            continue
        if target_seat_id is not None and row.seat_id != target_seat_id:
            continue
        if clean_party is not None and (row.party_slug or "").strip().lower() != clean_party:
            continue
        if scope_ids is not None:
            if not scope_ids:
                continue
            in_scope = False
            if row.region_id is not None:
                in_scope = row.region_id in scope_ids
            elif row.seat_id is not None and row.seat_id in seats_by_id:
                seat = seats_by_id[row.seat_id]
                if seat.region_id is not None:
                    in_scope = seat.region_id in scope_ids
                else:
                    inst = insts.get(seat.institution_id)
                    in_scope = inst is not None and inst.region_id in scope_ids
            if not in_scope:
                continue
        results.append(row)

    disputed_count = sum(1 for r in results if r.disputed)
    years = sorted({r.election_year for r in results})

    grouped: dict[tuple[int, str, str], list[ElectionResult]] = defaultdict(list)
    for row in results:
        grouped[(row.election_year, row.election_kind, row.constituency)].append(row)

    contests: list[dict[str, Any]] = []
    for yr, kind, constituency in sorted(
        grouped,
        key=lambda k: (-k[0], k[1], k[2].lower()),
    ):
        rows = sorted(
            grouped[(yr, kind, constituency)],
            key=lambda r: (-int(r.votes), -int(bool(r.is_winner)), r.candidate_name.lower()),
        )
        serialized_rows = [_serialize_election_result(r) for r in rows]
        winner = next((item for item in serialized_rows if item["is_winner"]), None)
        contests.append(
            {
                "election_year": yr,
                "election_kind": kind,
                "constituency": constituency,
                "disputed": any(r.disputed for r in rows),
                "winner": winner,
                "results": serialized_rows,
            }
        )

    # Party shifts across distinct years per (election_kind, constituency)
    winners_by_constituency: dict[tuple[str, str], dict[int, ElectionResult]] = defaultdict(dict)
    for row in results:
        if not row.is_winner:
            continue
        key = (row.election_kind, row.constituency)
        existing = winners_by_constituency[key].get(row.election_year)
        if existing is None or row.votes > existing.votes:
            winners_by_constituency[key][row.election_year] = row

    party_shifts: list[dict[str, Any]] = []
    for (kind, constituency), year_map in winners_by_constituency.items():
        if len(year_map) < 2:
            continue
        ordered_years = sorted(year_map)
        for prev_year, curr_year in zip(ordered_years, ordered_years[1:], strict=False):
            prev_w = year_map[prev_year]
            curr_w = year_map[curr_year]
            if (prev_w.party_slug or "").strip().lower() != (curr_w.party_slug or "").strip().lower():
                party_shifts.append(
                    {
                        "election_kind": kind,
                        "constituency": constituency,
                        "from_year": prev_year,
                        "from_party": prev_w.party_slug,
                        "to_year": curr_year,
                        "to_party": curr_w.party_slug,
                        "from_candidate": prev_w.candidate_name,
                        "to_candidate": curr_w.candidate_name,
                    }
                )

    party_shifts.sort(
        key=lambda item: (-item["to_year"], item["election_kind"], item["constituency"].lower())
    )

    citations = _dedupe_citations(((r.source_name, r.source_url) for r in results), limit=25)

    return {
        "total_results": len(results),
        "disputed_count": disputed_count,
        "years": years,
        "contests": contests,
        "party_shifts": party_shifts,
        "citations": citations,
    }


def _serialize_region(region: AdminRegion) -> dict[str, Any]:
    return {
        "id": region.id,
        "slug": region.slug,
        "name": region.name,
        "kind": region.kind,
        "code": region.code,
        "country_code": region.country_code,
        "parent_id": region.parent_id,
        "capital": region.capital,
        "wikidata_qid": region.wikidata_qid,
    }


def _seat_coverage_counts(seats: Iterable[OfficeSeat]) -> dict[str, int]:
    counts = {
        "total": 0,
        "occupied_verified": 0,
        "occupied_acting": 0,
        "confirmed_vacant": 0,
        "incumbent_unknown": 0,
        "awaiting_verification": 0,
    }
    for seat in seats:
        counts["total"] += 1
        if seat.occupancy_status in counts:
            counts[seat.occupancy_status] += 1
    return counts


def region_intelligence_profile(session: Session, region_slug: str) -> dict[str, Any] | None:
    """Build a comprehensive intelligence profile for a state, LGA, or geopolitical zone."""
    clean_slug = (region_slug or "").strip()
    if not clean_slug:
        return None
    region = session.exec(select(AdminRegion).where(AdminRegion.slug == clean_slug)).first()
    if region is None or region.id is None:
        return None

    all_regions = list(session.exec(select(AdminRegion)))
    regions_by_id = {r.id: r for r in all_regions if r.id is not None}
    insts = {i.id: i for i in session.exec(select(Institution)) if i.id is not None}
    seats = list(session.exec(select(OfficeSeat)))

    # Walk ancestor chain for parent_state and zone
    parent_state: dict[str, Any] | None = None
    zone: dict[str, Any] | None = None
    visited: set[int] = {region.id}
    curr_parent_id = region.parent_id
    while curr_parent_id is not None and curr_parent_id not in visited:
        visited.add(curr_parent_id)
        ancestor = regions_by_id.get(curr_parent_id)
        if ancestor is None:
            break
        if ancestor.kind == "state" and parent_state is None and region.kind == "lga":
            parent_state = _serialize_region(ancestor)
        if ancestor.kind == "zone" and zone is None:
            zone = _serialize_region(ancestor)
        curr_parent_id = ancestor.parent_id

    scope_ids = set(_region_scope_ids(session, region))

    def _seat_region_id(seat: OfficeSeat) -> int | None:
        if seat.region_id is not None:
            return seat.region_id
        inst = insts.get(seat.institution_id)
        return inst.region_id if inst is not None else None

    scoped_seats = [s for s in seats if _seat_region_id(s) in scope_ids]
    scoped_seat_ids = {s.id for s in scoped_seats if s.id is not None}
    scoped_seat_slugs = {s.slug for s in scoped_seats if s.slug}

    # Child LGAs snapshot when viewing a state
    child_lgas: list[dict[str, Any]] = []
    if region.kind == "state":
        seats_by_region: dict[int, list[OfficeSeat]] = defaultdict(list)
        for seat in scoped_seats:
            rid = _seat_region_id(seat)
            if rid is not None:
                seats_by_region[rid].append(seat)
        lgas = sorted(
            [r for r in all_regions if r.kind == "lga" and r.parent_id == region.id and r.id is not None],
            key=lambda r: r.name.lower(),
        )
        for lga in lgas:
            assert lga.id is not None
            child_lgas.append(
                {
                    "id": lga.id,
                    "slug": lga.slug,
                    "name": lga.name,
                    "code": lga.code,
                    **_seat_coverage_counts(seats_by_region.get(lga.id, [])),
                }
            )

    seat_coverage = _seat_coverage_counts(scoped_seats)

    # Verified active officials holding current positions in the region
    verified_officials = {
        o.id: o
        for o in session.exec(
            select(Official).where(
                Official.active == True,  # noqa: E712
                Official.publication_status == "verified",
            )
        )
        if o.id is not None
    }

    current_positions = (
        list(
            session.exec(
                select(Position).where(
                    Position.official_id.in_(list(verified_officials)),
                    Position.ended_on.is_(None),  # type: ignore[union-attr]
                    Position.temporal_status == "current",
                )
            )
        )
        if verified_officials
        else []
    )

    leaders: list[dict[str, Any]] = []
    seen_leader_keys: set[tuple[int, str]] = set()
    for pos in current_positions:
        off = verified_officials.get(pos.official_id)
        if off is None or off.id is None:
            continue
        inst = insts.get(pos.institution_id)
        in_region = (
            (pos.seat_id is not None and pos.seat_id in scoped_seat_ids)
            or (pos.seat_slug is not None and pos.seat_slug in scoped_seat_slugs)
            or (inst is not None and inst.region_id in scope_ids)
        )
        if not in_region:
            continue
        dedupe_key = (off.id, (pos.seat_slug or pos.title).strip().lower())
        if dedupe_key in seen_leader_keys:
            continue
        seen_leader_keys.add(dedupe_key)
        leaders.append(
            {
                "official_id": off.id,
                "slug": off.slug,
                "name": off.name,
                "honorifics": off.honorifics,
                "party_slug": off.party_slug,
                "portrait_url": off.portrait_url,
                "position_title": pos.title,
                "seat_slug": pos.seat_slug,
                "institution_name": inst.name if inst else None,
                "branch": pos.branch,
                "is_acting": bool(pos.is_acting),
                "started_on": _iso_date(pos.started_on),
                "source_name": pos.source_name,
                "source_url": pos.source_url,
            }
        )

    branch_order = {"executive": 0, "legislative": 1, "judicial": 2, "local_government": 3}
    leaders.sort(
        key=lambda item: (
            branch_order.get(item["branch"], 9),
            1 if item["is_acting"] else 0,
            item["name"].lower(),
        )
    )

    # Recent approved OfficeMoves tied to institutions/officials in this region
    approved_moves = (
        list(
            session.exec(
                select(OfficeMove).where(
                    OfficeMove.status.in_(["approved", "auto_approved"]),
                    OfficeMove.official_id.in_(list(verified_officials)),
                )
            )
        )
        if verified_officials
        else []
    )
    scoped_moves: list[tuple[datetime, date, OfficeMove]] = []
    min_dt = datetime.min.replace(tzinfo=timezone.utc)
    for mv in approved_moves:
        off = verified_officials.get(mv.official_id)
        if off is None:
            continue
        inst = insts.get(mv.to_institution_id) if mv.to_institution_id is not None else None
        in_region = (
            (inst is not None and inst.region_id in scope_ids)
            or (mv.to_seat_slug is not None and mv.to_seat_slug in scoped_seat_slugs)
            or (off.state_region_id in scope_ids)
            or (off.lga_region_id in scope_ids)
        )
        if not in_region:
            continue
        ts = _aware_utc(mv.reviewed_at or mv.created_at) or min_dt
        scoped_moves.append((ts, mv.effective_on or date.min, mv))
    scoped_moves.sort(key=lambda item: (item[0], item[1], item[2].id or 0), reverse=True)

    recent_moves: list[dict[str, Any]] = []
    for ts, _, mv in scoped_moves[:10]:
        off = verified_officials[mv.official_id]
        inst = insts.get(mv.to_institution_id) if mv.to_institution_id is not None else None
        recent_moves.append(
            {
                "id": mv.id,
                "official_id": off.id,
                "official_name": off.name,
                "official_slug": off.slug,
                "move_kind": mv.move_kind,
                "to_title": mv.to_title or "",
                "to_seat_slug": mv.to_seat_slug,
                "to_is_acting": bool(mv.to_is_acting),
                "institution_name": inst.name if inst else None,
                "effective_on": _iso_date(mv.effective_on),
                "reviewed_at": ts.isoformat(),
                "source_name": mv.source_name,
                "source_url": mv.source_url,
            }
        )

    # Recent ActivityEvents tied to institutions/officials in this region
    all_activities = (
        list(
            session.exec(
                select(ActivityEvent).where(ActivityEvent.official_id.in_(list(verified_officials)))
            )
        )
        if verified_officials
        else []
    )
    scoped_activities: list[tuple[date, datetime, ActivityEvent]] = []
    for ev in all_activities:
        off = verified_officials.get(ev.official_id)
        if off is None:
            continue
        inst = insts.get(ev.institution_id) if ev.institution_id is not None else None
        in_region = (
            (inst is not None and inst.region_id in scope_ids)
            or (off.state_region_id in scope_ids)
            or (off.lga_region_id in scope_ids)
        )
        if not in_region:
            continue
        created = _aware_utc(ev.created_at) or min_dt
        sort_d = ev.event_date or created.date()
        scoped_activities.append((sort_d, created, ev))
    scoped_activities.sort(key=lambda item: (item[0], item[1], item[2].id or 0), reverse=True)

    recent_activities: list[dict[str, Any]] = []
    for _, _, ev in scoped_activities[:10]:
        off = verified_officials[ev.official_id]
        inst = insts.get(ev.institution_id) if ev.institution_id is not None else None
        recent_activities.append(
            {
                "id": ev.id,
                "official_id": off.id,
                "official_name": off.name,
                "official_slug": off.slug,
                "institution_name": inst.name if inst else None,
                "kind": ev.kind,
                "status": ev.status,
                "is_allegation": ev.status == "allegation",
                "title": ev.title,
                "summary": ev.summary,
                "event_date": _iso_date(ev.event_date),
                "source_name": ev.source_name,
                "source_url": ev.source_url,
            }
        )

    return {
        "region": _serialize_region(region),
        "parent_state": parent_state,
        "zone": zone,
        "child_lgas": child_lgas,
        "seat_coverage": seat_coverage,
        "leaders": leaders,
        "finance": public_finance_summary(session, region_slug=region.slug),
        "elections": electoral_history_summary(session, region_slug=region.slug),
        "recent_moves": recent_moves,
        "recent_activities": recent_activities,
    }


def _serialize_award(award: ProcurementAward) -> dict[str, Any]:
    return {
        "id": award.id,
        "reference_code": award.reference_code,
        "title": award.title,
        "institution_id": award.institution_id,
        "contractor_institution_id": award.contractor_institution_id,
        "budget_allocation_id": award.budget_allocation_id,
        "project_id": award.project_id,
        "region_id": award.region_id,
        "approving_official_id": award.approving_official_id,
        "contractor_name": award.contractor_name,
        "contractor_rc_number": award.contractor_rc_number,
        "currency": award.currency,
        "fx_rate_to_ngn": award.fx_rate_to_ngn,
        "amount_ngn": round(float(award.amount_ngn or 0.0), 2),
        "award_date": _iso_date(award.award_date),
        "procurement_method": award.procurement_method,
        "status": award.status,
        "source_name": award.source_name,
        "source_url": award.source_url,
    }


def follow_the_money_chain(
    session: Session,
    *,
    fiscal_year: int | None = None,
    region_slug: str | None = None,
    institution_slug: str | None = None,
) -> dict[str, Any]:
    """Trace BudgetAllocation -> ProcurementAward -> GovernmentProject + ProjectFinancialItem chains."""
    insts = {i.id: i for i in session.exec(select(Institution)) if i.id is not None}
    scope_ids = _resolve_scope_ids(session, region_slug)

    target_inst_id: int | None = None
    inst_missing = False
    if institution_slug is not None and institution_slug.strip():
        inst_obj = session.exec(
            select(Institution).where(Institution.slug == institution_slug.strip())
        ).first()
        if inst_obj is None:
            inst_missing = True
        else:
            target_inst_id = inst_obj.id

    budgets = [
        b
        for b in session.exec(select(BudgetAllocation))
        if (fiscal_year is None or b.fiscal_year == fiscal_year)
        and _matches_region_and_institution(
            b.region_id, b.institution_id, scope_ids, target_inst_id, inst_missing, insts
        )
    ]
    budgets_by_id = {b.id: b for b in budgets if b.id is not None}

    projects = [
        p
        for p in session.exec(select(GovernmentProject))
        if (
            fiscal_year is None
            or p.fiscal_year == fiscal_year
            or (p.fiscal_year is None and p.announced_on is not None and p.announced_on.year == fiscal_year)
        )
        and _matches_region_and_institution(
            p.region_id, p.institution_id, scope_ids, target_inst_id, inst_missing, insts
        )
    ]
    projects_by_id = {p.id: p for p in projects if p.id is not None}
    reverse_projects_by_award_id: dict[int, list[GovernmentProject]] = defaultdict(list)
    for proj in projects:
        if proj.procurement_award_id is not None:
            reverse_projects_by_award_id[proj.procurement_award_id].append(proj)

    seen_award_ids: set[int] = set()
    awards: list[ProcurementAward] = []
    for award in session.exec(select(ProcurementAward)):
        if award.id is not None:
            if award.id in seen_award_ids:
                continue
            seen_award_ids.add(award.id)
        if not _matches_region_and_institution(
            award.region_id, award.institution_id, scope_ids, target_inst_id, inst_missing, insts
        ):
            continue
        if fiscal_year is not None:
            if award.award_date is not None:
                if award.award_date.year != fiscal_year:
                    continue
            else:
                linked_in_year = (
                    (award.budget_allocation_id is not None and award.budget_allocation_id in budgets_by_id)
                    or (award.project_id is not None and award.project_id in projects_by_id)
                    or (award.id is not None and award.id in reverse_projects_by_award_id)
                )
                if not linked_in_year:
                    continue
        awards.append(award)

    # 1. BudgetAllocation stages
    budget_stage_totals: dict[str, float] = {stage: 0.0 for stage in BUDGET_STAGES}
    for b in budgets:
        stage_key = b.stage if b.stage in budget_stage_totals else "approved"
        budget_stage_totals[stage_key] = round(
            budget_stage_totals[stage_key] + float(b.allocated_ngn or 0.0), 2
        )
    budget_released_ngn = round(sum(float(b.released_ngn or 0.0) for b in budgets), 2)
    budget_expended_ngn = round(sum(float(b.expended_ngn or 0.0) for b in budgets), 2)

    # 2. ProcurementAward totals and link counts
    awards_by_project_id: dict[int, list[ProcurementAward]] = defaultdict(list)
    awards_by_budget_id: dict[int, list[ProcurementAward]] = defaultdict(list)
    budgets_by_project_id: dict[int, list[BudgetAllocation]] = defaultdict(list)
    for b in budgets:
        if b.project_id is not None:
            budgets_by_project_id[b.project_id].append(b)

    linked_to_budget_count = 0
    linked_to_project_count = 0
    linked_awards_count = 0
    unlinked_awards_count = 0
    for award in awards:
        has_budget = award.budget_allocation_id is not None
        linked_projects_for_award: list[GovernmentProject] = []
        if award.project_id is not None and award.project_id in projects_by_id:
            linked_projects_for_award.append(projects_by_id[award.project_id])
        if award.id is not None:
            for rproj in reverse_projects_by_award_id.get(award.id, []):
                if rproj not in linked_projects_for_award:
                    linked_projects_for_award.append(rproj)

        has_project = award.project_id is not None or bool(linked_projects_for_award)
        if has_budget:
            linked_to_budget_count += 1
            assert award.budget_allocation_id is not None
            awards_by_budget_id[award.budget_allocation_id].append(award)
        if has_project:
            linked_to_project_count += 1
            for lproj in linked_projects_for_award:
                if lproj.id is not None and award not in awards_by_project_id[lproj.id]:
                    awards_by_project_id[lproj.id].append(award)
        if has_budget or has_project:
            linked_awards_count += 1
        else:
            unlinked_awards_count += 1

    procurement_total_ngn = round(sum(float(a.amount_ngn or 0.0) for a in awards), 2)

    # 3. GovernmentProject + ProjectFinancialItem deduplicated stage totals
    fin_agg = aggregate_financials_deduplicated(session, projects)
    by_stage = fin_agg["by_stage"]
    financing_secured_ngn = round(float(by_stage.get("financing_secured", 0.0) or 0.0), 2)
    released_disbursed_ngn = round(float(by_stage.get("released_disbursed", 0.0) or 0.0), 2)
    confirmed_expenditure_ngn = round(float(by_stage.get("confirmed_expenditure", 0.0) or 0.0), 2)

    # Preload ProjectFinancialItem rows once for per-chain project breakdown
    project_ids = [p.id for p in projects if p.id is not None]
    proj_stage_totals: dict[int, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    proj_present_stages: dict[int, set[str]] = defaultdict(set)
    if project_ids:
        for item in session.exec(
            select(ProjectFinancialItem).where(ProjectFinancialItem.project_id.in_(project_ids))
        ):
            proj_present_stages[item.project_id].add(item.stage_kind)
            if item.is_current and item.amount_ngn_equivalent is not None:
                proj_stage_totals[item.project_id][item.stage_kind] += float(item.amount_ngn_equivalent)

    def _project_stage_amounts(proj: GovernmentProject) -> tuple[float, float, float]:
        if not proj.counts_toward_totals or proj.id is None:
            return 0.0, 0.0, 0.0
        st_map = proj_stage_totals.get(proj.id, {})
        present = proj_present_stages.get(proj.id, set())
        secured = round(float(st_map.get("financing_secured", 0.0)), 2)
        if "released_disbursed" in present:
            released = round(float(st_map.get("released_disbursed", 0.0)), 2)
        elif proj.disbursed_ngn is not None and proj.disbursed_ngn > 0:
            released = round(float(proj.disbursed_ngn), 2)
        else:
            released = 0.0
        confirmed = round(float(st_map.get("confirmed_expenditure", 0.0)), 2)
        return secured, released, confirmed

    # 4. Build linked_chains (top 25)
    chains: list[dict[str, Any]] = []
    for proj in projects:
        if proj.id is None:
            continue
        proj_awards = awards_by_project_id.get(proj.id, [])
        seen_b_ids: set[int] = set()
        proj_budgets: list[BudgetAllocation] = []
        for b in budgets_by_project_id.get(proj.id, []):
            if b.id is not None and b.id not in seen_b_ids:
                seen_b_ids.add(b.id)
                proj_budgets.append(b)
        for a in proj_awards:
            if a.budget_allocation_id is not None and a.budget_allocation_id in budgets_by_id:
                b = budgets_by_id[a.budget_allocation_id]
                if b.id is not None and b.id not in seen_b_ids:
                    seen_b_ids.add(b.id)
                    proj_budgets.append(b)
        if not proj_awards and not proj_budgets:
            continue

        inst = insts.get(proj.institution_id) if proj.institution_id is not None else None
        p_secured, p_released, p_confirmed = _project_stage_amounts(proj)
        total_budget_allocated = round(sum(float(b.allocated_ngn or 0.0) for b in proj_budgets), 2)
        total_awarded = round(sum(float(a.amount_ngn or 0.0) for a in proj_awards), 2)
        chains.append(
            {
                "project_id": proj.id,
                "project_slug": proj.slug,
                "project_title": proj.title,
                "project_status": proj.status,
                "counts_toward_totals": bool(proj.counts_toward_totals),
                "institution_slug": inst.slug if inst is not None else None,
                "institution_name": inst.name if inst is not None else None,
                "budgets": [
                    {
                        "id": b.id,
                        "budget_code": b.budget_code,
                        "title": b.title,
                        "fiscal_year": b.fiscal_year,
                        "stage": b.stage,
                        "allocated_ngn": round(float(b.allocated_ngn or 0.0), 2),
                        "released_ngn": round(float(b.released_ngn), 2) if b.released_ngn is not None else None,
                        "expended_ngn": round(float(b.expended_ngn), 2) if b.expended_ngn is not None else None,
                    }
                    for b in proj_budgets
                ],
                "awards": [_serialize_award(a) for a in proj_awards],
                "total_budget_allocated_ngn": total_budget_allocated,
                "total_awarded_ngn": total_awarded,
                "financing_secured_ngn": p_secured,
                "released_disbursed_ngn": p_released,
                "confirmed_expenditure_ngn": p_confirmed,
            }
        )

    # Also include budget -> award chains that are not tied to any project
    for b in budgets:
        if b.id is None or b.project_id is not None:
            continue
        b_awards = [
            a
            for a in awards_by_budget_id.get(b.id, [])
            if a.project_id is None and (a.id is None or a.id not in reverse_projects_by_award_id)
        ]
        if not b_awards:
            continue
        inst = insts.get(b.institution_id) if b.institution_id is not None else None
        total_budget_allocated = round(float(b.allocated_ngn or 0.0), 2)
        total_awarded = round(sum(float(a.amount_ngn or 0.0) for a in b_awards), 2)
        chains.append(
            {
                "project_id": None,
                "project_slug": None,
                "project_title": None,
                "project_status": None,
                "counts_toward_totals": True,
                "institution_slug": inst.slug if inst is not None else None,
                "institution_name": inst.name if inst is not None else None,
                "budgets": [
                    {
                        "id": b.id,
                        "budget_code": b.budget_code,
                        "title": b.title,
                        "fiscal_year": b.fiscal_year,
                        "stage": b.stage,
                        "allocated_ngn": total_budget_allocated,
                        "released_ngn": round(float(b.released_ngn), 2) if b.released_ngn is not None else None,
                        "expended_ngn": round(float(b.expended_ngn), 2) if b.expended_ngn is not None else None,
                    }
                ],
                "awards": [_serialize_award(a) for a in b_awards],
                "total_budget_allocated_ngn": total_budget_allocated,
                "total_awarded_ngn": total_awarded,
                "financing_secured_ngn": 0.0,
                "released_disbursed_ngn": 0.0,
                "confirmed_expenditure_ngn": 0.0,
            }
        )

    chains.sort(
        key=lambda item: (
            -max(
                item["total_budget_allocated_ngn"],
                item["total_awarded_ngn"],
                item["financing_secured_ngn"],
            ),
            -item["total_awarded_ngn"],
            item["project_slug"] or "",
        )
    )

    unlinked_budgets = sum(
        1
        for b in budgets
        if b.project_id is None and (b.id is None or not awards_by_budget_id.get(b.id))
    )
    projects_without_awards = sum(
        1
        for p in projects
        if p.counts_toward_totals
        and p.id is not None
        and not awards_by_project_id.get(p.id)
        and p.procurement_award_id is None
    )

    citation_pairs: list[tuple[str | None, str | None]] = [
        *((b.source_name, b.source_url) for b in budgets),
        *((a.source_name, a.source_url) for a in awards),
        *((p.source_name, p.source_url) for p in projects),
    ]

    stages: dict[str, Any] = {
        "budgets": {
            "proposed": budget_stage_totals["proposed"],
            "approved": budget_stage_totals["approved"],
            "revised": budget_stage_totals["revised"],
            "released_ngn": budget_released_ngn,
            "expended_ngn": budget_expended_ngn,
            "count": len(budgets),
        },
        "procurement": {
            "total_awarded_ngn": procurement_total_ngn,
            "count": len(awards),
            "linked_count": linked_awards_count,
            "unlinked_count": unlinked_awards_count,
            "linked_to_budget_count": linked_to_budget_count,
            "linked_to_project_count": linked_to_project_count,
        },
        "projects": {
            "included_projects": fin_agg["included_projects"],
            "excluded_projects": fin_agg["excluded_projects"],
            "financing_secured": financing_secured_ngn,
            "released_disbursed": released_disbursed_ngn,
            "confirmed_expenditure": confirmed_expenditure_ngn,
            "by_stage": by_stage,
        },
    }

    return {
        "stages": stages,
        "linked_chains": chains[:25],
        "orphan_counts": {
            "unlinked_budgets": unlinked_budgets,
            "unlinked_awards": unlinked_awards_count,
            "projects_without_awards": projects_without_awards,
        },
        "citations": _dedupe_citations(citation_pairs, limit=25),
        "limitations": list(_FINANCE_LIMITATIONS),
    }


def contractor_profile_summary(session: Session, institution_id: int) -> dict[str, Any]:
    """Aggregate procurement awards, client MDAs, project roles, and delivery outcomes for a contractor."""
    inst = session.get(Institution, institution_id)
    if inst is None:
        return {
            "institution_id": institution_id,
            "institution_name": None,
            "awards_count": 0,
            "total_awarded_ngn": 0.0,
            "awards": [],
            "client_mdas": [],
            "binding_contracts_count": 0,
            "non_binding_mou_count": 0,
            "delivery_breakdown": {status: 0 for status in PROJECT_STATUSES},
        }

    insts = {i.id: i for i in session.exec(select(Institution)) if i.id is not None}
    projects_by_id = {p.id: p for p in session.exec(select(GovernmentProject)) if p.id is not None}
    projects_by_award_id = {
        p.procurement_award_id: p
        for p in projects_by_id.values()
        if p.procurement_award_id is not None
    }

    rc_norm = (inst.registration_number or "").strip().casefold() or None
    inst_norm = (inst.normalized_name or "").strip() or normalize_name(inst.name)

    matched_awards_by_id: dict[int, ProcurementAward] = {}
    unpersisted_awards: list[ProcurementAward] = []
    for award in session.exec(select(ProcurementAward)):
        matched = award.contractor_institution_id == institution_id
        if not matched and rc_norm is not None:
            award_rc = (award.contractor_rc_number or "").strip().casefold()
            if award_rc and award_rc == rc_norm:
                matched = True
        if not matched and inst_norm:
            award_norm = normalize_name(award.contractor_name or "")
            if award_norm and award_norm == inst_norm:
                matched = True
        if not matched:
            continue
        if award.id is not None:
            matched_awards_by_id.setdefault(award.id, award)
        else:
            unpersisted_awards.append(award)

    matched_awards = [*matched_awards_by_id.values(), *unpersisted_awards]
    matched_awards.sort(
        key=lambda a: (
            a.award_date or date.min,
            float(a.amount_ngn or 0.0),
            a.id or 0,
        ),
        reverse=True,
    )

    awards_list: list[dict[str, Any]] = []
    client_mda_agg: dict[int, dict[str, Any]] = {}
    linked_projects_by_id: dict[int, GovernmentProject] = {}
    total_awarded_ngn = 0.0

    for award in matched_awards:
        total_awarded_ngn += float(award.amount_ngn or 0.0)
        client_mda = insts.get(award.institution_id) if award.institution_id is not None else None
        if client_mda is not None and client_mda.id is not None:
            bucket = client_mda_agg.get(client_mda.id)
            if bucket is None:
                bucket = {
                    "institution_id": client_mda.id,
                    "slug": client_mda.slug,
                    "name": client_mda.name,
                    "awards_count": 0,
                    "total_ngn": 0.0,
                }
                client_mda_agg[client_mda.id] = bucket
            bucket["awards_count"] += 1
            bucket["total_ngn"] += float(award.amount_ngn or 0.0)

        proj = projects_by_id.get(award.project_id) if award.project_id is not None else None
        if proj is None and award.id is not None:
            proj = projects_by_award_id.get(award.id)
        if proj is not None and proj.id is not None:
            linked_projects_by_id[proj.id] = proj

        awards_list.append(
            {
                "award": _serialize_award(award),
                "client_mda_name": client_mda.name if client_mda is not None else None,
                "project_slug": proj.slug if proj is not None else None,
                "project_title": proj.title if proj is not None else None,
            }
        )

    client_mdas = sorted(
        (
            {
                **item,
                "total_ngn": round(item["total_ngn"], 2),
            }
            for item in client_mda_agg.values()
        ),
        key=lambda item: (-item["total_ngn"], item["name"].lower()),
    )

    org_roles = list(
        session.exec(
            select(ProjectOrganizationRole).where(
                ProjectOrganizationRole.institution_id == institution_id
            )
        )
    )
    binding_contracts_count = sum(
        1 for role in org_roles if role.is_binding_contract and role.role != "mou_partner"
    )
    non_binding_mou_count = sum(
        1 for role in org_roles if (not role.is_binding_contract) or role.role == "mou_partner"
    )
    for role in org_roles:
        proj = projects_by_id.get(role.project_id)
        if proj is not None and proj.id is not None:
            linked_projects_by_id[proj.id] = proj

    delivery_breakdown: dict[str, int] = {status: 0 for status in PROJECT_STATUSES}
    for proj in linked_projects_by_id.values():
        if proj.status in delivery_breakdown:
            delivery_breakdown[proj.status] += 1

    return {
        "institution_id": institution_id,
        "institution_name": inst.name,
        "awards_count": len(matched_awards),
        "total_awarded_ngn": round(total_awarded_ngn, 2),
        "awards": awards_list,
        "client_mdas": client_mdas,
        "binding_contracts_count": binding_contracts_count,
        "non_binding_mou_count": non_binding_mou_count,
        "delivery_breakdown": delivery_breakdown,
    }
