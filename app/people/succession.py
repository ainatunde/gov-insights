"""Succession timelines, predecessor/successor lookup, and vacancy detection via Position.seat_slug."""
from __future__ import annotations

from collections import defaultdict
from datetime import date
from typing import Any

from sqlmodel import Session, select

from app.models import Institution, Official, Position, utcnow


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
    """Return all tracked seat_slugs that have prior holders and no current officeholder."""
    by_seat: dict[str, list[Position]] = defaultdict(list)
    for p in session.exec(select(Position).where(Position.seat_slug.is_not(None))):
        if p.seat_slug:
            by_seat[p.seat_slug].append(p)

    vacancies: list[dict[str, Any]] = []
    for slug, plist in sorted(by_seat.items()):
        has_current = any(p.ended_on is None and p.temporal_status == "current" for p in plist)
        if has_current:
            continue
        ordered = sorted(plist, key=_sort_key)
        last_pos = ordered[-1]
        last_off = session.get(Official, last_pos.official_id)
        inst = session.get(Institution, last_pos.institution_id)
        vacancies.append(
            {
                "seat_slug": slug,
                "title": last_pos.title,
                "institution": inst,
                "last_holder": last_off,
                "vacated_on": last_pos.ended_on,
            }
        )
    return vacancies
