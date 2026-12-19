"""End-to-end PostgreSQL 16 integration verification (Alembic + Seed + Phases 1-5)."""
from __future__ import annotations

import os
import subprocess
import sys
import uuid
from datetime import date, datetime, timezone
from pathlib import Path

import pytest
from sqlmodel import Session, create_engine, func, select

from app.alerts.service import (
    dispatch_alerts_for_recent_items,
    subscribe_watchlist,
    unsubscribe_by_token,
)
from app.analytics.finance import (
    electoral_history_summary,
    public_finance_summary,
    region_intelligence_profile,
)
from app.analytics.intelligence import ask_gov_insights, weekly_governance_changes
from app.analytics.velocity import trending_officials
from app.config import get_settings
from app.curation.civic_activities import extract_civic_activities_from_items
from app.curation.enrichment_queue import (
    discover_enrichment_gaps,
    process_enrichment_queue,
)
from app.curation.entity_linking import link_item_to_officials
from app.curation.public_finance import (
    ingest_budgets_csv,
    ingest_election_results_csv,
    ingest_procurement_csv,
    ingest_projects_csv,
)
from app.curation.wikidata_officials import upsert_wikidata_official
from app.guardian.checks import run_all_checks
from app.models import (
    ActivityEvent,
    AdminRegion,
    AlertEvent,
    AlertSubscription,
    BudgetAllocation,
    CuratedItem,
    CuratedItemOfficial,
    ElectionResult,
    EnrichmentTask,
    GeneratedReport,
    GovernmentProject,
    OfficeSeat,
    Official,
    Position,
    PositionEvidence,
    ProcurementAward,
    Source,
)
from app.people.succession import reconcile_seat_statuses
from app.reports.generator import generate_scheduled_reports
from app.seed import seed

PG_URL = os.getenv("POSTGRES_TEST_URL", "").strip()
pytestmark = pytest.mark.skipif(not PG_URL, reason="POSTGRES_TEST_URL not set")

REPO_ROOT = Path(__file__).resolve().parent.parent


def _run_alembic(args: list[str], database_url: str) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["DATABASE_URL"] = database_url
    return subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_postgres_alembic_full_cycle() -> None:
    """Verify Alembic upgrade head, check, downgrade -1, upgrade head, and check on PostgreSQL 16."""
    commands = [
        ["upgrade", "head"],
        ["check"],
        ["downgrade", "-1"],
        ["upgrade", "head"],
        ["check"],
    ]
    for cmd in commands:
        res = _run_alembic(cmd, PG_URL)
        assert res.returncode == 0, (
            f"alembic {' '.join(cmd)} failed (rc={res.returncode}):\n"
            f"STDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
        )


