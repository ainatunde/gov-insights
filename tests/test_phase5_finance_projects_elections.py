"""Phase 5 tests: public finance, procurement, projects, elections, region intelligence, and routes."""
from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from app.analytics.finance import (
    electoral_history_summary,
    public_finance_summary,
    region_intelligence_profile,
)
from app.analytics.intelligence import ask_gov_insights
from app.auth.entitlements import SUBSCRIBER_KEY_HEADER, Feature, create_subscriber_key
from app.config import get_settings
from app.curation.public_finance import (
    _parse_ngn,
    ingest_budgets_csv,
    ingest_election_results_csv,
    ingest_procurement_csv,
    ingest_projects_csv,
)
from app.guardian.checks import run_all_checks
from app.models import (
    AdminRegion,
    BudgetAllocation,
    ElectionResult,
    GovernmentProject,
    OfficeSeat,
    Official,
    Position,
    ProcurementAward,
)
from app.reports.generator import REPORT_CATALOG, required_feature_for_report
from app.web.ratelimit import reset_rate_limits


@pytest.fixture(autouse=True)
def _clear_rate_limits():
    reset_rate_limits()
    yield
    reset_rate_limits()


def _assert_light_theme(html: str) -> None:
    assert "bg-slate-50" in html
    for forbidden in ("bg-slate-950", "bg-gray-900", "bg-zinc-950", "dark:"):
        assert forbidden not in html


def _make_official(
    session: Session,
    *,
    slug: str,
    name: str,
    state_region_id: int | None = None,
    lga_region_id: int | None = None,
    party_slug: str | None = None,
    publication_status: str = "verified",
) -> Official:
    off = Official(
        slug=slug,
        name=name,
        normalized_name=name.lower(),
        state_region_id=state_region_id,
        lga_region_id=lga_region_id,
        party_slug=party_slug,
        publication_status=publication_status,
        active=True,
    )
    session.add(off)
    session.flush()
    return off


