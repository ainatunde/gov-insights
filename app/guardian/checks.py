"""Guardian integrity checks for gov-insights.

Checks:
1. `nigeria_lgas_complete`: all 6 zones, 37 states+FCT, and 774 LGAs are seeded.
2. `temporal_knowledge_graph_purity`: no uncorroborated Wikidata-only position is marked `current`.
3. `deceased_official_purity`: no official with `death_year` holds a `current` position.
4. `judicial_retirement_watch`: flags unconfirmed judicial tenures past statutory retirement age (70/65).
5. `relationship_evidence_coverage`: every `shown` OfficialRelation carries non-empty `evidence`.
6. `source_registry_health`: reports active sources and any recent fetch errors.
"""
from __future__ import annotations

from typing import Any

from sqlmodel import Session, func, select

from app.models import AdminRegion, Official, OfficialRelation, Position, Source
from app.people.temporal import is_knowledge_graph, judicial_retirement_alerts


def run_all_checks(session: Session) -> dict[str, Any]:
    checks: list[dict[str, Any]] = []

    # 1. 774 LGAs completeness
    lga_count = session.exec(select(func.count(AdminRegion.id)).where(AdminRegion.kind == "lga")).one()
    state_count = session.exec(select(func.count(AdminRegion.id)).where(AdminRegion.kind == "state")).one()
    checks.append(
        {
            "id": "nigeria_lgas_complete",
            "status": "pass" if (lga_count == 774 and state_count == 37) else "warn",
            "detail": f"{state_count}/37 states+FCT, {lga_count}/774 LGAs seeded",
        }
    )

    # 2. Knowledge graph positions marked current without corroboration
    bad_kg = 0
    for pos in session.exec(select(Position).where(Position.temporal_status == "current")):
        if is_knowledge_graph(pos.source_name) and pos.temporal_basis != "corroborated":
            bad_kg += 1
    checks.append(
        {
            "id": "temporal_knowledge_graph_purity",
            "status": "pass" if bad_kg == 0 else "fail",
            "detail": f"{bad_kg} uncorroborated Wikidata positions marked current",
        }
    )

    # 3. Deceased officials holding current positions
    dead_ids = {o.id for o in session.exec(select(Official).where(Official.death_year.is_not(None))) if o.id is not None}
    dead_current = 0
    if dead_ids:
        dead_current = session.exec(
            select(func.count(Position.id)).where(
                Position.official_id.in_(list(dead_ids)),
                Position.temporal_status == "current",
            )
        ).one()
    checks.append(
        {
            "id": "deceased_official_purity",
            "status": "pass" if dead_current == 0 else "fail",
            "detail": f"{dead_current} current positions on deceased officials",
        }
    )

    # 4. Judicial statutory retirement watch
    retirements = judicial_retirement_alerts(session)
    checks.append(
        {
            "id": "judicial_retirement_watch",
            "status": "pass" if not retirements else "warn",
            "detail": f"{len(retirements)} judge(s) at or above statutory retirement age need verification",
        }
    )

    # 5. Relationship evidence coverage
    missing_ev = session.exec(
        select(func.count(OfficialRelation.id)).where(
            OfficialRelation.status == "shown",
            OfficialRelation.evidence.in_(["", "{}", "[]"]),
        )
    ).one()
    checks.append(
        {
            "id": "relationship_evidence_coverage",
            "status": "pass" if missing_ev == 0 else "warn",
            "detail": f"{missing_ev} shown relationship(s) missing evidence payload",
        }
    )

    # 6. Source health
    errored = session.exec(
        select(func.count(Source.id)).where(Source.active == True, Source.last_error.is_not(None))  # noqa: E712
    ).one()
    active_sources = session.exec(select(func.count(Source.id)).where(Source.active == True)).one()  # noqa: E712
    checks.append(
        {
            "id": "source_registry_health",
            "status": "pass" if errored == 0 else "warn",
            "detail": f"{active_sources} active sources, {errored} with recent errors",
        }
    )

    overall = "fail" if any(c["status"] == "fail" for c in checks) else (
        "warn" if any(c["status"] == "warn" for c in checks) else "pass"
    )
    return {"overall": overall, "checks": checks}
