"""PC-5 realistic Nigerian flagship end-to-end acceptance tests."""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from app.alerts.service import dispatch_project_event_alerts, subscribe_watchlist
from app.config import get_settings
from app.guardian.checks import reconcile_project_guardian_issues, run_all_checks
from app.models import (
    AdminRegion,
    AlertEvent,
    CuratedItem,
    GovernmentProject,
    Institution,
    Official,
    Position,
    ProjectFinancialItem,
    ProjectMonitoringRun,
    ProjectOfficialAttribution,
    ProjectOrganizationRole,
    ProjectStatusEvent,
    Source,
)
from app.projects.discovery import discover_projects_from_items
from app.projects.insights import projects_intelligence_insights
from app.projects.monitor import run_project_followup_batch
from app.projects.registry import (
    aggregate_financials_deduplicated,
    attribute_official,
    attribute_organization,
    link_projects,
    project_financial_breakdown,
    record_financial_item,
    record_status_event,
    resolve_or_create_project,
)
from app.reports.generator import generate_report_pdf


def _get_or_create_works_ministry(session: Session) -> Institution:
    inst = session.exec(
        select(Institution).where(Institution.slug == "federal-ministry-of-works")
    ).first()
    if inst is not None:
        return inst
    inst = Institution(
        slug="federal-ministry-of-works",
        name="Federal Ministry of Works",
        normalized_name="federal ministry of works",
        kind="ministry",
        country_code="NG",
        domicile_country_code="NG",
    )
    session.add(inst)
    session.flush()
    return inst