def _seed_phase5_data(session: Session) -> dict[str, object]:
    """Seed realistic Phase 5 budgets, procurement, projects, elections, and officials for Lagos."""
    lagos = session.exec(select(AdminRegion).where(AdminRegion.slug == "lagos")).one()
    lagos_lga = session.exec(
        select(AdminRegion)
        .where(AdminRegion.kind == "lga", AdminRegion.parent_id == lagos.id)
        .order_by(AdminRegion.name)
    ).first()
    assert lagos.id is not None
    assert lagos_lga is not None and lagos_lga.id is not None

    gov_lagos_seat = session.exec(
        select(OfficeSeat).where(OfficeSeat.slug == "governor-lagos")
    ).one()
    lga_chair_seat = session.exec(
        select(OfficeSeat).where(OfficeSeat.slug == f"chairman-{lagos_lga.slug}")
    ).one()

    verified_gov = _make_official(
        session,
        slug="babajide-sanwo-olu-test",
        name="Babajide Sanwo-Olu",
        state_region_id=lagos.id,
        party_slug="apc",
        publication_status="verified",
    )
    verified_chair = _make_official(
        session,
        slug="lagos-lga-chair-verified",
        name="Tunde Balogun",
        state_region_id=lagos.id,
        lga_region_id=lagos_lga.id,
        party_slug="apc",
        publication_status="verified",
    )
    pending_official = _make_official(
        session,
        slug="lagos-pending-official",
        name="Unverified Nominee",
        state_region_id=lagos.id,
        lga_region_id=lagos_lga.id,
        party_slug="pdp",
        publication_status="pending",
    )

    session.add_all(
        [
            Position(
                official_id=verified_gov.id,
                institution_id=gov_lagos_seat.institution_id,
                seat_id=gov_lagos_seat.id,
                seat_slug=gov_lagos_seat.slug,
                title="Governor of Lagos State",
                branch="executive",
                started_on=date(2023, 5, 29),
                temporal_status="current",
                temporal_basis="source",
                source_name="Lagos State Government",
                source_url="https://lagosstate.gov.ng",
            ),
            Position(
                official_id=verified_chair.id,
                institution_id=lga_chair_seat.institution_id,
                seat_id=lga_chair_seat.id,
                seat_slug=lga_chair_seat.slug,
                title=f"Chairman, {lagos_lga.name}",
                branch="local_government",
                started_on=date(2021, 7, 27),
                temporal_status="current",
                temporal_basis="source",
                source_name="LASIEC",
                source_url="https://lasiec.gov.ng",
            ),
            Position(
                official_id=pending_official.id,
                institution_id=lga_chair_seat.institution_id,
                seat_id=lga_chair_seat.id,
                seat_slug=lga_chair_seat.slug,
                title="Pending Caretaker Member",
                branch="local_government",
                started_on=date(2024, 1, 1),
                temporal_status="current",
                temporal_basis="source",
                source_name="Unverified Tip",
            ),
        ]
    )
    gov_lagos_seat.occupancy_status = "occupied_verified"
    lga_chair_seat.occupancy_status = "occupied_verified"
    session.add_all([gov_lagos_seat, lga_chair_seat])
    session.commit()

    budgets_csv = (
        "fiscal_year,institution,state,lga,sector,budget_code,title,allocated_ngn,released_ngn,expended_ngn,source_name,source_url\n"
        "2025,Lagos State Ministry of Works,Lagos,,infrastructure,LAG-WRK-2025,Lagos State Arterial Roads,NGN 2B,NGN 1.6B,NGN 1.5B,Lagos Budget Office,https://lagosbudget.gov.ng/2025\n"
        f"2025,{lagos_lga.name} Local Government Council,Lagos,{lagos_lga.name},health,LGA-HLT-2025,{lagos_lga.name} Primary Health Upgrade,NGN 500M,NGN 400M,NGN 250M,Lagos Budget Office,https://lagosbudget.gov.ng/lga-2025\n"
    )
    procurement_csv = (
        "reference_code,title,institution,state,lga,contractor_name,contractor_rc_number,amount_ngn,award_date,procurement_method,status,source_name,source_url\n"
        "LAG-PROC-001,Fourth Mainland Bridge Design Phase,Lagos State Ministry of Works,Lagos,,Julius Berger Nigeria Plc,RC-6852,NGN 1.8B,2025-03-15,open_competitive,awarded,Lagos PPA,https://lagosppa.gov.ng/001\n"
        f"LAG-PROC-002,{lagos_lga.name} Solar Water Boreholes,{lagos_lga.name} Local Government Council,Lagos,{lagos_lga.name},Coastline Civic Contractors Ltd,RC-112233,NGN 450M,2025-04-20,restricted,ongoing,Lagos PPA,https://lagosppa.gov.ng/002\n"
    )
    projects_csv = (
        "slug,title,sector,institution,state,lga,fiscal_year,budgeted_ngn,disbursed_ngn,completion_pct,status,contractor_name,announced_on,source_name,source_url\n"
        "lagos-stalled-rail-spur,Lagos Badagry Rail Feeder Spur,transport,Lagos State Ministry of Works,Lagos,,2025,NGN 1B,NGN 400M,25,stalled,Coastline Civic Contractors Ltd,2025-01-15,Tracka NG,https://tracka.ng/lagos-rail\n"
        f"lagos-lga-clinic-gap,{lagos_lga.name} Maternal Clinic Expansion,health,{lagos_lga.name} Local Government Council,Lagos,{lagos_lga.name},2025,NGN 600M,NGN 450M,20,in_progress,Apex Medical Builders Ltd,2025-02-10,Tracka NG,https://tracka.ng/lga-clinic\n"
        "lagos-healthy-school-block,Lagos Model School Rehabilitation,education,Lagos State Ministry of Education,Lagos,,2025,NGN 300M,NGN 270M,90,completed,EduBuild Nigeria Ltd,2025-02-20,Tracka NG,https://tracka.ng/lagos-school\n"
    )
    elections_csv = (
        "election_year,election_date,election_kind,state,lga,constituency,seat_slug,candidate_name,party,votes,vote_share_pct,is_winner,turnout_pct,disputed,source_name,source_url\n"
        "2019,2019-03-09,gubernatorial,Lagos,,Lagos State,governor-lagos,Jimi Agbaje,PDP,800000,52.0,true,32.5,false,INEC Election Results,https://inecnigeria.org/2019/lagos\n"
        "2023,2023-03-18,gubernatorial,Lagos,,Lagos State,governor-lagos,Babajide Sanwo-Olu,APC,762134,55.4,true,27.1,true,INEC Election Results,https://inecnigeria.org/2023/lagos\n"
        "2023,2023-03-18,gubernatorial,Lagos,,Lagos State,governor-lagos,Gbadebo Rhodes-Vivour,LP,312329,22.7,false,27.1,false,INEC Election Results,https://inecnigeria.org/2023/lagos\n"
        f"2021,2021-07-24,lga_chairmanship,Lagos,{lagos_lga.name},{lagos_lga.name},chairman-{lagos_lga.slug},Tunde Balogun,APC,24500,61.2,true,18.4,false,LASIEC Results,https://lasiec.gov.ng/2021\n"
    )

    ingest_budgets_csv(session, budgets_csv)
    ingest_procurement_csv(session, procurement_csv)
    ingest_projects_csv(session, projects_csv)
    ingest_election_results_csv(session, elections_csv)

    return {
        "lagos": lagos,
        "lagos_lga": lagos_lga,
        "verified_gov": verified_gov,
        "verified_chair": verified_chair,
        "pending_official": pending_official,
    }


