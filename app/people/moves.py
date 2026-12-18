"""Transactional OfficeMove submission, approval, and rejection workflow."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from sqlmodel import Session, select

from app.models import Institution, OfficeMove, OfficeSeat, Official, Position, utcnow
from app.people.succession import reconcile_seat_statuses
from app.people.temporal import is_knowledge_graph


class MoveError(ValueError):
    """Raised when an OfficeMove cannot be submitted or reviewed."""


@dataclass
class MoveInput:
    official_id: int
    to_institution_id: int | None
    to_title: str | None
    to_seat_slug: str | None = None
    to_is_acting: bool = False
    to_branch: str = "executive"
    to_mandate_kind: str = "appointed"
    move_kind: str = "appointment"
    from_position_id: int | None = None
    effective_on: date | None = None
    source_name: str = ""
    source_url: str | None = None
    source_excerpt: str | None = None
    origin: str = "operator"
    evidence_kind: str = "operator"
    auto_approve: bool = False


def submit_move(session: Session, data: MoveInput) -> OfficeMove:
    """Create a pending (or verified auto-approved) OfficeMove."""
    if not data.source_name.strip():
        raise MoveError("source_name is required")
    official = session.get(Official, data.official_id)
    if not official:
        raise MoveError(f"Official {data.official_id} not found")
    if data.to_institution_id is not None and not session.get(Institution, data.to_institution_id):
        raise MoveError(f"Institution {data.to_institution_id} not found")

    if data.auto_approve and not (data.source_url and (data.source_excerpt or data.origin == "operator")):
        raise MoveError("auto_approve requires source_url and source_excerpt for extracted moves")

    move = OfficeMove(
        official_id=data.official_id,
        from_position_id=data.from_position_id,
        to_institution_id=data.to_institution_id,
        to_title=data.to_title,
        to_seat_slug=data.to_seat_slug,
        to_is_acting=data.to_is_acting,
        to_branch=data.to_branch,
        to_mandate_kind=data.to_mandate_kind,
        move_kind=data.move_kind,
        effective_on=data.effective_on,
        source_name=data.source_name.strip(),
        source_url=data.source_url,
        source_excerpt=data.source_excerpt,
        origin=data.origin,
        evidence_kind=data.evidence_kind,
        status="pending",
    )
    session.add(move)
    session.flush()

    if data.auto_approve:
        return approve_move(session, move.id, auto=True)
    session.commit()
    session.refresh(move)
    return move


def approve_move(session: Session, move_id: int, *, note: str | None = None, auto: bool = False) -> OfficeMove:
    """Approve an OfficeMove once, closing any predecessor position and opening a new Position."""
    move = session.get(OfficeMove, move_id)
    if not move:
        raise MoveError(f"Move {move_id} not found")
    if move.status != "pending":
        raise MoveError(f"Move {move_id} already {move.status}")

    if move.from_position_id is not None:
        old_pos = session.get(Position, move.from_position_id)
        if old_pos and old_pos.ended_on is None:
            old_pos.ended_on = move.effective_on or utcnow().date()
            old_pos.temporal_status = "former"
            old_pos.temporal_basis = "end_date"
            session.add(old_pos)

    if move.to_institution_id is not None and move.to_title:
        official = session.get(Official, move.official_id)
        deceased = bool(official and official.death_year is not None)
        if deceased:
            t_status, t_basis = "historical", "deceased"
        elif is_knowledge_graph(move.source_name):
            t_status, t_basis = "unknown", "knowledge_graph_only"
        else:
            t_status, t_basis = "current", "operator" if move.origin == "operator" else "source"

        existing = session.exec(
            select(Position).where(
                Position.official_id == move.official_id,
                Position.institution_id == move.to_institution_id,
                Position.title == move.to_title,
                Position.ended_on.is_(None),
            )
        ).first()
        if existing:
            if not is_knowledge_graph(move.source_name) and existing.temporal_status == "unknown":
                existing.temporal_status = "current"
                existing.temporal_basis = "corroborated"
            existing.last_confirmed_at = utcnow()
            session.add(existing)
            move.resulting_position_id = existing.id
        else:
            seat_obj = (
                session.exec(select(OfficeSeat).where(OfficeSeat.slug == move.to_seat_slug)).first()
                if move.to_seat_slug
                else None
            )
            pos = Position(
                official_id=move.official_id,
                institution_id=move.to_institution_id,
                seat_id=seat_obj.id if seat_obj else None,
                title=move.to_title,
                seat_slug=move.to_seat_slug,
                is_acting=move.to_is_acting,
                branch=move.to_branch or "executive",
                mandate_kind=move.to_mandate_kind or "appointed",
                started_on=move.effective_on,
                temporal_status=t_status,
                temporal_basis=t_basis,
                source_name=move.source_name,
                source_url=move.source_url,
                last_confirmed_at=utcnow(),
            )
            session.add(pos)
            session.flush()
            move.resulting_position_id = pos.id

    move.status = "approved"
    move.auto_approved = auto
    move.reviewed_at = utcnow()
    move.review_note = note
    session.add(move)
    session.commit()
    reconcile_seat_statuses(session)
    session.refresh(move)
    return move


def reject_move(session: Session, move_id: int, *, note: str | None = None) -> OfficeMove:
    move = session.get(OfficeMove, move_id)
    if not move:
        raise MoveError(f"Move {move_id} not found")
    if move.status != "pending":
        raise MoveError(f"Move {move_id} already {move.status}")
    move.status = "rejected"
    move.reviewed_at = utcnow()
    move.review_note = note
    session.add(move)
    session.commit()
    session.refresh(move)
    return move