def test_postgres_seed_and_phase1_to_5_operations(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exercise seeding and Phases 1-5 end-to-end against live PostgreSQL 16."""
    monkeypatch.setenv("DATABASE_URL", PG_URL)
    monkeypatch.setenv("EVIDENCE_VAULT_ROOT", str(tmp_path))
    get_settings.cache_clear()

    pg_engine = create_engine(PG_URL, echo=False, pool_pre_ping=True)
    run_tag = uuid.uuid4().hex[:8]
    created_official_ids: list[int] = []
    created_position_ids: list[int] = []
    created_item_ids: list[int] = []
    created_sub_ids: list[int] = []
    created_budget_codes: list[str] = []
    created_proc_refs: list[str] = []
    created_project_slugs: list[str] = []
    created_report_ids: list[int] = []
    created_task_ids: list[int] = []

    try:
        with Session(pg_engine) as session:
            # --- Seeding & Idempotency ---
            first_seed = seed(session)
            assert first_seed["total_lgas"] == 774
            assert first_seed["total_seats"] == 817

            second_seed = seed(session)
            assert second_seed["zones_added"] == 0
            assert second_seed["states_added"] == 0
            assert second_seed["lgas_added"] == 0
            assert second_seed["institutions_added"] == 0
            assert second_seed["sources_added"] == 0
            assert second_seed["seats_added"] == 0
            assert second_seed["total_lgas"] == 774
            assert second_seed["total_seats"] == 817

            lga_count = session.exec(
                select(func.count(AdminRegion.id)).where(AdminRegion.kind == "lga")
            ).one()
            seat_count = session.exec(select(func.count(OfficeSeat.id))).one()
            assert lga_count == 774
            assert seat_count == 817

            lagos = session.exec(select(AdminRegion).where(AdminRegion.slug == "lagos")).one()
            assert lagos.id is not None
            gov_lagos_seat = session.exec(
                select(OfficeSeat).where(OfficeSeat.slug == "governor-lagos")
            ).one()
            assert gov_lagos_seat.id is not None
            rss_source = session.exec(
                select(Source).where(Source.slug == "premium-times-ng")
            ).one()
            assert rss_source.id is not None

            # --- Phase 1: Homonym QID disambiguation, PositionEvidence & seat reconciliation ---
            homonym_a = upsert_wikidata_official(
                session,
                {
                    "qid": "Q990001",
                    "name": "Ibrahim Danjuma",
                    "birth_year": 1962,
                    "birth_place": "Kano",
                },
            )
            homonym_b = upsert_wikidata_official(
                session,
                {
                    "qid": "Q990002",
                    "name": "Ibrahim Danjuma",
                    "birth_year": 1978,
                    "birth_place": "Ilorin",
                },
            )
            session.commit()
            assert homonym_a.id is not None and homonym_b.id is not None
            assert homonym_a.id != homonym_b.id
            assert homonym_a.slug != homonym_b.slug
            assert homonym_a.normalized_name == homonym_b.normalized_name
            assert homonym_a.publication_status == "verified"
            assert homonym_b.publication_status == "verified"
            created_official_ids.extend([homonym_a.id, homonym_b.id])

            gov_slug = f"pg-gov-lagos-{run_tag}"
            gov_official = Official(
                slug=gov_slug,
                name=f"Babajide Sanwo-Olu {run_tag}",
                normalized_name=f"babajide sanwo olu {run_tag}",
                state_region_id=lagos.id,
                party_slug="apc",
                publication_status="verified",
                active=True,
            )
            session.add(gov_official)
            session.flush()
            assert gov_official.id is not None
            created_official_ids.append(gov_official.id)

            gov_pos = Position(
                official_id=gov_official.id,
                institution_id=gov_lagos_seat.institution_id,
                seat_id=gov_lagos_seat.id,
                seat_slug=gov_lagos_seat.slug,
                title="Governor of Lagos State",
                branch="executive",
                mandate_kind="elected",
                started_on=date(2023, 5, 29),
                temporal_status="unknown",
                temporal_basis="knowledge_graph_only",
                source_name="Wikidata",
            )
            session.add(gov_pos)
            session.flush()
            assert gov_pos.id is not None
            created_position_ids.append(gov_pos.id)

            pos_evidence = PositionEvidence(
                position_id=gov_pos.id,
                source_name="Premium Times Nigeria",
                source_url=f"https://example.ng/news/gov-lagos-{run_tag}",
                excerpt=f"Governor of Lagos State {gov_official.name} presented the Lagos budget bill.",
                stance="corroborates_current",
                published_at=datetime.now(timezone.utc),
            )
            session.add(pos_evidence)

            item = CuratedItem(
                source_id=rss_source.id,
                title=f"Governor of Lagos State {gov_official.name} signs budget appropriation bill",
                url=f"https://example.ng/news/pg-budget-bill-{run_tag}",
                publisher_domain="example.ng",
                summary="Lagos State Government infrastructure budget bill passed into law.",
                published_at=datetime.now(timezone.utc),
            )
            session.add(item)
            session.flush()
            assert item.id is not None
            created_item_ids.append(item.id)

            links = link_item_to_officials(session, item)
            assert any(lnk.official_id == gov_official.id for lnk in links)
            session.commit()

            session.refresh(gov_pos)
            assert gov_pos.temporal_status == "current"
            assert gov_pos.temporal_basis == "corroborated"
            ev_rows = list(
                session.exec(
                    select(PositionEvidence).where(
                        PositionEvidence.position_id == gov_pos.id,
                        PositionEvidence.stance == "corroborates_current",
                    )
                )
            )
            assert len(ev_rows) >= 1

            reconcile_summary = reconcile_seat_statuses(session)
            assert reconcile_summary["total"] == 817
            assert reconcile_summary["occupied_verified"] >= 1
            session.refresh(gov_lagos_seat)
            assert gov_lagos_seat.occupancy_status == "occupied_verified"

            # --- Phase 2: Autonomous enrichment gap discovery & queue processing ---
            task_ids_before = {
                tid for tid in session.exec(select(EnrichmentTask.id)) if tid is not None
            }
            gap_stats = discover_enrichment_gaps(session, limit=20)
            assert gap_stats["created"] >= 1 or gap_stats["skipped_existing"] >= 1
            task_ids_after = {
                tid for tid in session.exec(select(EnrichmentTask.id)) if tid is not None
            }
            created_task_ids.extend(sorted(task_ids_after - task_ids_before))

            queue_stats = process_enrichment_queue(session, limit=5)
            assert queue_stats["processed"] >= 1

            # --- Phase 3: Civic activities, velocity, governance changes, Ask Gov Insights ---
            act_stats = extract_civic_activities_from_items(session)
            assert act_stats["scanned"] >= 1
            assert act_stats["created"] + act_stats["skipped_duplicate"] >= 1

            trending = trending_officials(session)
            assert isinstance(trending, list)
            assert any(entry["official"]["id"] == gov_official.id for entry in trending)

            changes = weekly_governance_changes(session)
            assert isinstance(changes, dict)
            assert "recent_appointments_and_moves" in changes["what_changed"]

            # --- Phase 5 CSV ingestion before Ask Gov Insights budget query ---
            budget_code_1 = f"PG-LAG-WRK-{run_tag}"
            budget_code_2 = f"PG-LAG-HLT-{run_tag}"
            created_budget_codes.extend([budget_code_1, budget_code_2])
            budgets_csv = (
                "fiscal_year,institution,state,lga,sector,budget_code,title,allocated_ngn,released_ngn,expended_ngn,source_name,source_url\n"
                f"2025,Federal Ministry of Works,Lagos,,infrastructure,{budget_code_1},Lagos Coastal Arterial Road {run_tag},NGN 2B,NGN 1.6B,NGN 1.5B,Lagos Budget Office,https://lagosbudget.gov.ng/{run_tag}/1\n"
                f"2025,Federal Ministry of Health and Social Welfare,Lagos,,health,{budget_code_2},Lagos Primary Health Upgrade {run_tag},NGN 500M,NGN 400M,NGN 250M,Lagos Budget Office,https://lagosbudget.gov.ng/{run_tag}/2\n"
            )
            b_stats = ingest_budgets_csv(session, budgets_csv)
            assert b_stats["created"] == 2
            assert b_stats["errors"] == []

            proc_ref = f"PG-PROC-{run_tag}"
            created_proc_refs.append(proc_ref)
            procurement_csv = (
                "reference_code,title,institution,state,lga,contractor_name,contractor_rc_number,amount_ngn,award_date,procurement_method,status,source_name,source_url\n"
                f"{proc_ref},Lagos Corridor Rehabilitation {run_tag},Federal Ministry of Works,Lagos,,Julius Berger Nigeria Plc,RC-6852,NGN 1.8B,2025-03-15,open_competitive,awarded,Lagos PPA,https://lagosppa.gov.ng/{run_tag}\n"
            )
            p_stats = ingest_procurement_csv(session, procurement_csv)
            assert p_stats["created"] == 1
            assert p_stats["errors"] == []

            proj_slug = f"pg-lagos-rail-spur-{run_tag}"
            created_project_slugs.append(proj_slug)
            projects_csv = (
                "slug,title,sector,institution,state,lga,fiscal_year,budgeted_ngn,disbursed_ngn,completion_pct,status,contractor_name,announced_on,source_name,source_url\n"
                f"{proj_slug},Lagos Rail Feeder Spur {run_tag},transport,Federal Ministry of Works,Lagos,,2025,NGN 1B,NGN 700M,25,stalled,Coastline Civic Contractors Ltd,2025-01-15,Tracka NG,https://tracka.ng/{run_tag}\n"
            )
            proj_stats = ingest_projects_csv(session, projects_csv)
            assert proj_stats["created"] == 1
            assert proj_stats["errors"] == []

            elections_csv = (
                "election_year,election_date,election_kind,state,lga,constituency,seat_slug,candidate_name,party,votes,vote_share_pct,is_winner,turnout_pct,disputed,source_name,source_url\n"
                f"2019,2019-03-09,gubernatorial,Lagos,,Lagos State {run_tag},governor-lagos,Jimi Agbaje {run_tag},PDP,800000,52.0,true,32.5,false,INEC Election Results,https://inecnigeria.org/2019/{run_tag}\n"
                f"2023,2023-03-18,gubernatorial,Lagos,,Lagos State {run_tag},governor-lagos,{gov_official.name},APC,762134,55.4,true,27.1,false,INEC Election Results,https://inecnigeria.org/2023/{run_tag}\n"
            )
            el_stats = ingest_election_results_csv(session, elections_csv)
            assert el_stats["created"] == 2
            assert el_stats["errors"] == []

            ask_budget = ask_gov_insights(session, "budget")
            assert ask_budget["intent"] == "public_finance"
            assert ask_budget["facts"]

            ask_gov = ask_gov_insights(session, "Governor of Lagos")
            assert ask_gov["facts"]
            assert any(gov_official.name in str(f) for f in ask_gov["facts"])

            # --- Phase 4: Watchlist alerts & scheduled Pro PDF reports ---
            sub = subscribe_watchlist(
                session,
                region_id=lagos.id,
                keyword="budget",
                email=f"pg-alert-{run_tag}@example.ng",
            )
            assert sub.id is not None and sub.unsubscribe_token
            created_sub_ids.append(sub.id)

            dispatch_stats = dispatch_alerts_for_recent_items(session)
            assert dispatch_stats["queued"] >= 1

            assert unsubscribe_by_token(session, sub.unsubscribe_token) is True
            session.refresh(sub)
            assert sub.active is False

            report_ids_before = {
                rid for rid in session.exec(select(GeneratedReport.id)) if rid is not None
            }
            rep_first = generate_scheduled_reports(session, cadence="weekly")
            assert rep_first["cadence"] == "weekly"
            assert len(rep_first["report_types"]) >= 1
            assert rep_first["generated"] + rep_first["reused"] == len(rep_first["report_types"])
            report_ids_after = {
                rid for rid in session.exec(select(GeneratedReport.id)) if rid is not None
            }
            created_report_ids.extend(sorted(report_ids_after - report_ids_before))

            rep_second = generate_scheduled_reports(session, cadence="weekly")
            assert rep_second["generated"] == 0
            assert rep_second["reused"] == len(rep_second["report_types"])

            # --- Phase 5: Finance, Electoral, Region Intelligence, Guardian ---
            fin = public_finance_summary(session, fiscal_year=2025, region_slug="lagos")
            assert fin["totals"]["allocated_ngn"] >= 2_500_000_000.0
            assert fin["totals"]["procurement_count"] >= 1
            assert fin["totals"]["projects_count"] >= 1
            assert any(alert["slug"] == proj_slug for alert in fin["delivery_gap_alerts"])

            elect = electoral_history_summary(session, region_slug="lagos")
            assert elect["total_results"] >= 2
            assert any(
                shift["constituency"] == f"Lagos State {run_tag}"
                and shift["from_party"] == "pdp"
                and shift["to_party"] == "apc"
                for shift in elect["party_shifts"]
            )

            profile = region_intelligence_profile(session, "lagos")
            assert profile is not None
            assert profile["region"]["slug"] == "lagos"
            assert profile["seat_coverage"]["total"] >= 1

            guardian = run_all_checks(session)
            assert guardian["overall"] == "pass", f"Guardian checks failed/warned: {guardian}"
            assert len(guardian["checks"]) == 10
    finally:
        # Clean up test-inserted records in reverse FK order so re-runs stay clean
        with Session(pg_engine) as cleanup:
            if created_sub_ids:
                for ev in cleanup.exec(
                    select(AlertEvent).where(AlertEvent.subscription_id.in_(created_sub_ids))
                ):
                    cleanup.delete(ev)
                for sub in cleanup.exec(
                    select(AlertSubscription).where(AlertSubscription.id.in_(created_sub_ids))
                ):
                    cleanup.delete(sub)
            if created_report_ids:
                for rep in cleanup.exec(
                    select(GeneratedReport).where(GeneratedReport.id.in_(created_report_ids))
                ):
                    cleanup.delete(rep)
            if created_task_ids:
                for t in cleanup.exec(
                    select(EnrichmentTask).where(EnrichmentTask.id.in_(created_task_ids))
                ):
                    cleanup.delete(t)
            for el in cleanup.exec(
                select(ElectionResult).where(ElectionResult.constituency == f"Lagos State {run_tag}")
            ):
                cleanup.delete(el)
            if created_project_slugs:
                for proj in cleanup.exec(
                    select(GovernmentProject).where(GovernmentProject.slug.in_(created_project_slugs))
                ):
                    cleanup.delete(proj)
            if created_proc_refs:
                for award in cleanup.exec(
                    select(ProcurementAward).where(ProcurementAward.reference_code.in_(created_proc_refs))
                ):
                    cleanup.delete(award)
            if created_budget_codes:
                for b in cleanup.exec(
                    select(BudgetAllocation).where(BudgetAllocation.budget_code.in_(created_budget_codes))
                ):
                    cleanup.delete(b)
            if created_item_ids:
                for lnk in cleanup.exec(
                    select(CuratedItemOfficial).where(CuratedItemOfficial.item_id.in_(created_item_ids))
                ):
                    cleanup.delete(lnk)
                for item in cleanup.exec(
                    select(CuratedItem).where(CuratedItem.id.in_(created_item_ids))
                ):
                    cleanup.delete(item)
            if created_official_ids:
                for act in cleanup.exec(
                    select(ActivityEvent).where(ActivityEvent.official_id.in_(created_official_ids))
                ):
                    cleanup.delete(act)
            if created_position_ids:
                for pe in cleanup.exec(
                    select(PositionEvidence).where(PositionEvidence.position_id.in_(created_position_ids))
                ):
                    cleanup.delete(pe)
                for pos in cleanup.exec(
                    select(Position).where(Position.id.in_(created_position_ids))
                ):
                    cleanup.delete(pos)
            if created_official_ids:
                for off in cleanup.exec(
                    select(Official).where(Official.id.in_(created_official_ids))
                ):
                    cleanup.delete(off)
            cleanup.commit()
        pg_engine.dispose()
        get_settings.cache_clear()
