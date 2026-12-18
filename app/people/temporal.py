"""Temporal status classification for roles & statutory judicial retirement checks.

Adapted directly from tv-insights/app/people/temporal.py:
- `ended_on is None` never implies a role is current if the only source is a knowledge graph (Wikidata).
- Public "currently in office" surfaces MUST filter with `current_clause()`.
"""
from __future__ import annotations

import re
from collections import defaultdict
from datetime import date
from typing import Any

import sqlalchemy as sa
from sqlmodel import Session, select

from app.models import Institution, Official, Position, PositionEvidence

KNOWLEDGE_GRAPH = re.compile(r"^\s*(?:wikidata|wikipedia)\b", re.I)
FOUNDING = re.compile(r"^\s*(?:co[- ]?)?found(?:er|ing [a-z ]+|ed)\s*$", re.I)
DECEASED_BASIS = "deceased"
STICKY_BASES = frozenset({"owner", DECEASED_BASIS})

# Constitution of the Federal Republic of Nigeria (Fifth Alteration) Act, 2023
# harmonized judicial retirement age to 70 across all superior courts of record
# (Supreme Court, Court of Appeal, Federal High Court, NICN, State/FCT High Courts).
STATUTORY_JUDICIAL_RETIREMENT_AGE = 70
STATUTORY_JUDICIAL_BASIS = "Constitution of the Federal Republic of Nigeria (Fifth Alteration) Act, 2023"
APPELLATE_COURTS = ("supreme court of nigeria", "court of appeal of nigeria", "court of appeal")


def current_clause():
    """SQL condition for roles verified as currently held."""
    return sa.and_(Position.ended_on.is_(None), Position.temporal_status == "current")  # type: ignore[union-attr]


def is_knowledge_graph(source_name: str | None) -> bool:
    return bool(KNOWLEDGE_GRAPH.match(source_name or ""))


def classify(position: Position, *, corroborated: bool, deceased: bool = False) -> tuple[str, str]:
    """Compute `(temporal_status, temporal_basis)` from position facts and corroboration."""
    if position.ended_on is not None:
        return "former", "end_date"
    if deceased:
        return "historical", DECEASED_BASIS
    if FOUNDING.match(position.title or "") and is_knowledge_graph(position.source_name):
        return "historical", "founding"
    if is_knowledge_graph(position.source_name):
        return ("current", "corroborated") if corroborated else ("unknown", "knowledge_graph_only")
    return "current", "source"


def mark_deceased(session: Session, official_id: int) -> int:
    """When an official has a recorded death year, mark all open positions as historical."""
    count = 0
    for pos in session.exec(select(Position).where(Position.official_id == official_id, Position.ended_on.is_(None))):
        if pos.temporal_basis != "owner" and (pos.temporal_status, pos.temporal_basis) != ("historical", DECEASED_BASIS):
            pos.temporal_status, pos.temporal_basis = "historical", DECEASED_BASIS
            session.add(pos)
            count += 1
    return count


def reconcile(session: Session) -> dict[str, Any]:
    """Re-classify all positions based on corroboration and death records."""
    officials = {o.id: o for o in session.exec(select(Official))}
    positions = list(session.exec(select(Position)))

    backed: dict[tuple[int, int], bool] = defaultdict(bool)
    for pos in positions:
        if pos.ended_on is None and not is_knowledge_graph(pos.source_name):
            backed[(pos.official_id, pos.institution_id)] = True

    corroborated_pos_ids: set[int] = set()
    former_pos_ids: set[int] = set()
    for ev in session.exec(select(PositionEvidence)):
        if ev.stance == "corroborates_current":
            corroborated_pos_ids.add(ev.position_id)
        elif ev.stance == "confirms_former":
            former_pos_ids.add(ev.position_id)
    durable_corroborated_ids = corroborated_pos_ids - former_pos_ids

    changed: dict[str, int] = defaultdict(int)
    for pos in positions:
        if pos.temporal_basis in STICKY_BASES:
            continue
        official = officials.get(pos.official_id)
        deceased = bool(official and official.death_year is not None)
        corroborated = backed[(pos.official_id, pos.institution_id)] or (
            pos.id is not None and pos.id in durable_corroborated_ids
        )
        status, basis = classify(pos, corroborated=corroborated, deceased=deceased)
        if pos.temporal_status != status or pos.temporal_basis != basis:
            pos.temporal_status = status
            pos.temporal_basis = basis
            session.add(pos)
            changed[status] += 1

    session.commit()
    return {"total": len(positions), "changed": dict(changed)}


def judicial_retirement_alerts(session: Session, *, as_of_year: int | None = None) -> list[dict[str, Any]]:
    """Flag unconfirmed/current judicial positions whose holder is past statutory retirement age."""
    year = as_of_year or date.today().year
    insts = {i.id: i for i in session.exec(select(Institution).where(Institution.kind == "judiciary"))}
    if not insts:
        return []
    officials = {o.id: o for o in session.exec(select(Official))}
    alerts: list[dict[str, Any]] = []

    rows = session.exec(
        select(Position).where(
            Position.institution_id.in_(list(insts)),
            Position.ended_on.is_(None),
            Position.temporal_status.in_(["current", "unknown"]),
        )
    )
    for pos in rows:
        official = officials.get(pos.official_id)
        inst = insts.get(pos.institution_id)
        if not official or not inst or not official.birth_year:
            continue
        age = year - official.birth_year
        limit = STATUTORY_JUDICIAL_RETIREMENT_AGE
        if age >= limit:
            alerts.append(
                {
                    "official_id": official.id,
                    "official_name": official.name,
                    "institution_name": inst.name,
                    "position_id": pos.id,
                    "title": pos.title,
                    "age": age,
                    "statutory_limit": limit,
                    "statutory_basis": STATUTORY_JUDICIAL_BASIS,
                    "temporal_status": pos.temporal_status,
                }
            )
    return alerts
