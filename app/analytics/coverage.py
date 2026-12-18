"""National seat coverage, data completeness, and enrichment queue analytics."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from sqlmodel import Session, select

from app.models import (
    ENRICHMENT_TASK_KINDS,
    ENRICHMENT_TASK_STATUSES,
    SEAT_OCCUPANCY_STATUSES,
    AdminRegion,
    EnrichmentTask,
    Institution,
    OfficeSeat,
    Official,
    Position,
    utcnow,
)
from app.people.succession import seat_coverage_summary

_UNKNOWN_STATUSES = frozenset({"incumbent_unknown", "awaiting_verification"})
_VERIFIED_STATUSES = frozenset({"occupied_verified", "occupied_acting"})


def _aware_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _resolve_state_id(
    region_id: int | None,
    regions_by_id: dict[int, AdminRegion],
) -> int | None:
    """Walk parent_id links from an LGA/region up to its state AdminRegion.id."""
    curr_id = region_id
    visited: set[int] = set()
    while curr_id is not None and curr_id not in visited:
        visited.add(curr_id)
        region = regions_by_id.get(curr_id)
        if region is None:
            return None
        if region.kind == "state":
            return region.id
        curr_id = region.parent_id
    return None


def _empty_status_counts() -> dict[str, int]:
    return {status: 0 for status in SEAT_OCCUPANCY_STATUSES}


def national_coverage_report(
    session: Session,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Compute national seat coverage, state/branch/mandate rollups, completeness, and enrichment queue stats."""
    current_now = _aware_utc(now) or utcnow()
    stale_cutoff = current_now - timedelta(days=90)

    summary = seat_coverage_summary(session)
    seats = list(session.exec(select(OfficeSeat)))
    regions = list(session.exec(select(AdminRegion)))
    institutions = list(session.exec(select(Institution)))
    officials = list(
        session.exec(
            select(Official).where(
                Official.publication_status == "verified",
                Official.active == True,  # noqa: E712
            )
        )
    )
    positions = list(session.exec(select(Position)))
    tasks = list(session.exec(select(EnrichmentTask)))

    # 1. Overall & branch & mandate breakdowns
    overall_counts = _empty_status_counts()
    by_branch_raw: dict[str, dict[str, int]] = {}
    by_mandate_raw: dict[str, dict[str, int]] = {}

    for seat in seats:
        status = seat.occupancy_status
        if status in overall_counts:
            overall_counts[status] += 1

        branch_key = (seat.branch or "other").strip() or "other"
        branch_bucket = by_branch_raw.setdefault(
            branch_key,
            {**_empty_status_counts(), "total": 0},
        )
        branch_bucket["total"] += 1
        if status in SEAT_OCCUPANCY_STATUSES:
            branch_bucket[status] += 1

        mandate_key = (seat.mandate_kind or "other").strip() or "other"
        mandate_bucket = by_mandate_raw.setdefault(
            mandate_key,
            {"total": 0, "verified": 0, "unknown": 0},
        )
        mandate_bucket["total"] += 1
        if status in _VERIFIED_STATUSES:
            mandate_bucket["verified"] += 1
        elif status in _UNKNOWN_STATUSES:
            mandate_bucket["unknown"] += 1

    total_seats = int(summary["total_seats"])
    verified_total = overall_counts["occupied_verified"] + overall_counts["occupied_acting"]
    overall = {
        "total_seats": total_seats,
        **overall_counts,
        "verified_coverage_pct": round((verified_total / total_seats) * 100.0, 2)
        if total_seats > 0
        else 0.0,
    }

    by_branch = {k: by_branch_raw[k] for k in sorted(by_branch_raw)}
    by_mandate = {k: by_mandate_raw[k] for k in sorted(by_mandate_raw)}

    # 2. State-by-state coverage rollup (including LGA -> state via parent_id)
    regions_by_id = {r.id: r for r in regions if r.id is not None}
    insts_by_id = {i.id: i for i in institutions if i.id is not None}
    state_regions = sorted(
        [r for r in regions if r.kind == "state" and r.id is not None],
        key=lambda r: r.name,
    )
    state_buckets: dict[int, dict[str, Any]] = {
        st.id: {
            "state_name": st.name,
            "state_slug": st.slug,
            "total_seats": 0,
            "occupied_verified": 0,
            "occupied_acting": 0,
            "confirmed_vacant": 0,
            "unknown_or_unverified": 0,
            "coverage_pct": 0.0,
        }
        for st in state_regions
        if st.id is not None
    }

    for seat in seats:
        region_id = seat.region_id
        if region_id is None and seat.institution_id in insts_by_id:
            region_id = insts_by_id[seat.institution_id].region_id
        state_id = _resolve_state_id(region_id, regions_by_id)
        if state_id is None or state_id not in state_buckets:
            continue

        bucket = state_buckets[state_id]
        bucket["total_seats"] += 1
        status = seat.occupancy_status
        if status == "occupied_verified":
            bucket["occupied_verified"] += 1
        elif status == "occupied_acting":
            bucket["occupied_acting"] += 1
        elif status == "confirmed_vacant":
            bucket["confirmed_vacant"] += 1
        elif status in _UNKNOWN_STATUSES:
            bucket["unknown_or_unverified"] += 1

    by_state: list[dict[str, Any]] = []
    for st in state_regions:
        if st.id is None:
            continue
        bucket = state_buckets[st.id]
        st_total = bucket["total_seats"]
        st_verified = bucket["occupied_verified"] + bucket["occupied_acting"]
        bucket["coverage_pct"] = (
            round((st_verified / st_total) * 100.0, 2) if st_total > 0 else 0.0
        )
        by_state.append(bucket)

    # 3. Profile & position completeness
    missing_portrait = sum(1 for o in officials if not (o.portrait_path or "").strip())
    missing_bio = sum(1 for o in officials if not (o.summary or "").strip())
    missing_wikidata_qid = sum(1 for o in officials if not (o.wikidata_qid or "").strip())

    missing_source_url_positions = sum(
        1 for p in positions if not (p.source_url or "").strip()
    )
    stale_positions_90d = 0
    for pos in positions:
        if pos.temporal_status != "current" or pos.ended_on is not None:
            continue
        confirmed_at = _aware_utc(pos.last_confirmed_at)
        reference_dt = confirmed_at or _aware_utc(pos.created_at)
        if reference_dt is None or reference_dt < stale_cutoff:
            stale_positions_90d += 1

    completeness = {
        "total_verified_officials": len(officials),
        "missing_portrait": missing_portrait,
        "missing_bio": missing_bio,
        "missing_wikidata_qid": missing_wikidata_qid,
        "missing_source_url_positions": missing_source_url_positions,
        "stale_positions_90d": stale_positions_90d,
    }

    # 4. Enrichment queue health
    queue_counts: dict[str, int] = {status: 0 for status in ENRICHMENT_TASK_STATUSES}
    by_kind: dict[str, dict[str, int]] = {
        kind: {**{status: 0 for status in ENRICHMENT_TASK_STATUSES}, "total": 0}
        for kind in ENRICHMENT_TASK_KINDS
    }

    for task in tasks:
        t_status = task.status
        t_kind = (task.task_kind or "other").strip() or "other"
        if t_status in queue_counts:
            queue_counts[t_status] += 1
        kind_bucket = by_kind.setdefault(
            t_kind,
            {**{status: 0 for status in ENRICHMENT_TASK_STATUSES}, "total": 0},
        )
        kind_bucket["total"] += 1
        if t_status in ENRICHMENT_TASK_STATUSES:
            kind_bucket[t_status] += 1

    enrichment_queue: dict[str, Any] = {
        **queue_counts,
        "by_kind": by_kind,
    }

    return {
        "overall": overall,
        "by_branch": by_branch,
        "by_mandate": by_mandate,
        "by_state": by_state,
        "completeness": completeness,
        "enrichment_queue": enrichment_queue,
    }