def test_public_finance_and_electoral_csv_importers_and_idempotency(
    seeded_session: Session,
) -> None:
    assert _parse_ngn("₦1.5B") == pytest.approx(1_500_000_000.0)
    assert _parse_ngn("NGN 250M") == pytest.approx(250_000_000.0)
    assert _parse_ngn("42,000,000") == pytest.approx(42_000_000.0)
    assert _parse_ngn("N 2.5 bn") == pytest.approx(2_500_000_000.0)

    lagos = seeded_session.exec(select(AdminRegion).where(AdminRegion.slug == "lagos")).one()
    kano = seeded_session.exec(select(AdminRegion).where(AdminRegion.slug == "kano")).one()
    rivers = seeded_session.exec(select(AdminRegion).where(AdminRegion.slug == "rivers")).one()
    lagos_lga = seeded_session.exec(
        select(AdminRegion)
        .where(AdminRegion.kind == "lga", AdminRegion.parent_id == lagos.id)
        .order_by(AdminRegion.name)
    ).first()
    assert lagos_lga is not None

    # Seed homonyms in different states (region-disambiguated) and ambiguous homonyms in same state
    homonym_lagos = _make_official(
        seeded_session,
        slug="adebayo-adeyemi-lagos",
        name="Adebayo Adeyemi",
        state_region_id=lagos.id,
        party_slug="apc",
    )
    homonym_kano = _make_official(
        seeded_session,
        slug="adebayo-adeyemi-kano",
        name="Adebayo Adeyemi",
        state_region_id=kano.id,
        party_slug="nnpp",
    )
    # Two verified officials with identical name in Rivers -> ambiguous even with region
    _make_official(
        seeded_session,
        slug="ambiguous-chukwu-1",
        name="Chukwuma Okafor",
        state_region_id=rivers.id,
    )
    _make_official(
        seeded_session,
        slug="ambiguous-chukwu-2",
        name="Chukwuma Okafor",
        state_region_id=rivers.id,
    )
    seeded_session.commit()

    budgets_csv = (
        "fiscal_year,institution,state,lga,sector,budget_code,title,allocated_ngn,released_ngn,expended_ngn,source_name,source_url\n"
        '2025,Lagos Ministry of Works,Lagos,,infrastructure,LAG-01,Coastal Road Upgrade,₦1.5B,NGN 1.2B,N 900M,Lagos Budget Office,https://lagosbudget.gov.ng/1\n'
        f'2025,{lagos_lga.name} Council,Lagos,{lagos_lga.name},education,LGA-01,Primary School Desks,"42,000,000",30000000,21000000,Lagos Budget Office,https://lagosbudget.gov.ng/2\n'
    )
    procurement_csv = (
        "reference_code,title,institution,state,lga,contractor_name,contractor_rc_number,amount_ngn,award_date,procurement_method,status,approving_official,source_name,source_url\n"
        "BPP-2025-10,Lekki Drainage Rehabilitation,Lagos Ministry of Works,Lagos,,Dantata & Sawoe,RC-1001,NGN 250M,2025-05-10,open_competitive,awarded,Adebayo Adeyemi,BPP,https://bpp.gov.ng/10\n"
    )
    projects_csv = (
        "slug,title,sector,institution,state,lga,fiscal_year,budgeted_ngn,disbursed_ngn,completion_pct,status,contractor_name,overseeing_official,source_name,source_url\n"
        "proj-clamped-low,Rural Borehole Cluster,water,Lagos Ministry of Works,Lagos,,2025,NGN 100M,NGN 20M,-15,in_progress,HydroWorks Ltd,Adebayo Adeyemi,Tracka,https://tracka.ng/low\n"
        "proj-clamped-high,General Hospital Roof,health,Lagos Ministry of Works,Lagos,,2025,N 2.5 bn,NGN 2B,135,completed,MediBuild Ltd,Adebayo Adeyemi,Tracka,https://tracka.ng/high\n"
    )
    elections_csv = (
        "election_year,election_date,election_kind,state,lga,constituency,seat_slug,candidate_name,party,votes,vote_share_pct,is_winner,turnout_pct,disputed,source_name,source_url\n"
        "2023,2023-03-18,gubernatorial,Lagos,,Lagos State,governor-lagos,Adebayo Adeyemi,APC,750000,54.0,true,28.0,false,INEC,https://inecnigeria.org/lagos\n"
        "2023,2023-03-18,gubernatorial,Rivers,,Rivers State,governor-rivers,Chukwuma Okafor,PDP,300000,45.0,true,25.0,true,INEC,https://inecnigeria.org/rivers\n"
        "2023,2023-03-18,gubernatorial,Kano,,Kano State,governor-kano,Completely Unmatched Candidate,NNPP,420000,49.0,false,31.0,false,INEC,https://inecnigeria.org/kano\n"
    )

    b_stats_1 = ingest_budgets_csv(seeded_session, budgets_csv)
    p_stats_1 = ingest_procurement_csv(seeded_session, procurement_csv)
    g_stats_1 = ingest_projects_csv(seeded_session, projects_csv)
    e_stats_1 = ingest_election_results_csv(seeded_session, elections_csv)

    assert b_stats_1["created"] == 2
    assert p_stats_1["created"] == 1
    assert g_stats_1["created"] == 2
    assert e_stats_1["created"] == 3

    # Verify completion_pct clamping outside 0..100
    low_proj = seeded_session.exec(
        select(GovernmentProject).where(GovernmentProject.slug == "proj-clamped-low")
    ).one()
    high_proj = seeded_session.exec(
        select(GovernmentProject).where(GovernmentProject.slug == "proj-clamped-high")
    ).one()
    assert low_proj.completion_pct == 0
    assert high_proj.completion_pct == 100
    assert low_proj.overseeing_official_id == homonym_lagos.id

    # Verify procurement official link picked Lagos homonym (not Kano homonym)
    award = seeded_session.exec(
        select(ProcurementAward).where(ProcurementAward.reference_code == "BPP-2025-10")
    ).one()
    assert award.approving_official_id == homonym_lagos.id
    assert award.approving_official_id != homonym_kano.id

    # Verify election result links: OfficeSeat, AdminRegion, homonym-safe Official
    lagos_res = seeded_session.exec(
        select(ElectionResult).where(
            ElectionResult.constituency == "Lagos State",
            ElectionResult.candidate_name == "Adebayo Adeyemi",
        )
    ).one()
    gov_lagos_seat = seeded_session.exec(
        select(OfficeSeat).where(OfficeSeat.slug == "governor-lagos")
    ).one()
    assert lagos_res.region_id == lagos.id
    assert lagos_res.seat_id == gov_lagos_seat.id
    assert lagos_res.official_id == homonym_lagos.id

    # Ambiguous homonym and unmatched candidate must leave official_id=None
    rivers_res = seeded_session.exec(
        select(ElectionResult).where(
            ElectionResult.constituency == "Rivers State",
            ElectionResult.candidate_name == "Chukwuma Okafor",
        )
    ).one()
    assert rivers_res.region_id == rivers.id
    assert rivers_res.official_id is None

    unmatched_res = seeded_session.exec(
        select(ElectionResult).where(
            ElectionResult.constituency == "Kano State",
            ElectionResult.candidate_name == "Completely Unmatched Candidate",
        )
    ).one()
    assert unmatched_res.region_id == kano.id
    assert unmatched_res.official_id is None

    # Re-run all 4 importers and verify idempotency (created == 0)
    assert ingest_budgets_csv(seeded_session, budgets_csv)["created"] == 0
    assert ingest_procurement_csv(seeded_session, procurement_csv)["created"] == 0
    assert ingest_projects_csv(seeded_session, projects_csv)["created"] == 0
    assert ingest_election_results_csv(seeded_session, elections_csv)["created"] == 0