def test_second_niger_bridge_cross_administration_handover(
    seeded_session: Session,
    client: TestClient,
) -> None:
    """Second Niger Bridge: cross-administration handover preserves office_title_at_time after departure."""
    anambra = seeded_session.exec(
        select(AdminRegion).where(AdminRegion.slug == "anambra")
    ).one()
    works_ministry = _get_or_create_works_ministry(seeded_session)
    assert anambra.id is not None and works_ministry.id is not None

    # Prior administration official active during award and construction
    prior_official = Official(
        slug="babatunde-fashola-pc5",
        name="Babatunde Raji Fashola",
        normalized_name="babatunde raji fashola",
        state_region_id=anambra.id,
        party_slug="apc",
        publication_status="verified",
        active=True,
    )
    seeded_session.add(prior_official)
    seeded_session.flush()
    assert prior_official.id is not None

    prior_position = Position(
        official_id=prior_official.id,
        institution_id=works_ministry.id,
        title="Minister of Works and Housing",
        branch="executive",
        mandate_kind="appointed",
        started_on=date(2015, 11, 11),
        ended_on=None,
        temporal_status="current",
        temporal_basis="corroborated",
        source_name="State House Abuja",
    )
    seeded_session.add(prior_position)
    seeded_session.flush()

    bridge, created = resolve_or_create_project(
        seeded_session,
        title="Second Niger Bridge",
        aliases=["2nd Niger Bridge", "Second Niger Bridge Link Road"],
        commitment_kind="infrastructure",
        sector="transport",
        region_id=anambra.id,
        institution_id=works_ministry.id,
        administration_label="Buhari Administration (2015-2023)",
        status="announced",
        announced_on=date(2014, 3, 10),
        fiscal_year=2018,
        source_name="Federal Ministry of Works",
        source_url="https://worksandhousing.gov.ng/second-niger-bridge",
    )
    assert created is True
    assert bridge.id is not None
    assert bridge.canonical_uid is not None and bridge.canonical_uid.startswith("GI-PRJ-")

    record_status_event(
        seeded_session,
        bridge.id,
        to_status="contract_awarded",
        title="FEC approves Second Niger Bridge main EPC contract",
        event_kind="award",
        event_date=date(2018, 8, 1),
        source_name="Federal Executive Council",
        source_url="https://statehouse.gov.ng/fec-2nd-niger-bridge",
        verification_status="official_claim",
    )
    record_status_event(
        seeded_session,
        bridge.id,
        to_status="under_implementation",
        title="Main river piers and approach viaduct construction ongoing",
        event_kind="progress_update",
        event_date=date(2020, 6, 15),
        source_name="Channels Television",
        source_url="https://channelstv.com/second-niger-bridge-progress",
        verification_status="official_claim",
    )
    record_status_event(
        seeded_session,
        bridge.id,
        to_status="completed",
        title="Physical bridge deck and toll plaza works completed",
        event_kind="progress_update",
        event_date=date(2022, 12, 15),
        source_name="Federal Ministry of Works",
        source_url="https://worksandhousing.gov.ng/second-niger-bridge-completed",
        verification_status="official_claim",
    )

    prior_attr = attribute_official(
        seeded_session,
        bridge.id,
        prior_official.id,
        "initiated_by",
        event_date=date(2018, 8, 1),
        administration_label="Buhari Administration (2015-2023)",
        responsibility_scope="historical_participation",
        source_name="Federal Ministry of Works",
        source_url="https://worksandhousing.gov.ng/second-niger-bridge-award",
        excerpt="Minister of Works and Housing Babatunde Fashola oversaw the Second Niger Bridge EPC contract.",
    )
    assert prior_attr.office_title_at_time == "Minister of Works and Housing"
    assert prior_attr.institution_id_at_time == works_ministry.id

    # Simulate departure from office at administration handover on 2023-05-29
    prior_position.ended_on = date(2023, 5, 29)
    prior_position.temporal_status = "former"
    seeded_session.add(prior_position)
    seeded_session.flush()

    # Succeeding administration official assumes office and inherits/commissions project
    succeeding_official = Official(
        slug="david-umahi-pc5",
        name="David Nweze Umahi",
        normalized_name="david nweze umahi",
        state_region_id=anambra.id,
        party_slug="apc",
        publication_status="verified",
        active=True,
    )
    seeded_session.add(succeeding_official)
    seeded_session.flush()
    assert succeeding_official.id is not None

    succeeding_position = Position(
        official_id=succeeding_official.id,
        institution_id=works_ministry.id,
        title="Minister of Works",
        branch="executive",
        mandate_kind="appointed",
        started_on=date(2023, 8, 21),
        ended_on=None,
        temporal_status="current",
        temporal_basis="corroborated",
        source_name="State House Abuja",
    )
    seeded_session.add(succeeding_position)
    seeded_session.flush()

    record_status_event(
        seeded_session,
        bridge.id,
        to_status="commissioned",
        title="Second Niger Bridge formally commissioned and opened to full commercial traffic",
        event_kind="commissioning",
        event_date=date(2023, 10, 15),
        source_name="Premium Times Nigeria",
        source_url="https://premiumtimesng.com/second-niger-bridge-commissioned",
        verification_status="independently_corroborated",
    )
    successor_attr = attribute_official(
        seeded_session,
        bridge.id,
        succeeding_official.id,
        "inherited_by",
        event_date=date(2023, 10, 15),
        administration_label="Tinubu Administration (2023-2027)",
        responsibility_scope="current_institutional_responsibility",
        source_name="Premium Times Nigeria",
        source_url="https://premiumtimesng.com/second-niger-bridge-handover",
        excerpt="Minister of Works David Umahi inherited oversight and commissioned full corridor operations.",
    )
    commissioned_attr = attribute_official(
        seeded_session,
        bridge.id,
        succeeding_official.id,
        "commissioned_by",
        event_date=date(2023, 10, 15),
        administration_label="Tinubu Administration (2023-2027)",
        responsibility_scope="current_institutional_responsibility",
        source_name="Premium Times Nigeria",
        source_url="https://premiumtimesng.com/second-niger-bridge-commissioned",
    )
    seeded_session.commit()

    # Verify permanent attributions & preserved office_title_at_time even after departure
    seeded_session.refresh(prior_position)
    seeded_session.refresh(prior_attr)
    seeded_session.refresh(successor_attr)
    assert prior_position.temporal_status == "former"
    assert prior_position.ended_on == date(2023, 5, 29)

    all_attrs = list(
        seeded_session.exec(
            select(ProjectOfficialAttribution).where(
                ProjectOfficialAttribution.project_id == bridge.id
            )
        )
    )
    assert len(all_attrs) == 3
    by_role = {(a.official_id, a.role): a for a in all_attrs}
    assert (prior_official.id, "initiated_by") in by_role
    assert (succeeding_official.id, "inherited_by") in by_role
    assert (succeeding_official.id, "commissioned_by") in by_role

    preserved_prior = by_role[(prior_official.id, "initiated_by")]
    assert preserved_prior.office_title_at_time == "Minister of Works and Housing"
    assert preserved_prior.institution_id_at_time == works_ministry.id
    assert preserved_prior.administration_label == "Buhari Administration (2015-2023)"
    assert preserved_prior.responsibility_scope == "historical_participation"

    assert successor_attr.office_title_at_time == "Minister of Works"
    assert successor_attr.administration_label == "Tinubu Administration (2023-2027)"
    assert commissioned_attr.office_title_at_time == "Minister of Works"

    insights = projects_intelligence_insights(seeded_session)
    assert insights["totals"]["multi_admin_count"] == 1
    assert insights["multi_administration_projects"][0]["slug"] == bridge.slug
    assert insights["multi_administration_projects"][0]["has_inherited_role"] is True

    resp = client.get(f"/projects/{bridge.slug}")
    assert resp.status_code == 200
    assert "Second Niger Bridge" in resp.text
    assert "Babatunde Raji Fashola" in resp.text
    assert "Minister of Works and Housing" in resp.text
    assert "David Nweze Umahi" in resp.text
    assert "Minister of Works" in resp.text


