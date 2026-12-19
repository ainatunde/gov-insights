"""Guardian integrity checks for gov-insights.

Checks:
1. `nigeria_lgas_complete`: all 6 zones, 37 states+FCT, and 774 LGAs are seeded.
2. `temporal_knowledge_graph_purity`: no uncorroborated Wikidata-only position is marked `current`.
3. `deceased_official_purity`: no official with `death_year` holds a `current` position.
4. `judicial_retirement_watch`: flags unconfirmed judicial tenures past statutory retirement age (70/65).
5. `relationship_evidence_coverage`: every `shown` OfficialRelation carries non-empty `evidence`.
6. `source_registry_health`: reports active sources and any recent fetch errors.
7. `seat_coverage_snapshot`: summarizes canonical `OfficeSeat` verification vs unknown/awaiting occupancy.
8. `enrichment_queue_health`: reports pending and failed `EnrichmentTask` queue items.
9. `scheduled_reports_freshness`: verifies scheduled Pro report edition count and recency (<=8 days).
10. `public_finance_and_electoral_integrity`: verifies non-empty `source_name` across finance/electoral tables and valid `completion_pct` range (0..100) on projects.
"""
from __future__ import annotations

from datetime import timezone
from typing import Any

from sqlmodel import Session, func, select

from app.models import (
    AdminRegion,
    BudgetAllocation,
    ElectionResult,
    EnrichmentTask,
    GeneratedReport,
    GovernmentProject,
    OfficeSeat,
    Official,
    OfficialRelation,
    Position,
    ProcurementAward,
    Source,
    utcnow,
)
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

    # 7. Canonical seat coverage snapshot
    total_seats = session.exec(select(func.count(OfficeSeat.id))).one()
    verified_or_acting = session.exec(
        select(func.count(OfficeSeat.id)).where(
            OfficeSeat.occupancy_status.in_(["occupied_verified", "occupied_acting"])
        )
    ).one()
    unknown_or_awaiting = session.exec(
        select(func.count(OfficeSeat.id)).where(
            OfficeSeat.occupancy_status.in_(["incumbent_unknown", "awaiting_verification"])
        )
    ).one()
    checks.append(
        {
            "id": "seat_coverage_snapshot",
            "status": "pass" if (total_seats > 0 and verified_or_acting > 0) else "warn",
            "detail": (
                f"{total_seats} canonical seat(s): {verified_or_acting} verified/acting, "
                f"{unknown_or_awaiting} unknown/awaiting verification"
            ),
        }
    )

    # 8. Enrichment queue health
    pending_tasks = session.exec(
        select(func.count(EnrichmentTask.id)).where(EnrichmentTask.status == "pending")
    ).one()
    failed_tasks = session.exec(
        select(func.count(EnrichmentTask.id)).where(EnrichmentTask.status == "failed")
    ).one()
    checks.append(
        {
            "id": "enrichment_queue_health",
            "status": "warn" if failed_tasks > 0 else "pass",
            "detail": f"{pending_tasks} pending, {failed_tasks} failed enrichment task(s)",
        }
    )

    # 9. Scheduled Pro reports freshness
    report_count = session.exec(select(func.count(GeneratedReport.id))).one()
    if report_count == 0:
        checks.append(
            {
                "id": "scheduled_reports_freshness",
                "status": "warn",
                "detail": "0 scheduled Pro report editions generated yet",
            }
        )
    else:
        latest_created_at = session.exec(select(func.max(GeneratedReport.created_at))).one()
        if latest_created_at is None:
            checks.append(
                {
                    "id": "scheduled_reports_freshness",
                    "status": "warn",
                    "detail": f"{report_count} report(s); latest creation timestamp unavailable",
                }
            )
        else:
            if latest_created_at.tzinfo is None:
                latest_created_at = latest_created_at.replace(tzinfo=timezone.utc)
            age_days = max(0, (utcnow() - latest_created_at).days)
            if age_days > 8:
                checks.append(
                    {
                        "id": "scheduled_reports_freshness",
                        "status": "warn",
                        "detail": f"{report_count} report(s); latest edition is {age_days}d old (>8d)",
                    }
                )
            else:
                checks.append(
                    {
                        "id": "scheduled_reports_freshness",
                        "status": "pass",
                        "detail": f"{report_count} report edition(s); latest generated {age_days}d ago",
                    }
                )

    # 10. Public finance and electoral data integrity
    budget_sources = list(session.exec(select(BudgetAllocation.source_name)))
    procurement_sources = list(session.exec(select(ProcurementAward.source_name)))
    project_rows = list(
        session.exec(select(GovernmentProject.source_name, GovernmentProject.completion_pct))
    )
    election_sources = list(session.exec(select(ElectionResult.source_name)))

    total_finance_electoral = (
        len(budget_sources)
        + len(procurement_sources)
        + len(project_rows)
        + len(election_sources)
    )
    unsourced_count = (
        sum(1 for src in budget_sources if not (src or "").strip())
        + sum(1 for src in procurement_sources if not (src or "").strip())
        + sum(1 for src, _ in project_rows if not (src or "").strip())
        + sum(1 for src in election_sources if not (src or "").strip())
    )
    out_of_range_projects = sum(
        1 for _, pct in project_rows if pct < 0 or pct > 100
    )
    finance_integrity_ok = unsourced_count == 0 and out_of_range_projects == 0
    checks.append(
        {
            "id": "public_finance_and_electoral_integrity",
            "status": "pass" if finance_integrity_ok else "warn",
            "detail": (
                f"{total_finance_electoral} finance/electoral record(s) "
                f"(budgets={len(budget_sources)}, procurement={len(procurement_sources)}, "
                f"projects={len(project_rows)}, elections={len(election_sources)}); "
                f"{unsourced_count} missing source_name, "
                f"{out_of_range_projects} project(s) with completion_pct outside 0-100"
            ),
        }
    )

    overall = "fail" if any(c["status"] == "fail" for c in checks) else (
        "warn" if any(c["status"] == "warn" for c in checks) else "pass"
    )
    return {"overall": overall, "checks": checks}