def test_public_finance_electoral_and_region_intelligence_analytics(
    seeded_session: Session,
) -> None:
    seeded = _seed_phase5_data(seeded_session)
    lagos_lga = seeded["lagos_lga"]
    verified_gov = seeded["verified_gov"]
    verified_chair = seeded["verified_chair"]
    pending_official = seeded["pending_official"]
    assert isinstance(lagos_lga, AdminRegion)
    assert isinstance(verified_gov, Official)
    assert isinstance(verified_chair, Official)
    assert isinstance(pending_official, Official)

    # 1. Public finance summary for Lagos rolls up child LGA records
    summary = public_finance_summary(seeded_session, fiscal_year=2025, region_slug="lagos")
    totals = summary["totals"]
    # State (2B) + LGA (500M) = 2.5B allocated; State (1.5B) + LGA (250M) = 1.75B expended -> 70.0%
    assert totals["allocated_ngn"] == pytest.approx(2_500_000_000.0)
    assert totals["expended_ngn"] == pytest.approx(1_750_000_000.0)
    assert totals["budget_execution_pct"] == pytest.approx(70.0)
    assert totals["procurement_count"] == 2
    assert totals["projects_count"] == 3

    contractors = summary["top_contractors"]
    assert len(contractors) == 2
    assert contractors[0]["total_ngn"] >= contractors[1]["total_ngn"]
    assert contractors[0]["contractor_name"] == "Julius Berger Nigeria Plc"

    alerts = summary["delivery_gap_alerts"]
    alert_slugs = {item["slug"] for item in alerts}
    assert "lagos-stalled-rail-spur" in alert_slugs
    assert "lagos-lga-clinic-gap" in alert_slugs
    assert "lagos-healthy-school-block" not in alert_slugs

    # 2. Electoral history summary detects party transition and disputed count
    elections = electoral_history_summary(seeded_session, region_slug="lagos")
    assert elections["disputed_count"] == 1
    assert len(elections["party_shifts"]) == 1
    shift = elections["party_shifts"][0]
    assert shift["from_year"] == 2019
    assert shift["from_party"] == "pdp"
    assert shift["to_year"] == 2023
    assert shift["to_party"] == "apc"

    # 3. Region intelligence profiles for state, LGA, and nonexistent slug
    state_profile = region_intelligence_profile(seeded_session, "lagos")
    assert state_profile is not None
    assert state_profile["region"]["slug"] == "lagos"
    assert state_profile["parent_state"] is None
    assert len(state_profile["child_lgas"]) >= 1
    assert state_profile["seat_coverage"]["total"] > 0
    assert state_profile["finance"]["totals"]["allocated_ngn"] == pytest.approx(2_500_000_000.0)
    assert state_profile["elections"]["disputed_count"] == 1

    state_leader_ids = {leader["official_id"] for leader in state_profile["leaders"]}
    assert verified_gov.id in state_leader_ids
    assert verified_chair.id in state_leader_ids
    assert pending_official.id not in state_leader_ids

    lga_profile = region_intelligence_profile(seeded_session, lagos_lga.slug)
    assert lga_profile is not None
    assert lga_profile["region"]["slug"] == lagos_lga.slug
    assert lga_profile["parent_state"] is not None
    assert lga_profile["parent_state"]["slug"] == "lagos"
    assert lga_profile["child_lgas"] == []
    assert lga_profile["seat_coverage"]["total"] >= 1
    assert lga_profile["finance"]["totals"]["allocated_ngn"] == pytest.approx(500_000_000.0)
    assert lga_profile["elections"]["total_results"] == 1

    lga_leader_ids = {leader["official_id"] for leader in lga_profile["leaders"]}
    assert verified_chair.id in lga_leader_ids
    assert pending_official.id not in lga_leader_ids

    assert region_intelligence_profile(seeded_session, "nonexistent-region-slug-xyz") is None