def test_lagos_calabar_coastal_highway_parent_child_no_double_counting(
    seeded_session: Session,
) -> None:
    """Lagos-Calabar Coastal Highway: Phase 1/2 stay distinct and zero financial double-counting occurs."""
    lagos = seeded_session.exec(
        select(AdminRegion).where(AdminRegion.slug == "lagos")
    ).one()
    works_ministry = _get_or_create_works_ministry(seeded_session)
    assert lagos.id is not None and works_ministry.id is not None

    parent, created_parent = resolve_or_create_project(
        seeded_session,
        title="Lagos-Calabar Coastal Highway",
        aliases=["Lagos Calabar Coastal Superhighway"],
        commitment_kind="infrastructure",
        sector="transport",
        region_id=lagos.id,
        institution_id=works_ministry.id,
        administration_label="Tinubu Administration (2023-2027)",
        fiscal_year=2024,
        status="under_implementation",
        source_name="Federal Ministry of Works",
        source_url="https://worksandhousing.gov.ng/lagos-calabar-coastal-highway",
    )
    phase1, created_p1 = resolve_or_create_project(
        seeded_session,
        title="Lagos-Calabar Coastal Highway Phase 1",
        commitment_kind="infrastructure",
        sector="transport",
        region_id=lagos.id,
        institution_id=works_ministry.id,
        administration_label="Tinubu Administration (2023-2027)",
        fiscal_year=2024,
        status="under_implementation",
        source_name="Federal Ministry of Works",
        source_url="https://worksandhousing.gov.ng/lagos-calabar-phase-1",
    )
    phase2, created_p2 = resolve_or_create_project(
        seeded_session,
        title="Lagos-Calabar Coastal Highway Phase 2",
        commitment_kind="infrastructure",
        sector="transport",
        region_id=lagos.id,
        institution_id=works_ministry.id,
        administration_label="Tinubu Administration (2023-2027)",
        fiscal_year=2025,
        status="contract_awarded",
        source_name="Federal Ministry of Works",
        source_url="https://worksandhousing.gov.ng/lagos-calabar-phase-2",
    )

    assert created_parent is True
    assert created_p1 is True
    assert created_p2 is True
    assert parent.id is not None and phase1.id is not None and phase2.id is not None
    assert len({parent.id, phase1.id, phase2.id}) == 3
    assert len({parent.canonical_uid, phase1.canonical_uid, phase2.canonical_uid}) == 3

    # Roman numeral variant of Phase 1 maps back to Phase 1, NOT Phase 2
    phase1_roman, created_roman = resolve_or_create_project(
        seeded_session,
        title="Lagos-Calabar Coastal Highway Phase I",
        commitment_kind="infrastructure",
        sector="transport",
        region_id=lagos.id,
        source_name="Channels Television",
    )
    assert created_roman is False
    assert phase1_roman.id == phase1.id

    link_projects(
        seeded_session,
        parent.id,
        phase1.id,
        "parent_of",
        notes="Phase 1 (Ahmadu Bello Way to Lekki Deep Sea Port, 47.47km)",
        source_name="Federal Ministry of Works",
    )
    link_projects(
        seeded_session,
        parent.id,
        phase2.id,
        "parent_of",
        notes="Phase 2 (Lekki to Ogun-Ondo border, 55km)",
        source_name="Federal Ministry of Works",
    )

    seeded_session.refresh(parent)
    seeded_session.refresh(phase1)
    seeded_session.refresh(phase2)
    assert parent.counts_toward_totals is True
    assert phase1.parent_project_id == parent.id
    assert phase2.parent_project_id == parent.id
    assert phase1.counts_toward_totals is False
    assert phase2.counts_toward_totals is False

    # Record overlapping parent + child financials to verify zero double-counting
    record_financial_item(
        seeded_session,
        parent.id,
        stage_kind="estimated_cost",
        amount_original=15_000_000_000_000.0,
        currency="NGN",
        fiscal_year=2024,
        verification_status="official_claim",
        source_name="Federal Ministry of Works",
    )
    record_financial_item(
        seeded_session,
        parent.id,
        stage_kind="contract_award",
        amount_original=2_660_000_000_000.0,
        currency="NGN",
        fiscal_year=2024,
        verification_status="official_claim",
        source_name="Federal Executive Council",
    )
    record_financial_item(
        seeded_session,
        phase1.id,
        stage_kind="contract_award",
        amount_original=1_060_000_000_000.0,
        currency="NGN",
        fiscal_year=2024,
        verification_status="official_claim",
        source_name="Federal Executive Council",
    )
    record_financial_item(
        seeded_session,
        phase2.id,
        stage_kind="contract_award",
        amount_original=1_600_000_000_000.0,
        currency="NGN",
        fiscal_year=2025,
        verification_status="official_claim",
        source_name="Federal Executive Council",
    )
    seeded_session.commit()

    agg = aggregate_financials_deduplicated(seeded_session, [parent, phase1, phase2])
    assert agg["included_projects"] == 1
    assert agg["excluded_projects"] == 2
    assert agg["by_stage"]["estimated_cost"] == 15_000_000_000_000.0
    assert agg["by_stage"]["contract_award"] == 2_660_000_000_000.0

    insights = projects_intelligence_insights(seeded_session)
    assert insights["totals"]["total_verified"] == 3
    assert insights["totals"]["counted_for_totals"] == 1
    assert insights["totals"]["excluded_children_or_superseded"] == 2
    assert insights["announced_vs_secured_financing"]["by_stage"]["contract_award"] == 2_660_000_000_000.0

    guardian = run_all_checks(seeded_session)
    by_id = {chk["id"]: chk for chk in guardian["checks"]}
    assert by_id["projects_duplicate_and_attribution_integrity"]["status"] == "pass"
    assert by_id["projects_financial_double_count_guard"]["status"] == "pass"


