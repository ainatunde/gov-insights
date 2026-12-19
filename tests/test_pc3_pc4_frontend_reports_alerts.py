"""PC-3 & PC-4 tests: projects intelligence, ask Q&A, web/API routes, 4 Pro PDF reports, alerts & admin jobs."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from app.alerts.service import (
    dispatch_alerts_for_recent_items,
    dispatch_project_event_alerts,
)
from app.analytics.intelligence import ask_gov_insights, weekly_governance_changes
from app.auth.entitlements import SUBSCRIBER_KEY_HEADER, create_subscriber_key
from app.config import get_settings
from app.models import (
    AdminRegion,
    AlertEvent,
    AlertSubscription,
    Correction,
    Country,
    CuratedItem,
    Institution,
    Official,
    ProjectStatusEvent,
)
from app.projects.insights import projects_intelligence_insights
from app.projects.registry import (
    attribute_official,
    attribute_organization,
    link_projects,
    record_financial_item,
    record_status_event,
    resolve_or_create_project,
)
from app.reports.generator import REPORT_CATALOG
from app.web.ratelimit import reset_rate_limits

_DARK_THEME_TOKENS = ("bg-slate-950", "bg-gray-900", "bg-zinc-950", "dark:")


def _ensure_country_and_region(
    session: Session,
    *,
    slug: str = "lagos",
    name: str = "Lagos",
    kind: str = "state",
) -> AdminRegion:
    if session.get(Country, "NG") is None:
        session.add(Country(code="NG", name="Nigeria"))
        session.flush()
    region = session.exec(select(AdminRegion).where(AdminRegion.slug == slug)).first()
    if region is None:
        region = AdminRegion(slug=slug, name=name, kind=kind, country_code="NG")
        session.add(region)
        session.flush()
    return region


def _make_official(
    session: Session,
    *,
    slug: str,
    name: str,
    region_id: int | None = None,
) -> Official:
    off = Official(
        slug=slug,
        name=name,
        normalized_name=name.lower(),
        state_region_id=region_id,
        publication_status="verified",
        active=True,
    )
    session.add(off)
    session.flush()
    return off


def _make_institution(
    session: Session,
    *,
    slug: str,
    name: str,
    kind: str = "ministry",
    region_id: int | None = None,
    domicile_country_code: str = "NG",
    registration_number: str | None = None,
) -> Institution:
    inst = Institution(
        slug=slug,
        name=name,
        normalized_name=name.lower(),
        kind=kind,
        region_id=region_id,
        domicile_country_code=domicile_country_code,
        registration_number=registration_number,
    )
    session.add(inst)
    session.flush()
    return inst


def test_projects_insights_and_ask_weekly_changes(session: Session) -> None:
    ref_now = datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc)
    today = ref_now.date()

    lagos = _ensure_country_and_region(session, slug="lagos", name="Lagos")
    abuja = _ensure_country_and_region(session, slug="fct-abuja", name="FCT Abuja")

    ministry = _make_institution(
        session,
        slug="federal-ministry-of-works",
        name="Federal Ministry of Works",
        kind="ministry",
        region_id=abuja.id,
    )
    company = _make_institution(
        session,
        slug="julius-berger-nigeria",
        name="Julius Berger Nigeria Plc",
        kind="company",
        registration_number="RC-6852",
    )
    dfi = _make_institution(
        session,
        slug="african-development-bank",
        name="African Development Bank",
        kind="dfi",
        domicile_country_code="CI",
    )

    off_init = _make_official(session, slug="babatunde-fashola", name="Babatunde Fashola", region_id=lagos.id)
    off_inherit = _make_official(session, slug="dave-umahi", name="Dave Umahi", region_id=abuja.id)

    # 1. MOU approaching expiry (within 90d) + FDI/MOU investment announcement
    mou_proj, _ = resolve_or_create_project(
        session,
        title="Nigeria-Germany Green Hydrogen Export MOU",
        commitment_kind="mou",
        sector="energy_power",
        region_id=lagos.id,
        institution_id=ministry.id,
        administration_label="Tinubu Administration",
        fiscal_year=2026,
        status="mou_signed",
        announced_on=today - timedelta(days=40),
        signed_on=today - timedelta(days=30),
        mou_expires_on=today + timedelta(days=30),
        last_verified_at=ref_now - timedelta(days=5),
        source_name="State House",
        source_url="https://statehouse.gov.ng/hydrogen-mou",
    )
    assert mou_proj.id is not None
    record_financial_item(
        session,
        mou_proj.id,
        stage_kind="announced_investment",
        amount_original=400_000_000_000.0,
        currency="NGN",
        source_name="State House",
        source_url="https://statehouse.gov.ng/hydrogen-mou",
    )
    attribute_organization(
        session,
        mou_proj.id,
        company.id,  # type: ignore[arg-type]
        "mou_partner",
        is_binding_contract=False,
        source_name="State House",
    )
    attribute_organization(
        session,
        mou_proj.id,
        dfi.id,  # type: ignore[arg-type]
        "funding_institution",
        is_binding_contract=False,
        source_name="AfDB Release",
    )

    # 2. Overdue + revised deadline + multi-admin handover + cost revisions + company binding contract
    bridge_proj, _ = resolve_or_create_project(
        session,
        title="Fourth Mainland Bridge Corridor",
        aliases=["Lagos 4th Mainland Bridge"],
        commitment_kind="ppp",
        sector="transport",
        region_id=lagos.id,
        institution_id=ministry.id,
        overseeing_official_id=off_inherit.id,
        administration_label="Tinubu Administration",
        fiscal_year=2025,
        status="under_implementation",
        budgeted_ngn=250_000_000_000.0,
        announced_on=today - timedelta(days=365),
        original_completion_on=today - timedelta(days=90),
        revised_completion_on=today - timedelta(days=10),
        last_verified_at=ref_now - timedelta(days=3),
        source_name="Lagos State Ministry of Works",
        source_url="https://works.lagosstate.gov.ng/fourth-mainland-bridge",
    )
    assert bridge_proj.id is not None
    record_financial_item(
        session,
        bridge_proj.id,
        stage_kind="announced_investment",
        amount_original=200_000_000_000.0,
        currency="NGN",
        source_name="Lagos Works",
    )
    record_financial_item(
        session,
        bridge_proj.id,
        stage_kind="financing_secured",
        amount_original=100_000_000_000.0,
        currency="NGN",
        source_name="AfDB Loan Agreement",
    )
    record_financial_item(
        session,
        bridge_proj.id,
        stage_kind="estimated_cost",
        amount_original=180_000_000_000.0,
        currency="NGN",
        source_name="Initial Feasibility",
    )
    record_financial_item(
        session,
        bridge_proj.id,
        stage_kind="revised_cost",
        amount_original=250_000_000_000.0,
        currency="NGN",
        source_name="FEC Memo",
    )
    attribute_official(
        session,
        bridge_proj.id,
        off_init.id,  # type: ignore[arg-type]
        "initiated_by",
        administration_label="Buhari Administration",
        event_date=today - timedelta(days=365),
        source_name="Federal Ministry of Works",
    )
    attribute_official(
        session,
        bridge_proj.id,
        off_inherit.id,  # type: ignore[arg-type]
        "inherited_by",
        administration_label="Tinubu Administration",
        event_date=today - timedelta(days=120),
        source_name="Federal Ministry of Works",
    )
    attribute_organization(
        session,
        bridge_proj.id,
        company.id,  # type: ignore[arg-type]
        "contractor",
        is_binding_contract=True,
        source_name="BPP Contract Award",
    )

    # Child sub-lot linked to parent bridge project with counts_toward_totals=False (must be excluded from totals!)
    child_lot, _ = resolve_or_create_project(
        session,
        title="Fourth Mainland Bridge Corridor Lot 1 Approach",
        commitment_kind="infrastructure",
        sector="transport",
        region_id=lagos.id,
        parent_project_id=bridge_proj.id,
        counts_toward_totals=False,
        fiscal_year=2025,
        status="under_implementation",
        last_verified_at=ref_now - timedelta(days=3),
        source_name="Lagos State Ministry of Works",
    )
    assert child_lot.id is not None
    link_projects(
        session,
        bridge_proj.id,
        child_lot.id,
        "parent_of",
        source_name="Lagos Works",
    )
    record_financial_item(
        session,
        child_lot.id,
        stage_kind="announced_investment",
        amount_original=999_000_000_000.0,
        currency="NGN",
        source_name="Child Lot Estimate",
    )
    record_financial_item(
        session,
        child_lot.id,
        stage_kind="financing_secured",
        amount_original=888_000_000_000.0,
        currency="NGN",
        source_name="Child Lot Loan",
    )

    # 3. Commissioned but not yet operational
    comm_proj, _ = resolve_or_create_project(
        session,
        title="Kano Solar Microgrid Hub",
        commitment_kind="infrastructure",
        sector="energy_power",
        region_id=abuja.id,
        fiscal_year=2025,
        status="commissioned",
        last_verified_at=ref_now - timedelta(days=10),
        source_name="REA Nigeria",
        source_url="https://rea.gov.ng/kano-solar",
    )
    assert comm_proj.id is not None

    # 4. Prolonged info gap (>180 days without verification update)
    gap_proj, _ = resolve_or_create_project(
        session,
        title="East-West Coastal Rail Upgrade",
        commitment_kind="infrastructure",
        sector="transport",
        region_id=lagos.id,
        fiscal_year=2024,
        status="awaiting_financing",
        announced_on=today - timedelta(days=400),
        last_verified_at=ref_now - timedelta(days=220),
        source_name="Federal Ministry of Transportation",
        source_url="https://transportation.gov.ng/east-west-rail",
    )
    assert gap_proj.id is not None

    # 5. Unverified project (publication_status="pending_review") — MUST BE EXCLUDED everywhere!
    unverified_proj, _ = resolve_or_create_project(
        session,
        title="Secret Unverified Hyperloop MOU Bridge",
        commitment_kind="mou",
        sector="transport",
        region_id=lagos.id,
        fiscal_year=2026,
        status="mou_signed",
        mou_expires_on=today + timedelta(days=15),
        last_verified_at=ref_now - timedelta(days=250),
        publication_status="pending_review",
        source_name="Unverified Blog",
    )
    assert unverified_proj.id is not None
    record_financial_item(
        session,
        unverified_proj.id,
        stage_kind="announced_investment",
        amount_original=7_777_000_000_000.0,
        currency="NGN",
        source_name="Unverified Blog",
    )

    # Seed recent status events (one verified, one unverified)
    record_status_event(
        session,
        bridge_proj.id,
        to_status="under_implementation",
        event_kind="deadline_revision",
        title="Bridge completion date revised after right-of-way clearance",
        event_date=today - timedelta(days=2),
        published_at=ref_now - timedelta(days=2),
        source_name="Channels TV",
        source_url="https://channelstv.com/fourth-mainland-revision",
    )
    record_status_event(
        session,
        unverified_proj.id,
        to_status="mou_signed",
        event_kind="signing",
        title="Unverified Hyperloop MOU rumor",
        event_date=today - timedelta(days=1),
        published_at=ref_now - timedelta(days=1),
        source_name="Unverified Blog",
    )
    session.commit()

    insights = projects_intelligence_insights(session, now=ref_now)
    totals = insights["totals"]

    # Verified-only & double-count exclusions
    assert totals["total_verified"] == 5
    assert totals["excluded_children_or_superseded"] == 1
    assert totals["counted_for_totals"] == 4
    assert totals["overdue_deadlines_count"] == 1
    assert totals["revised_deadlines_count"] == 1
    assert totals["multi_admin_count"] == 1
    assert totals["prolonged_info_gaps_count"] == 1
    assert totals["mous_count"] == 1

    # Announced vs secured deduplicated totals exclude child_lot (999B/888B) and unverified (7.777T)
    fin = insights["announced_vs_secured_financing"]
    assert fin["excluded_projects"] == 1
    assert fin["announced_ngn"] == pytest.approx(600_000_000_000.0)
    assert fin["secured_ngn"] == pytest.approx(100_000_000_000.0)
    assert fin["secured_to_announced_ratio_pct"] == pytest.approx(16.67)

    # Category details
    assert [r["slug"] for r in insights["mous_approaching_expiry"]] == [mou_proj.slug]
    assert [r["slug"] for r in insights["overdue_deadlines"]] == [bridge_proj.slug]
    assert [r["slug"] for r in insights["revised_deadlines"]] == [bridge_proj.slug]
    assert [r["slug"] for r in insights["multi_administration_projects"]] == [bridge_proj.slug]
    assert [r["slug"] for r in insights["commissioned_not_operational"]] == [comm_proj.slug]
    assert [r["slug"] for r in insights["prolonged_info_gaps"]] == [gap_proj.slug]
    assert len(insights["cost_revisions"]) == 1
    assert insights["cost_revisions"][0]["slug"] == bridge_proj.slug

    # Companies & DFI partnerships
    assert len(insights["multi_project_companies"]) == 1
    comp_entry = insights["multi_project_companies"][0]
    assert comp_entry["institution_slug"] == company.slug
    assert comp_entry["projects_count"] == 2
    assert comp_entry["binding_contracts_count"] == 1
    assert comp_entry["mou_partnerships_count"] == 1

    assert len(insights["international_partnerships"]) == 1
    assert insights["international_partnerships"][0]["institution_slug"] == dfi.slug
    assert insights["international_partnerships"][0]["project_slug"] == mou_proj.slug

    # Epistemic separation
    assert len(insights["confirmed_facts"]) >= 5
    assert len(insights["analytical_observations"]) >= 3
    assert len(insights["methodology_and_limitations"]) >= 4
    serialized_insights = str(insights)
    assert unverified_proj.canonical_uid not in serialized_insights
    assert "Secret Unverified Hyperloop" not in serialized_insights

    # Weekly governance changes
    weekly = weekly_governance_changes(session, days=7, now=ref_now)
    proj_events = weekly["what_changed"]["recent_project_events"]
    assert len(proj_events) == 1
    assert proj_events[0]["canonical_uid"] == bridge_proj.canonical_uid
    assert "Unverified Hyperloop" not in str(weekly)
    assert weekly["requires_attention"]["overdue_projects_count"] == 1
    assert weekly["requires_attention"]["mous_expiring_90d_count"] == 1

    # Ask Gov Insights: MOU, bridge, and investment queries
    ask_mou = ask_gov_insights(session, "Nigeria-Germany Green Hydrogen MOU")
    assert ask_mou["intent"] == "public_finance"
    assert ask_mou["facts"]
    assert ask_mou["facts"][0]["canonical_uid"] == mou_proj.canonical_uid
    assert ask_mou["facts"][0]["financial_highlights"]["announced_ngn"] == pytest.approx(400_000_000_000.0)
    assert ask_mou["citations"]
    assert "Secret Unverified Hyperloop" not in str(ask_mou)

    ask_bridge = ask_gov_insights(session, "Fourth Mainland Bridge project")
    assert ask_bridge["intent"] == "public_finance"
    bridge_facts = [f for f in ask_bridge["facts"] if f.get("canonical_uid") == bridge_proj.canonical_uid]
    assert len(bridge_facts) == 1
    assert bridge_facts[0]["financial_highlights"]["announced_ngn"] == pytest.approx(200_000_000_000.0)
    assert bridge_facts[0]["financial_highlights"]["secured_ngn"] == pytest.approx(100_000_000_000.0)
    assert ask_bridge["citations"]

    ask_inv = ask_gov_insights(session, "investment hydrogen green")
    assert ask_inv["intent"] == "public_finance"
    assert any(f.get("canonical_uid") == mou_proj.canonical_uid for f in ask_inv["facts"])
    assert "Secret Unverified Hyperloop" not in str(ask_inv)


def test_projects_api_and_light_theme_web_routes(
    session: Session,
    client: TestClient,
) -> None:
    reset_rate_limits()
    lagos = _ensure_country_and_region(session, slug="lagos", name="Lagos")
    rivers = _ensure_country_and_region(session, slug="rivers", name="Rivers")

    minister = _make_official(session, slug="seyi-makinde", name="Seyi Makinde", region_id=lagos.id)
    consortium = _make_institution(
        session,
        slug="atlantic-rail-consortium",
        name="Atlantic Rail Consortium",
        kind="company",
    )

    active_proj, _ = resolve_or_create_project(
        session,
        title="Lagos Red Line Rail Phase 2",
        commitment_kind="infrastructure",
        sector="transport",
        region_id=lagos.id,
        institution_id=consortium.id,
        overseeing_official_id=minister.id,
        administration_label="Sanwo-Olu Administration",
        fiscal_year=2025,
        status="under_implementation",
        budgeted_ngn=150_000_000_000.0,
        last_verified_at=datetime(2026, 6, 1, tzinfo=timezone.utc),
        source_name="LAMATA",
        source_url="https://lamata-ng.com/red-line",
    )
    assert active_proj.id is not None
    record_financial_item(
        session,
        active_proj.id,
        stage_kind="contract_award",
        amount_original=150_000_000_000.0,
        currency="NGN",
        source_name="LAMATA",
    )
    record_status_event(
        session,
        active_proj.id,
        to_status="under_implementation",
        event_kind="groundbreaking",
        title="Phase 2 civil works commenced",
        event_date=date(2026, 5, 20),
        source_name="LAMATA",
    )
    attribute_official(
        session,
        active_proj.id,
        minister.id,  # type: ignore[arg-type]
        "commissioned_by",
        administration_label="Sanwo-Olu Administration",
        source_name="LAMATA",
    )
    attribute_organization(
        session,
        active_proj.id,
        consortium.id,  # type: ignore[arg-type]
        "contractor",
        is_binding_contract=True,
        source_name="LAMATA",
    )

    mou_proj, _ = resolve_or_create_project(
        session,
        title="Rivers Offshore Gas Processing MOU",
        commitment_kind="mou",
        sector="energy_power",
        region_id=rivers.id,
        institution_id=consortium.id,
        fiscal_year=2026,
        status="mou_signed",
        budgeted_ngn=90_000_000_000.0,
        source_name="NIPC",
    )
    assert mou_proj.id is not None
    attribute_organization(
        session,
        mou_proj.id,
        consortium.id,  # type: ignore[arg-type]
        "mou_partner",
        is_binding_contract=False,
        source_name="NIPC",
    )

    unverified_proj, _ = resolve_or_create_project(
        session,
        title="Unverified Lagos Tunnel Proposal",
        commitment_kind="infrastructure",
        sector="transport",
        region_id=lagos.id,
        publication_status="pending_review",
        source_name="Rumor Mill",
    )
    session.commit()

    # API list & filters
    r_mous = client.get("/api/v1/projects", params={"view": "mous"})
    assert r_mous.status_code == 200
    assert [it["slug"] for it in r_mous.json()["items"]] == [mou_proj.slug]

    r_active = client.get("/api/v1/projects", params={"view": "active"})
    assert r_active.status_code == 200
    assert [it["slug"] for it in r_active.json()["items"]] == [active_proj.slug]

    r_state = client.get("/api/v1/projects", params={"state": "lagos"})
    assert r_state.status_code == 200
    assert [it["slug"] for it in r_state.json()["items"]] == [active_proj.slug]

    r_q = client.get("/api/v1/projects", params={"q": "Red Line"})
    assert r_q.status_code == 200
    assert [it["slug"] for it in r_q.json()["items"]] == [active_proj.slug]

    r_off = client.get("/api/v1/projects", params={"official_slug": minister.slug})
    assert r_off.status_code == 200
    assert [it["slug"] for it in r_off.json()["items"]] == [active_proj.slug]

    r_inst = client.get("/api/v1/projects", params={"institution_slug": consortium.slug})
    assert r_inst.status_code == 200
    assert {it["slug"] for it in r_inst.json()["items"]} == {active_proj.slug, mou_proj.slug}

    # Insights, detail, timeline, financials, 404s, search
    r_ins = client.get("/api/v1/projects/insights")
    assert r_ins.status_code == 200
    assert r_ins.json()["totals"]["total_verified"] == 2

    r_det = client.get(f"/api/v1/projects/{active_proj.slug}")
    assert r_det.status_code == 200
    det = r_det.json()
    assert det["project"]["canonical_uid"] == active_proj.canonical_uid
    assert len(det["timeline"]) == 1
    assert det["financials"]["current_by_stage"]["contract_award"]["amount_original"] == 150_000_000_000.0

    r_tl = client.get(f"/api/v1/projects/{active_proj.slug}/timeline")
    assert r_tl.status_code == 200
    assert len(r_tl.json()["events"]) == 1

    r_fin = client.get(f"/api/v1/projects/{active_proj.slug}/financials")
    assert r_fin.status_code == 200
    assert r_fin.json()["canonical_uid"] == active_proj.canonical_uid

    assert client.get(f"/api/v1/projects/{unverified_proj.slug}").status_code == 404
    assert client.get("/api/v1/projects/nonexistent-project-slug").status_code == 404

    r_search = client.get("/api/v1/search", params={"q": "Lagos"})
    assert r_search.status_code == 200
    search_proj_slugs = [p["slug"] for p in r_search.json()["projects"]]
    assert active_proj.slug in search_proj_slugs
    assert unverified_proj.slug not in search_proj_slugs

    # Light-theme HTML routes
    for url in ("/projects", "/projects?view=mous", f"/projects/{active_proj.slug}"):
        resp = client.get(url)
        assert resp.status_code == 200
        for bad_cls in _DARK_THEME_TOKENS:
            assert bad_cls not in resp.text, f"Unexpected dark class {bad_cls!r} on {url}"

    assert client.get(f"/projects/{unverified_proj.slug}").status_code == 404
    assert client.get("/projects/nonexistent-project-slug").status_code == 404

    # Follow & Correction POST routes
    r_follow = client.post(
        f"/projects/{active_proj.slug}/follow",
        data={"email": "citizen@example.ng", "keyword": "Red Line"},
        follow_redirects=False,
    )
    assert r_follow.status_code == 303
    assert r_follow.headers["location"].startswith(f"/projects/{active_proj.slug}?alert_saved=1")

    r_corr = client.post(
        f"/projects/{active_proj.slug}/correction",
        data={
            "claim_summary": "Phase 2 completion timeline",
            "correction_text": "Official LAMATA schedule targets Q4 2026.",
            "evidence_url": "https://lamata-ng.com/schedule",
            "submitter_name": "Civic Observer",
            "submitter_email": "observer@example.ng",
        },
        follow_redirects=False,
    )
    assert r_corr.status_code == 303
    assert r_corr.headers["location"].startswith(f"/projects/{active_proj.slug}?correction_saved=1")

    session.expire_all()
    sub_row = session.exec(
        select(AlertSubscription).where(
            AlertSubscription.project_id == active_proj.id,
            AlertSubscription.email == "citizen@example.ng",
        )
    ).first()
    assert sub_row is not None
    assert sub_row.keyword == "Red Line"

    corr_row = session.exec(
        select(Correction).where(
            Correction.project_id == active_proj.id,
            Correction.claim_summary == "Phase 2 completion timeline",
        )
    ).first()
    assert corr_row is not None
    assert corr_row.status == "pending"

    # Official & Institution permanent portfolio sections
    r_off_html = client.get(f"/officials/{minister.slug}")
    assert r_off_html.status_code == 200
    assert "Projects &amp; Commitments Portfolio" in r_off_html.text
    assert active_proj.title in r_off_html.text

    r_inst_html = client.get(f"/institutions/{consortium.slug}")
    assert r_inst_html.status_code == 200
    assert "Projects, Contracts &amp; Partnerships Portfolio" in r_inst_html.text
    assert "Binding Contract" in r_inst_html.text
    assert "Preliminary MOU / Non-Binding" in r_inst_html.text


def test_four_new_pro_project_reports_and_entitlements(
    session: Session,
    client: TestClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("EVIDENCE_VAULT_ROOT", str(tmp_path / "vault"))
    get_settings.cache_clear()

    new_report_types = (
        "projects-intelligence-report",
        "mou-agreements-monitor",
        "investment-commitments-report",
        "commitment-followup-report",
    )
    assert len(REPORT_CATALOG) == 15
    for rtype in new_report_types:
        assert rtype in REPORT_CATALOG

    lagos = _ensure_country_and_region(session, slug="lagos", name="Lagos")
    proj, _ = resolve_or_create_project(
        session,
        title="West Coast Solar & Rail Corridor MOU",
        commitment_kind="mou",
        sector="energy_power",
        region_id=lagos.id,
        fiscal_year=2026,
        status="mou_signed",
        announced_on=date(2025, 1, 10),
        mou_expires_on=date.today() + timedelta(days=25),
        original_completion_on=date.today() - timedelta(days=30),
        revised_completion_on=date.today() + timedelta(days=60),
        last_verified_at=datetime.now(timezone.utc) - timedelta(days=200),
        source_name="Federal Ministry of Power",
    )
    assert proj.id is not None
    record_financial_item(
        session,
        proj.id,
        stage_kind="announced_investment",
        amount_original=300_000_000_000.0,
        currency="NGN",
        source_name="Federal Ministry of Power",
    )
    record_financial_item(
        session,
        proj.id,
        stage_kind="financing_secured",
        amount_original=75_000_000_000.0,
        currency="NGN",
        source_name="AfDB",
    )
    session.commit()

    _, pro_raw = create_subscriber_key(
        session,
        org_name="InfraCap Advisory",
        org_type="bank_investor",
        email="research@infracap.example.ng",
        plan_tier="pro",
    )

    for rtype in new_report_types:
        unauth_api = client.get(f"/api/v1/pro/reports/{rtype}.pdf")
        assert unauth_api.status_code == 402

        unauth_web = client.get(f"/pro/reports/{rtype}.pdf")
        assert unauth_web.status_code == 402

        pro_resp = client.get(
            f"/api/v1/pro/reports/{rtype}.pdf",
            headers={SUBSCRIBER_KEY_HEADER: pro_raw},
        )
        assert pro_resp.status_code == 200
        assert pro_resp.headers["content-type"] == "application/pdf"
        assert pro_resp.content.startswith(b"%PDF-")
        assert len(pro_resp.content) > 500


def test_deduplicated_project_alerts_watchlists_and_admin_jobs(
    session: Session,
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reset_rate_limits()
    lagos = _ensure_country_and_region(session, slug="lagos", name="Lagos")

    proj, _ = resolve_or_create_project(
        session,
        title="Apapa-Oworonshoki Expressway Rehabilitation",
        commitment_kind="infrastructure",
        sector="transport",
        region_id=lagos.id,
        administration_label="Tinubu Administration",
        fiscal_year=2025,
        status="under_implementation",
        last_verified_at=datetime.now(timezone.utc),
        source_name="Federal Ministry of Works",
    )
    assert proj.id is not None
    session.commit()

    # Create 3 watchlists targeting project_id, sector, and administration_label
    r_proj = client.post(
        "/api/v1/watchlists",
        json={"project_id": proj.id, "email": "proj-watch@example.ng"},
    )
    assert r_proj.status_code == 201
    assert r_proj.json()["project_id"] == proj.id

    r_sec = client.post(
        "/api/v1/watchlists",
        json={"sector": "transport", "email": "sector-watch@example.ng"},
    )
    assert r_sec.status_code == 201
    assert r_sec.json()["sector"] == "transport"

    r_adm = client.post(
        "/api/v1/watchlists",
        json={"administration_label": "Tinubu Administration", "email": "admin-watch@example.ng"},
    )
    assert r_adm.status_code == 201
    assert r_adm.json()["administration_label"] == "Tinubu Administration"

    # Seed two syndicated ProjectStatusEvents with the SAME reporting_origin_key
    ev_date = date(2026, 6, 10)
    ev1 = ProjectStatusEvent(
        project_id=proj.id,
        event_kind="award",
        from_status="announced",
        to_status="contract_awarded",
        title="Apapa-Oworonshoki Expressway contract awarded (NAN)",
        summary="Federal Executive Council approves contract award.",
        event_date=ev_date,
        source_name="News Agency of Nigeria",
        source_url="https://nannews.ng/apapa-award",
        reporting_origin_key="wire:nan",
    )
    ev2 = ProjectStatusEvent(
        project_id=proj.id,
        event_kind="award",
        from_status="announced",
        to_status="contract_awarded",
        title="Apapa-Oworonshoki Expressway contract awarded (Syndicated Reprint)",
        summary="Syndicated reprint of NAN dispatch on contract award.",
        event_date=ev_date,
        source_name="Daily Trust",
        source_url="https://dailytrust.com/apapa-award-reprint",
        reporting_origin_key="wire:nan",
    )
    session.add(ev1)
    session.add(ev2)

    # Seed an unrelated news item to confirm dispatch_alerts_for_recent_items ignores project/sector/admin-only subs
    session.add(
        CuratedItem(
            source_id="test-feed",
            title="Tinubu Administration transport briefing in Abuja",
            url="https://example.ng/news/unrelated-transport-briefing",
            summary="Routine transport ministry briefing unrelated to specific official watchlists.",
            sentiment_label="neutral",
        )
    )
    session.commit()

    dispatch_res = dispatch_project_event_alerts(session)
    assert dispatch_res["queued"] == 3
    assert dispatch_res["deduped"] >= 1

    # Confirm exactly 1 AlertEvent per subscription
    for sub_id in (r_proj.json()["id"], r_sec.json()["id"], r_adm.json()["id"]):
        events_for_sub = list(
            session.exec(select(AlertEvent).where(AlertEvent.subscription_id == sub_id))
        )
        assert len(events_for_sub) == 1

    # Confirm dispatch_alerts_for_recent_items does NOT match unrelated news items against project/sector/admin subs
    news_res = dispatch_alerts_for_recent_items(session)
    assert news_res["queued"] == 0
    assert len(session.exec(select(AlertEvent)).all()) == 3

    # Admin project monitor & reconcile endpoints: reject unauthenticated (401) and succeed (303) with X-API-Key
    monkeypatch.setenv("DEBUG", "false")
    monkeypatch.setenv("ADMIN_API_KEY", "pc4-admin-secret")
    get_settings.cache_clear()

    unauth_mon = client.post(
        "/admin/jobs/run-project-monitor",
        headers={"Origin": "http://testserver"},
        follow_redirects=False,
    )
    assert unauth_mon.status_code == 401

    unauth_rec = client.post(
        "/admin/jobs/reconcile-projects",
        headers={"Origin": "http://testserver"},
        follow_redirects=False,
    )
    assert unauth_rec.status_code == 401

    auth_mon = client.post(
        "/admin/jobs/run-project-monitor",
        data={"limit": "5"},
        headers={"X-API-Key": "pc4-admin-secret"},
        follow_redirects=False,
    )
    assert auth_mon.status_code == 303

    auth_rec = client.post(
        "/admin/jobs/reconcile-projects",
        headers={"X-API-Key": "pc4-admin-secret"},
        follow_redirects=False,
    )
    assert auth_rec.status_code == 303
