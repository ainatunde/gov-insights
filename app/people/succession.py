"""Succession timelines, predecessor/successor lookup, seat coverage reconciliation, and vacancy detection."""
from __future__ import annotations

from collections import defaultdict
from datetime import date
from typing import Any

import sqlalchemy as sa
from sqlmodel import Session, select

from app.models import Institution, OfficeSeat, Official, Position, utcnow

_PRESERVED_OCCUPANCY_STATUSES = frozenset(
    {"confirmed_vacant", "disputed", "abolished", "awaiting_verification"}
)
_COVERAGE_BUCKETS = (
    "occupied_verified",
    "occupied_acting",
    "confirmed_vacant",
    "incumbent_unknown",
)


def _sort_key(pos: Position) -> tuple[date, date, int]:
    return (
        pos.started_on or date.min,
        pos.ended_on or date.max,
        pos.id or 0,
    )


def _tenure_days(pos: Position) -> int | None:
    if not pos.started_on:
        return None
    end = pos.ended_on or (utcnow().date() if pos.temporal_status == "current" else None)
    if not end:
        return None
    return max(0, (end - pos.started_on).days)


def _verified_officials_map(session: Session) -> dict[int, Official]:
    return {
        o.id: o
        for o in session.exec(
            select(Official).where(
                Official.publication_status == "verified",
                Official.active == True,  # noqa: E712
            )
        )
        if o.id is not None
    }


def _collect_seat_positions(
    session: Session,
    seats: list[OfficeSeat],
    verified_officials: dict[int, Official],
) -> tuple[dict[int, list[Position]], dict[str, list[Position]]]:
    """Group verified-official positions by OfficeSeat.id and unregistered seat_slug."""
    if not verified_officials:
        return {}, {}

    seats_by_id = {s.id: s for s in seats if s.id is not None}
    seats_by_slug = {s.slug: s for s in seats}

    positions = list(
        session.exec(
            select(Position).where(
                Position.official_id.in_(list(verified_officials)),
                sa.or_(Position.seat_id.is_not(None), Position.seat_slug.is_not(None)),  # type: ignore[union-attr]
            )
        )
    )

    by_seat_id: dict[int, list[Position]] = defaultdict(list)
    unregistered_by_slug: dict[str, list[Position]] = defaultdict(list)

    for pos in positions:
        matched_seat: OfficeSeat | None = None
        if pos.seat_id is not None:
            matched_seat = seats_by_id.get(pos.seat_id)
        if matched_seat is None and pos.seat_slug:
            matched_seat = seats_by_slug.get(pos.seat_slug)

        if matched_seat is not None and matched_seat.id is not None:
            by_seat_id[matched_seat.id].append(pos)
        elif pos.seat_slug:
            unregistered_by_slug[pos.seat_slug].append(pos)

    return by_seat_id, unregistered_by_slug


def reconcile_seat_statuses(session: Session) -> dict[str, int]:
    """Reconcile OfficeSeat.occupancy_status from linked verified Position tenures."""
    seats = list(session.exec(select(OfficeSeat)))
    verified_officials = _verified_officials_map(session)
    by_seat_id, _ = _collect_seat_positions(session, seats, verified_officials)

    now = utcnow()
    updated = 0
    counts: dict[str, int] = {
        "total": len(seats),
        "updated": 0,
        "occupied_verified": 0,
        "occupied_acting": 0,
        "confirmed_vacant": 0,
        "incumbent_unknown": 0,
        "disputed": 0,
        "awaiting_verification": 0,
        "abolished": 0,
    }

    for seat in seats:
        linked = by_seat_id.get(seat.id, []) if seat.id is not None else []
        current_positions = [
            p for p in linked if p.ended_on is None and p.temporal_status == "current"
        ]
        former_positions = [
            p for p in linked if p.temporal_status in ("former", "historical") or p.ended_on is not None
        ]

        if current_positions:
            new_status = (
                "occupied_verified"
                if any(not p.is_acting for p in current_positions)
                else "occupied_acting"
            )
            seat.last_verified_at = now
            if seat.occupancy_status != new_status:
                seat.occupancy_status = new_status
                updated += 1
            session.add(seat)
        elif seat.occupancy_status in _PRESERVED_OCCUPANCY_STATUSES:
            new_status = seat.occupancy_status
        elif former_positions:
            new_status = "confirmed_vacant"
            if seat.occupancy_status != new_status:
                seat.occupancy_status = new_status
                updated += 1
                session.add(seat)
        else:
            new_status = "incumbent_unknown"
            if seat.occupancy_status != new_status:
                seat.occupancy_status = new_status
                updated += 1
                session.add(seat)

        counts[new_status] = counts.get(new_status, 0) + 1

    counts["updated"] = updated
    session.commit()
    return counts