def test_mambilla_hydroelectric_syndication_conflict_and_no_new_evidence(
    seeded_session: Session,
) -> None:
    """Mambilla Hydroelectric: syndicated wire doesn't corroborate, conflicts don't overwrite, silence != abandoned."""
    source = seeded_session.exec(
        select(Source).where(Source.slug == "premium-times-ng")
    ).one()
    assert source.id is not None

    base_dt = datetime(2025, 1, 10, 9, 0, tzinfo=timezone.utc)
    syndicated_excerpt = (
        "The Federal Government has signed a $5.8 billion memorandum of understanding with "
        "consortium partners for the 3,050MW Mambilla Hydroelectric Power Project in Taraba State."
    )

    # Two distinct media domains carrying the identical syndicated wire excerpt
    seeded_session.add(
        CuratedItem(
            source_id=source.id,
            title="FG signs $5.8 billion MoU for Mambilla Hydroelectric Power Project",
            url="https://channelstv.com/news/mambilla-hydroelectric-mou",
            publisher_domain="channelstv.com",
            summary=syndicated_excerpt,
            published_at=base_dt,
            fetched_at=base_dt,
        )
    )
    seeded_session.add(
        CuratedItem(
            source_id=source.id,
            title="Nigeria inks $5.8bn MoU on Mambilla Hydroelectric Power Project",
            url="https://punchng.com/news/mambilla-hydroelectric-mou",
            publisher_domain="punchng.com",
            summary=syndicated_excerpt,
            published_at=base_dt + timedelta(hours=2),
            fetched_at=base_dt + timedelta(hours=2),
        )
    )
    seeded_session.commit()

    disc_mou = discover_projects_from_items(seeded_session, limit=20)
    assert disc_mou["signals_found"] == 2
    assert disc_mou["projects_created"] == 1

    mambilla = seeded_session.exec(select(GovernmentProject)).one()
    assert mambilla.id is not None
    assert "Mambilla Hydroelectric Power Project" in mambilla.title
    assert mambilla.status == "mou_signed"

    mou_events = list(
        seeded_session.exec(
            select(ProjectStatusEvent).where(
                ProjectStatusEvent.project_id == mambilla.id,
                ProjectStatusEvent.to_status == "mou_signed",
            )
        )
    )
    assert len(mou_events) == 2
    assert all(
        ev.verification_status != "independently_corroborated" for ev in mou_events
    ), "Syndicated wire excerpt across two outlets must not grant independently_corroborated"

    # Transition Mambilla into delayed dispute status
    record_status_event(
        seeded_session,
        mambilla.id,
        to_status="delayed",
        title="Mambilla Hydroelectric Power Project stalled amid Sunrise arbitration dispute",
        event_kind="delay",
        event_date=date(2025, 3, 1),
        source_name="Premium Times Nigeria",
        source_url="https://premiumtimesng.com/mambilla-arbitration-delay",
        verification_status="official_claim",
    )
    seeded_session.commit()

    # Conflicting media report falsely claims commissioning while project is delayed
    seeded_session.add(
        CuratedItem(
            source_id=source.id,
            title="FG commissions Mambilla Hydroelectric Power Project",
            url="https://example-outlet.ng/mambilla-commissioned-claim",
            publisher_domain="example-outlet.ng",
            summary="A disputed social media release claimed the Mambilla Hydroelectric Power Project in Taraba State was commissioned.",
            published_at=base_dt + timedelta(days=60),
            fetched_at=base_dt + timedelta(days=60),
        )
    )
    seeded_session.commit()

    disc_conflict = discover_projects_from_items(seeded_session, limit=20)
    assert disc_conflict["conflicts_flagged"] >= 1

    seeded_session.refresh(mambilla)
    assert mambilla.status == "delayed", "Conflicting report must not overwrite existing status"

    conflict_events = list(
        seeded_session.exec(
            select(ProjectStatusEvent).where(
                ProjectStatusEvent.project_id == mambilla.id,
                ProjectStatusEvent.event_kind == "conflict_flag",
            )
        )
    )
    assert len(conflict_events) == 1
    assert conflict_events[0].verification_status == "conflicting"
    assert conflict_events[0].to_status == "delayed"

    # Proactive follow-up monitoring finds no new evidence -> status preserved, never marked abandoned
    monitor_dt = datetime(2025, 10, 15, 12, 0, tzinfo=timezone.utc)
    mon_stats = run_project_followup_batch(
        seeded_session,
        project_id=mambilla.id,
        now=monitor_dt,
        search_fetcher=lambda proj, query: [],
    )
    assert mon_stats["monitored"] == 1
    assert mon_stats["no_new_evidence"] == 1

    seeded_session.refresh(mambilla)
    assert mambilla.status == "delayed"
    assert mambilla.next_monitor_at is not None

    runs = list(
        seeded_session.exec(
            select(ProjectMonitoringRun).where(
                ProjectMonitoringRun.project_id == mambilla.id
            )
        )
    )
    assert len(runs) == 1
    assert runs[0].outcome == "no_new_evidence"

    # Guardian flags unresolved conflict and reconciliation refuses to alter conflicted status
    guardian = run_all_checks(seeded_session)
    by_id = {chk["id"]: chk for chk in guardian["checks"]}
    assert by_id["projects_lifecycle_and_evidence_integrity"]["status"] == "warn"

    recon = reconcile_project_guardian_issues(seeded_session, now=monitor_dt)
    assert recon["escalated_conflicts"] >= 1
    seeded_session.refresh(mambilla)
    assert mambilla.status == "delayed"