def test_ask_intents_pro_report_and_guardian_integrity(
    seeded_session: Session,
    client: TestClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("EVIDENCE_VAULT_ROOT", str(tmp_path / "vault"))
    get_settings.cache_clear()

    _seed_phase5_data(seeded_session)

    # 1. Ask Gov Insights: public_finance intent
    finance_ask = ask_gov_insights(seeded_session, "Show Lagos 2025 budget and procurement contracts")
    assert finance_ask["intent"] == "public_finance"
    assert len(finance_ask["facts"]) >= 1
    assert len(finance_ask["citations"]) >= 1

    # 2. Ask Gov Insights: electoral_history intent
    election_ask = ask_gov_insights(seeded_session, "Who won the 2023 Lagos gubernatorial election votes?")
    assert election_ask["intent"] == "electoral_history"
    assert len(election_ask["facts"]) >= 1
    assert len(election_ask["citations"]) >= 1

    # 3. Pro report catalog & entitlement for procurement-budget-monitor
    assert "procurement-budget-monitor" in REPORT_CATALOG
    assert required_feature_for_report("procurement-budget-monitor") == Feature.PRO_REPORTS_WEEKLY

    unauth_pdf = client.get("/api/v1/pro/reports/procurement-budget-monitor.pdf")
    assert unauth_pdf.status_code == 402

    _, pro_key = create_subscriber_key(
        seeded_session,
        org_name="Civic Budget Watch",
        org_type="ngo",
        email="research@civicbudget.ng",
        plan_tier="pro",
    )
    pro_pdf = client.get(
        "/api/v1/pro/reports/procurement-budget-monitor.pdf",
        headers={SUBSCRIBER_KEY_HEADER: pro_key},
    )
    assert pro_pdf.status_code == 200
    assert pro_pdf.content.startswith(b"%PDF-")
    assert len(pro_pdf.content) > 500

    # 4. Guardian integrity check: pass when valid sourced rows, warn on empty source_name or invalid completion_pct
    ok_guardian = run_all_checks(seeded_session)
    integrity_pass = next(
        c for c in ok_guardian["checks"] if c["id"] == "public_finance_and_electoral_integrity"
    )
    assert integrity_pass["status"] == "pass"

    bad_budget = BudgetAllocation(
        fiscal_year=2025,
        sector="general",
        title="Unsourced Budget Row",
        allocated_ngn=1_000_000.0,
        source_name="",
    )
    seeded_session.add(bad_budget)
    seeded_session.commit()

    warn_source_guardian = run_all_checks(seeded_session)
    integrity_warn_src = next(
        c for c in warn_source_guardian["checks"] if c["id"] == "public_finance_and_electoral_integrity"
    )
    assert integrity_warn_src["status"] == "warn"
    assert "1 missing source_name" in integrity_warn_src["detail"]

    # Fix source_name, then test out-of-range completion_pct
    bad_budget.source_name = "Budget Office"
    seeded_session.add(bad_budget)
    bad_proj = GovernmentProject(
        slug="invalid-completion-proj",
        title="Invalid Completion Project",
        sector="infrastructure",
        budgeted_ngn=5_000_000.0,
        completion_pct=150,
        status="in_progress",
        source_name="Tracka",
    )
    seeded_session.add(bad_proj)
    seeded_session.commit()

    warn_pct_guardian = run_all_checks(seeded_session)
    integrity_warn_pct = next(
        c for c in warn_pct_guardian["checks"] if c["id"] == "public_finance_and_electoral_integrity"
    )
    assert integrity_warn_pct["status"] == "warn"
    assert "1 project(s) with completion_pct outside 0-100" in integrity_warn_pct["detail"]


def test_phase5_api_web_and_admin_import_routes(
    seeded_session: Session,
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_phase5_data(seeded_session)

    # API routes
    summary_resp = client.get("/api/v1/finance/summary", params={"region_slug": "lagos", "fiscal_year": 2025})
    assert summary_resp.status_code == 200
    summary_json = summary_resp.json()
    assert summary_json["totals"]["allocated_ngn"] == pytest.approx(2_500_000_000.0)
    assert "delivery_gap_alerts" in summary_json

    budgets_resp = client.get("/api/v1/finance/budgets", params={"region_slug": "lagos"})
    assert budgets_resp.status_code == 200
    assert budgets_resp.json()["count"] == 2

    proc_resp = client.get("/api/v1/finance/procurement", params={"region_slug": "lagos"})
    assert proc_resp.status_code == 200
    assert proc_resp.json()["count"] == 2

    proj_resp = client.get("/api/v1/finance/projects", params={"region_slug": "lagos"})
    assert proj_resp.status_code == 200
    assert proj_resp.json()["count"] == 3

    elections_resp = client.get("/api/v1/elections", params={"region_slug": "lagos"})
    assert elections_resp.status_code == 200
    elections_json = elections_resp.json()
    assert elections_json["total_results"] == 4
    assert elections_json["disputed_count"] == 1

    intel_resp = client.get("/api/v1/regions/lagos/intelligence")
    assert intel_resp.status_code == 200
    intel_json = intel_resp.json()
    assert intel_json["region"]["slug"] == "lagos"
    assert "seat_coverage" in intel_json
    assert "finance" in intel_json
    assert "elections" in intel_json

    assert client.get("/api/v1/regions/nonexistent-xyz/intelligence").status_code == 404

    # Web routes (light theme only, 404 for unknown region)
    finance_page = client.get("/finance")
    assert finance_page.status_code == 200
    _assert_light_theme(finance_page.text)
    assert "Lagos State Arterial Roads" in finance_page.text

    region_page = client.get("/regions/lagos")
    assert region_page.status_code == 200
    _assert_light_theme(region_page.text)
    assert "Lagos" in region_page.text
    assert "Babajide Sanwo-Olu" in region_page.text
    assert "Unverified Nominee" not in region_page.text

    missing_region_page = client.get("/regions/nonexistent-xyz")
    assert missing_region_page.status_code == 404

    # Admin import routes: reject unauthenticated (401) and accept X-API-Key (303)
    monkeypatch.setenv("DEBUG", "false")
    monkeypatch.setenv("ADMIN_API_KEY", "phase5-admin-key")
    get_settings.cache_clear()

    finance_csv = (
        "fiscal_year,institution,state,sector,budget_code,title,allocated_ngn,released_ngn,expended_ngn\n"
        "2025,Lagos State Ministry of Health,Lagos,health,LAG-HLT-99,Community Clinic Supply,NGN 120M,NGN 100M,NGN 80M\n"
    )
    elections_csv = (
        "election_year,election_date,election_kind,state,constituency,candidate_name,party,votes,vote_share_pct,is_winner\n"
        "2023,2023-02-25,senatorial,Lagos,Lagos Central,Wasiu Eshilokun,APC,215000,51.0,true\n"
    )

    unauth_fin = client.post(
        "/admin/import/finance",
        data={"kind": "budgets", "csv_text": finance_csv},
        headers={"Origin": "http://testserver"},
        follow_redirects=False,
    )
    assert unauth_fin.status_code == 401

    unauth_elec = client.post(
        "/admin/import/elections",
        data={"csv_text": elections_csv},
        headers={"Origin": "http://testserver"},
        follow_redirects=False,
    )
    assert unauth_elec.status_code == 401

    auth_fin = client.post(
        "/admin/import/finance",
        data={"kind": "budgets", "csv_text": finance_csv, "source_name": "Lagos Budget Office"},
        headers={"X-API-Key": "phase5-admin-key"},
        follow_redirects=False,
    )
    assert auth_fin.status_code == 303

    auth_elec = client.post(
        "/admin/import/elections",
        data={"csv_text": elections_csv, "source_name": "INEC"},
        headers={"X-API-Key": "phase5-admin-key"},
        follow_redirects=False,
    )
    assert auth_elec.status_code == 303

    seeded_session.expire_all()
    assert (
        seeded_session.exec(
            select(BudgetAllocation).where(BudgetAllocation.budget_code == "LAG-HLT-99")
        ).first()
        is not None
    )
    assert (
        seeded_session.exec(
            select(ElectionResult).where(ElectionResult.constituency == "Lagos Central")
        ).first()
        is not None
    )