def seat_coverage_summary(session: Session) -> dict[str, Any]:
    """Return total seat coverage and 774-LGA chairmanship breakdown by occupancy_status."""
    seats = list(session.exec(select(OfficeSeat)))

    def _bucket_counts(items: list[OfficeSeat]) -> dict[str, int]:
        buckets = {status: 0 for status in _COVERAGE_BUCKETS}
        buckets["other"] = 0
        for s in items:
            if s.occupancy_status in buckets:
                buckets[s.occupancy_status] += 1
            else:
                buckets["other"] += 1
        return buckets

    total_counts = _bucket_counts(seats)
    lga_seats = [
        s for s in seats if s.branch == "local_government" or s.slug.startswith("chairman-")
    ]
    lga_counts = _bucket_counts(lga_seats)

    return {
        "total_seats": len(seats),
        **total_counts,
        "by_status": total_counts,
        "lga_chairmanships": {
            "total": len(lga_seats),
            "target": 774,
            **lga_counts,
            "by_status": lga_counts,
        },
    }


def seat_timeline(session: Session, seat_slug: str) -> dict[str, Any]:
    """Return ordered historical & current holders for a canonical seat slug plus vacancy state."""
    clean_slug = (seat_slug or "").strip()
    positions = sorted(
        list(session.exec(select(Position).where(Position.seat_slug == clean_slug))),
        key=_sort_key,
    )
    if not positions:
        return {"seat_slug": clean_slug, "institution": None, "holders": [], "is_vacant": False}

    off_ids = {p.official_id for p in positions}
    inst_ids = {p.institution_id for p in positions}
    officials = {o.id: o for o in session.exec(select(Official).where(Official.id.in_(list(off_ids))))}
    insts = {i.id: i for i in session.exec(select(Institution).where(Institution.id.in_(list(inst_ids))))}

    holders = []
    has_current = False
    for p in positions:
        off = officials.get(p.official_id)
        if not off:
            continue
        if p.ended_on is None and p.temporal_status == "current":
            has_current = True
        holders.append(
            {
                "position": p,
                "official": off,
                "institution": insts.get(p.institution_id),
                "tenure_days": _tenure_days(p),
                "is_acting": p.is_acting,
            }
        )

    primary_inst = insts.get(positions[-1].institution_id)
    return {
        "seat_slug": clean_slug,
        "institution": primary_inst,
        "holders": holders,
        "is_vacant": bool(holders) and not has_current,
    }


def predecessors_and_successors(session: Session, position: Position) -> dict[str, Any] | None:
    """Return immediate predecessor and successor for a Position carrying a canonical seat_slug."""
    if not position.seat_slug:
        return None
    timeline = seat_timeline(session, position.seat_slug)
    holders = timeline["holders"]
    idx = next((i for i, h in enumerate(holders) if h["position"].id == position.id), None)
    if idx is None:
        return None
    return {
        "seat_slug": position.seat_slug,
        "predecessor": holders[idx - 1] if idx > 0 else None,
        "successor": holders[idx + 1] if idx + 1 < len(holders) else None,
        "is_vacant": timeline["is_vacant"],
    }


def vacant_seats(session: Session) -> list[dict[str, Any]]:
    """Return confirmed vacant OfficeSeats plus unregistered seat_slugs with prior holders and no current holder."""
    seats = list(session.exec(select(OfficeSeat)))
    verified_officials = _verified_officials_map(session)
    by_seat_id, unregistered_by_slug = _collect_seat_positions(session, seats, verified_officials)

    confirmed_seats = [s for s in seats if s.occupancy_status == "confirmed_vacant"]
    inst_ids = {s.institution_id for s in confirmed_seats}
    unregistered_vacancies: list[tuple[str, Position]] = []

    for slug, plist in sorted(unregistered_by_slug.items()):
        has_current = any(p.ended_on is None and p.temporal_status == "current" for p in plist)
        if has_current:
            continue
        has_former = any(
            p.temporal_status in ("former", "historical") or p.ended_on is not None
            for p in plist
        )
        if not has_former:
            continue
        ordered = sorted(plist, key=_sort_key)
        last_pos = ordered[-1]
        unregistered_vacancies.append((slug, last_pos))
        inst_ids.add(last_pos.institution_id)

    insts = (
        {
            i.id: i
            for i in session.exec(select(Institution).where(Institution.id.in_(list(inst_ids))))
            if i.id is not None
        }
        if inst_ids
        else {}
    )

    vacancies: list[dict[str, Any]] = []
    for seat in confirmed_seats:
        linked = by_seat_id.get(seat.id, []) if seat.id is not None else []
        ordered = sorted(linked, key=_sort_key)
        last_pos = ordered[-1] if ordered else None
        last_off = verified_officials.get(last_pos.official_id) if last_pos else None
        vacancies.append(
            {
                "seat_slug": seat.slug,
                "title": seat.title,
                "institution": insts.get(seat.institution_id),
                "last_holder": last_off,
                "vacated_on": last_pos.ended_on if last_pos else None,
            }
        )

    for slug, last_pos in unregistered_vacancies:
        vacancies.append(
            {
                "seat_slug": slug,
                "title": last_pos.title,
                "institution": insts.get(last_pos.institution_id),
                "last_holder": verified_officials.get(last_pos.official_id),
                "vacated_on": last_pos.ended_on,
            }
        )

    vacancies.sort(key=lambda item: str(item["seat_slug"]))
    return vacancies