def test_lekki_deep_sea_port_ppp_dfi_reports_web_guardian_and_alerts(
    seeded_session: Session,
    client: TestClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Lekki Deep Sea Port: PPP + DFI + non-binding MOU vs binding contractor, USD/NGN ledger, web, PDFs, Guardian, alerts."""
    monkeypatch.setenv("EVIDENCE_VAULT_ROOT", str(tmp_path))
    get_settings.cache_clear()

    lagos = seeded_session.exec(
        select(AdminRegion).where(AdminRegion.slug == "lagos")
    ).one()
    assert lagos.id is not None

    # Create consortium, DFI funding institution, non-binding MOU partner, and binding EPC contractor
    consortium = Institution(
        slug="lekki-port-lftz-enterprise-pc5",
        name="Lekki Port LFTZ Enterprise Limited",
        normalized_name="lekki port lftz enterprise limited",
        kind="consortium",
        country_code="NG",
        domicile_country_code="NG",
        region_id=lagos.id,
        description="Special purpose vehicle for the Lekki Deep Sea Port PPP concession.",
    )
    dfi = Institution(
        slug="africa-finance-corporation-pc5",
        name="Africa Finance Corporation",
        normalized_name="africa finance corporation",
        kind="dfi",
        country_code="NG",
        domicile_country_code="NG",
        description="Multilateral development finance institution funding African infrastructure.",
    )
    mou_partner = Institution(
        slug="atlantic-maritime-mou-partner-pc5",
        name="Atlantic Maritime Trade Consortium",
        normalized_name="atlantic maritime trade consortium",
        kind="company",
        country_code="NG",
        domicile_country_code="SG",
    )
    contractor = Institution(
        slug="china-harbour-engineering-pc5",
        name="China Harbour Engineering Company Nigeria",
        normalized_name="china harbour engineering company nigeria",
        kind="company",
        country_code="NG",
        domicile_country_code="CN",
        registration_number="RC-901234",
    )
    seeded_session.add_all([consortium, dfi, mou_partner, contractor])
    seeded_session.flush()
    assert (
        consortium.id is not None
        and dfi.id is not None
        and mou_partner.id is not None
        and contractor.id is not None
    )

    lekki, created = resolve_or_create_project(
        seeded_session,
        title="Lekki Deep Sea Port",
        aliases=["Lekki Deepwater Port"],
        commitment_kind="ppp",
        sector="transport",
        region_id=lagos.id,
        institution_id=consortium.id,
        administration_label="Buhari Administration (2015-2023)",
        fiscal_year=2023,
        status="financing_secured",
        announced_on=date(2019, 10, 23),
        signed_on=date(2020, 4, 15),
        financing_structure="45-year Build-Own-Operate-Transfer (BOOT) PPP with DFI debt and equity.",
        deliverables="1.2 million TEU initial container terminal capacity and 16.5m deepwater berth.",
        source_name="Nigerian Ports Authority",
        source_url="https://nigerianports.gov.ng/lekki-deep-sea-port",
    )
    assert created is True
    assert lekki.id is not None

    jv_role = attribute_organization(
        seeded_session,
        lekki.id,
        consortium.id,
        "joint_venture_partner",
        is_binding_contract=True,
        share_pct=75.0,
        source_name="Nigerian Ports Authority",
    )
    dfi_role = attribute_organization(
        seeded_session,
        lekki.id,
        dfi.id,
        "funding_institution",
        is_binding_contract=True,
        source_name="Africa Finance Corporation",
        source_url="https://africafc.org/lekki-deep-sea-port",
    )
    # Deliberately pass is_binding_contract=True on mou_partner to verify non-binding guard
    mou_role = attribute_organization(
        seeded_session,
        lekki.id,
        mou_partner.id,
        "mou_partner",
        is_binding_contract=True,
        source_name="NIPC",
    )
    epc_role = attribute_organization(
        seeded_session,
        lekki.id,
        contractor.id,
        "contractor",
        source_name="Nigerian Ports Authority",
    )
    assert jv_role.is_binding_contract is True
    assert dfi_role.is_binding_contract is True
    assert mou_role.is_binding_contract is False
    assert epc_role.is_binding_contract is True

    # Multi-currency USD + NGN ledger across announced, secured, and confirmed expenditure
    record_financial_item(
        seeded_session,
        lekki.id,
        stage_kind="announced_investment",
        amount_original=1_500_000_000.0,
        currency="USD",
        fx_rate_to_ngn=1500.0,
        valuation_date=date(2020, 4, 15),
        fiscal_year=2020,
        verification_status="official_claim",
        source_name="Nigerian Ports Authority",
    )
    record_financial_item(
        seeded_session,
        lekki.id,
        stage_kind="financing_secured",
        amount_original=629_000_000.0,
        currency="USD",
        fx_rate_to_ngn=1500.0,
        valuation_date=date(2021, 5, 1),
        fiscal_year=2021,
        verification_status="verified_documentary",
        source_name="Africa Finance Corporation",
    )
    record_financial_item(
        seeded_session,
        lekki.id,
        stage_kind="confirmed_expenditure",
        amount_original=450_000_000_000.0,
        currency="NGN",
        valuation_date=date(2023, 1, 20),
        fiscal_year=2023,
        verification_status="verified_documentary",
        source_name="Federal Ministry of Transportation",
    )

    breakdown = project_financial_breakdown(seeded_session, lekki.id)
    assert breakdown["current_by_stage"]["announced_investment"]["currency"] == "USD"
    assert breakdown["current_by_stage"]["financing_secured"]["currency"] == "USD"
    assert breakdown["current_by_stage"]["confirmed_expenditure"]["currency"] == "NGN"
    assert breakdown["currency_totals_ngn"]["USD"] == pytest.approx(
        (1_500_000_000.0 + 629_000_000.0) * 1500.0
    )
    assert breakdown["currency_totals_ngn"]["NGN"] == pytest.approx(450_000_000_000.0)

    # Active signed bilateral MOU record so mou-agreements-monitor also includes live MOU data
    active_mou, _ = resolve_or_create_project(
        seeded_session,
        title="Lekki Maritime Free Zone Bilateral Logistics MOU",
        commitment_kind="mou",
        sector="transport",
        region_id=lagos.id,
        institution_id=consortium.id,
        status="mou_signed",
        signed_on=date(2025, 6, 1),
        mou_expires_on=date(2027, 6, 1),
        source_name="NIPC",
    )
    assert active_mou.id is not None
    record_financial_item(
        seeded_session,
        active_mou.id,
        stage_kind="announced_investment",
        amount_original=250_000_000.0,
        currency="USD",
        fx_rate_to_ngn=1500.0,
        fiscal_year=2025,
        verification_status="official_claim",
        source_name="NIPC",
    )

    # Subscribe to Lekki alerts and emit two syndicated NAN wire status events on same date
    sub = subscribe_watchlist(
        seeded_session,
        project_id=lekki.id,
        email="ports-watch@example.ng",
    )
    assert sub.id is not None

    record_status_event(
        seeded_session,
        lekki.id,
        to_status="under_implementation",
        title="Lekki Deep Sea Port breakwater and berth construction accelerates",
        event_kind="groundbreaking",
        event_date=date(2022, 3, 10),
        source_name="News Agency of Nigeria",
        source_url="https://nannews.ng/lekki-port-construction",
        verification_status="official_claim",
    )
    record_status_event(
        seeded_session,
        lekki.id,
        to_status="under_implementation",
        title="Lekki Deep Sea Port breakwater and berth construction accelerates (reprint)",
        event_kind="groundbreaking",
        event_date=date(2022, 3, 10),
        source_name="NAN",
        source_url="https://dailypost.ng/lekki-port-nan-reprint",
        verification_status="official_claim",
    )

    alert_first = dispatch_project_event_alerts(seeded_session)
    assert alert_first["queued"] == 1
    assert alert_first["deduped"] == 1

    alert_second = dispatch_project_event_alerts(seeded_session)
    assert alert_second["queued"] == 0
    assert alert_second["deduped"] == 2

    alert_rows = list(
        seeded_session.exec(
            select(AlertEvent).where(AlertEvent.subscription_id == sub.id)
        )
    )
    assert len(alert_rows) == 1

    # Advance Lekki through completion, commissioning, and commercial operations
    record_status_event(
        seeded_session,
        lekki.id,
        to_status="completed",
        title="Lekki Deep Sea Port Phase 1 marine works completed",
        event_kind="progress_update",
        event_date=date(2022, 10, 31),
        source_name="Nigerian Ports Authority",
        verification_status="official_claim",
    )
    record_status_event(
        seeded_session,
        lekki.id,
        to_status="commissioned",
        title="Lekki Deep Sea Port formally commissioned in Lagos",
        event_kind="commissioning",
        event_date=date(2023, 1, 23),
        source_name="State House Abuja",
        verification_status="official_claim",
    )
    record_status_event(
        seeded_session,
        lekki.id,
        to_status="operational",
        title="Lekki Deep Sea Port commences commercial container vessel operations",
        event_kind="operational",
        event_date=date(2023, 4, 1),
        source_name="Premium Times Nigeria",
        source_url="https://premiumtimesng.com/lekki-port-operational",
        verification_status="independently_corroborated",
    )
    # Keep active MOU monitoring schedule fresh so Guardian check #14 passes cleanly
    future_monitor = datetime.now(timezone.utc) + timedelta(days=20)
    active_mou.next_monitor_at = future_monitor
    lekki.next_monitor_at = future_monitor
    seeded_session.add_all([active_mou, lekki])
    seeded_session.commit()

    # Verify /projects/{slug} and /institutions/{slug} rendering
    proj_resp = client.get(f"/projects/{lekki.slug}")
    assert proj_resp.status_code == 200
    assert "Lekki Deep Sea Port" in proj_resp.text
    assert "Africa Finance Corporation" in proj_resp.text
    assert "China Harbour Engineering Company Nigeria" in proj_resp.text
    assert "Atlantic Maritime Trade Consortium" in proj_resp.text
    assert "USD 1.50B" in proj_resp.text
    assert "USD 629.00M" in proj_resp.text
    assert "450.00B" in proj_resp.text

    for inst_obj in (dfi, mou_partner, contractor):
        inst_resp = client.get(f"/institutions/{inst_obj.slug}")
        assert inst_resp.status_code == 200
        assert inst_obj.name in inst_resp.text
        assert "Lekki Deep Sea Port" in inst_resp.text

    # Generate PDF reports: mou-agreements-monitor & investment-commitments-report
    mou_pdf, mou_rec = generate_report_pdf(seeded_session, "mou-agreements-monitor")
    inv_pdf, inv_rec = generate_report_pdf(seeded_session, "investment-commitments-report")
    assert mou_pdf.startswith(b"%PDF") and len(mou_pdf) > 1000
    assert inv_pdf.startswith(b"%PDF") and len(inv_pdf) > 1000
    assert mou_rec is not None and mou_rec.file_path and Path(mou_rec.file_path).is_file()
    assert inv_rec is not None and inv_rec.file_path and Path(inv_rec.file_path).is_file()
    assert isinstance(json.loads(mou_rec.summary_json), dict)
    assert isinstance(json.loads(inv_rec.summary_json), dict)

    # Verify Guardian checks run accurately (all 4 project checks pass cleanly)
    guardian_clean = run_all_checks(seeded_session)
    assert len(guardian_clean["checks"]) == 15
    clean_by_id = {chk["id"]: chk for chk in guardian_clean["checks"]}
    assert clean_by_id["projects_duplicate_and_attribution_integrity"]["status"] == "pass"
    assert clean_by_id["projects_lifecycle_and_evidence_integrity"]["status"] == "pass"
    assert clean_by_id["projects_financial_double_count_guard"]["status"] == "pass"
    assert clean_by_id["projects_monitoring_and_mou_expiry"]["status"] == "pass"

    # Introduce an overdue expired MOU and verify Guardian accurately transitions check #14 to warn
    active_mou.mou_expires_on = date.today() - timedelta(days=5)
    seeded_session.add(active_mou)
    seeded_session.commit()

    guardian_warn = run_all_checks(seeded_session)
    warn_by_id = {chk["id"]: chk for chk in guardian_warn["checks"]}
    assert warn_by_id["projects_monitoring_and_mou_expiry"]["status"] == "warn"

    # Verify clean model invariants persisted
    fin_items = list(
        seeded_session.exec(
            select(ProjectFinancialItem).where(ProjectFinancialItem.project_id == lekki.id)
        )
    )
    assert len(fin_items) == 3
    org_roles = list(
        seeded_session.exec(
            select(ProjectOrganizationRole).where(ProjectOrganizationRole.project_id == lekki.id)
        )
    )
    assert len(org_roles) == 4
