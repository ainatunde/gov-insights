"""Comprehensive PC-2 tests for project discovery, adaptive monitoring, historical backfill, and Guardian checks."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

from sqlmodel import Session, select

from app.curation.google_news import NIGERIA_BEATS
from app.guardian.checks import reconcile_project_guardian_issues, run_all_checks
from app.models import (
    AdminRegion,
    Country,
    CuratedItem,
    CuratedItemOfficial,
    EnrichmentTask,
    GovernmentProject,
    Institution,
    Official,
    Position,
    ProjectFinancialItem,
    ProjectMonitoringRun,
    ProjectOfficialAttribution,
    ProjectOrganizationRole,
    ProjectRelation,
    ProjectStatusEvent,
    Source,
    SourceType,
    utcnow,
)
from app.projects.discovery import discover_projects_from_items, extract_project_signal
from app.projects.monitor import (
    compute_adaptive_cadence_days,
    discover_project_monitoring_tasks,
    run_historical_backfill_batch,
    run_project_followup_batch,
)
from app.scheduler import start_scheduler, stop_scheduler


def _utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _ensure_country_and_source(session: Session) -> Source:
    if session.get(Country, "NG") is None:
        session.add(Country(code="NG", name="Nigeria"))
        session.flush()
    source = session.exec(select(Source).where(Source.slug == "google-news-beats")).first()
    if source is None:
        source = Source(
            slug="google-news-beats",
            name="Google News Nigeria Beats",
            source_type=SourceType.GOOGLE_NEWS.value,
            url="https://news.google.com/rss",
            country_code="NG",
            weight=1.0,
            active=True,
        )
        session.add(source)
        session.flush()
    return source


def test_google_news_beats_and_project_signal_extraction() -> None:
    beat_categories = {cat for cat, _ in NIGERIA_BEATS}
    assert {"infrastructure_projects", "mou_investments", "ppp_procurement"}.issubset(beat_categories)

    mou_signal = extract_project_signal(
        "Federal Government signs $1.5 billion MoU for Kaduna-Kano Solar Power Grid",
        "Preliminary memorandum of understanding signed in Abuja.",
    )
    assert mou_signal is not None
    assert mou_signal["commitment_kind"] == "mou"
    assert mou_signal["to_status"] == "mou_signed"
    assert mou_signal["is_mou_only"] is True
    assert any(
        item["stage_kind"] == "announced_investment"
        and item["amount"] == 1_500_000_000.0
        and item["currency"] == "USD"
        for item in mou_signal["monetary_amounts"]
    )

    award_signal = extract_project_signal(
        "FG awards ₦42 billion contract for Abuja-Kano Expressway rehabilitation",
        "Federal Executive Council approves binding construction contract.",
    )
    assert award_signal is not None
    assert award_signal["to_status"] == "contract_awarded"
    assert award_signal["is_mou_only"] is False
    assert any(
        item["stage_kind"] == "contract_award"
        and item["amount"] == 42_000_000_000.0
        and item["currency"] == "NGN"
        for item in award_signal["monetary_amounts"]
    )

    non_project = extract_project_signal(
        "Senate adjourns plenary session until next Tuesday",
        "Lawmakers debated procedural rules in Abuja.",
    )
    assert non_project is None


def test_discover_projects_from_items_idempotency_attribution_and_conflicts(session: Session) -> None:
    source = _ensure_country_and_source(session)
    assert source.id is not None

    official = Official(
        slug="adebayo-adelabu",
        name="Adebayo Adelabu",
        normalized_name="adebayo adelabu",
        publication_status="verified",
        active=True,
    )
    session.add(official)
    session.flush()
    assert official.id is not None

    mou_item = CuratedItem(
        source_id=source.id,
        title="Minister signs $1.5 billion MoU for Ogun Solar Power Plant",
        url="https://punchng.com/ogun-solar-mou-2026",
        publisher_domain="punchng.com",
        summary="The Minister signed a $1.5 billion preliminary memorandum of understanding for the Ogun Solar Power Plant.",
        published_at=datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc),
        category="mou_investments",
    )
    session.add(mou_item)
    session.flush()
    assert mou_item.id is not None

    session.add(CuratedItemOfficial(item_id=mou_item.id, official_id=official.id))
    session.commit()

    stats_first = discover_projects_from_items(session)
    assert stats_first["projects_created"] == 1
    assert stats_first["events_created"] >= 1
    assert stats_first["financials_created"] == 1
    assert stats_first["conflicts_flagged"] == 0

    project = session.exec(select(GovernmentProject)).one()
    assert project.id is not None
    assert project.status == "mou_signed"
    assert project.commitment_kind == "mou"

    attributions = list(
        session.exec(
            select(ProjectOfficialAttribution).where(
                ProjectOfficialAttribution.project_id == project.id
            )
        )
    )
    assert len(attributions) == 1
    assert attributions[0].official_id == official.id
    assert attributions[0].role == "signed_by"

    financials = list(
        session.exec(
            select(ProjectFinancialItem).where(ProjectFinancialItem.project_id == project.id)
        )
    )
    assert len(financials) == 1
    assert financials[0].stage_kind == "announced_investment"
    assert financials[0].amount_original == 1_500_000_000.0
    assert financials[0].currency == "USD"

    binding_roles = list(
        session.exec(
            select(ProjectOrganizationRole).where(
                ProjectOrganizationRole.project_id == project.id,
                ProjectOrganizationRole.is_binding_contract == True,  # noqa: E712
            )
        )
    )
    assert binding_roles == []

    # Re-running discovery over the same items must be 100% idempotent.
    stats_repeat = discover_projects_from_items(session)
    assert stats_repeat["projects_created"] == 0
    assert stats_repeat["events_created"] == 0
    assert stats_repeat["financials_created"] == 0
    assert stats_repeat["conflicts_flagged"] == 0

    # Simulate project now cancelled, then ingest a conflicting report claiming completion/commissioning.
    project.status = "cancelled"
    session.add(project)
    session.commit()

    conflicting_item = CuratedItem(
        source_id=source.id,
        title="President commissions Ogun Solar Power Plant",
        url="https://guardian.ng/ogun-solar-commissioned-2026",
        publisher_domain="guardian.ng",
        summary="A new report claims the Ogun Solar Power Plant has been completed and inaugurated.",
        published_at=datetime(2026, 12, 10, 14, 0, tzinfo=timezone.utc),
        category="infrastructure_projects",
    )
    session.add(conflicting_item)
    session.commit()

    stats_conflict = discover_projects_from_items(session)
    assert stats_conflict["projects_created"] == 0
    assert stats_conflict["conflicts_flagged"] == 1

    session.refresh(project)
    assert project.status == "cancelled"

    conflict_events = list(
        session.exec(
            select(ProjectStatusEvent).where(
                ProjectStatusEvent.project_id == project.id,
                ProjectStatusEvent.verification_status == "conflicting",
            )
        )
    )
    assert len(conflict_events) == 1
    assert conflict_events[0].event_kind == "conflict_flag"


def test_adaptive_cadence_followup_monitoring_and_no_new_evidence(session: Session) -> None:
    ref_now = datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc)

    high_val_active = GovernmentProject(
        slug="high-val-active",
        title="High Value Highway",
        status="under_implementation",
        budgeted_ngn=60_000_000_000.0,
        source_name="Public Record",
    )
    assert compute_adaptive_cadence_days(high_val_active, now=ref_now) == 7

    near_deadline = GovernmentProject(
        slug="near-deadline",
        title="Near Deadline Bridge",
        status="contract_awarded",
        budgeted_ngn=5_000_000_000.0,
        expected_completion_on=ref_now.date() + timedelta(days=45),
        source_name="Public Record",
    )
    assert compute_adaptive_cadence_days(near_deadline, now=ref_now) == 7

    mid_active = GovernmentProject(
        slug="mid-active",
        title="Mid Size Water Scheme",
        status="under_implementation",
        budgeted_ngn=5_000_000_000.0,
        source_name="Public Record",
    )
    assert compute_adaptive_cadence_days(mid_active, now=ref_now) == 14

    mou_expiring_soon = GovernmentProject(
        slug="mou-expiring",
        title="MOU Energy Corridor",
        commitment_kind="mou",
        status="mou_signed",
        mou_expires_on=ref_now.date() + timedelta(days=90),
        source_name="Public Record",
    )
    assert compute_adaptive_cadence_days(mou_expiring_soon, now=ref_now) == 14

    announced_proj = GovernmentProject(
        slug="announced-proj",
        title="Announced Broadband Ring",
        status="announced",
        budgeted_ngn=1_000_000_000.0,
        source_name="Public Record",
    )
    assert compute_adaptive_cadence_days(announced_proj, now=ref_now) == 30

    for term_status in ("completed", "operational", "cancelled"):
        term_proj = GovernmentProject(
            slug=f"term-{term_status}",
            title=f"Terminal {term_status}",
            status=term_status,
            source_name="Public Record",
        )
        assert compute_adaptive_cadence_days(term_proj, now=ref_now) == 90

    # Persist a due mid-size active project for task discovery and follow-up monitoring.
    tracked = GovernmentProject(
        canonical_uid="GI-PRJ-2026-0001",
        slug="abuja-metro-extension",
        title="Abuja Metro Rail Extension",
        sector="transport",
        status="contract_awarded",
        budgeted_ngn=10_000_000_000.0,
        source_name="Federal Ministry of Transport",
        next_monitor_at=None,
    )
    session.add(tracked)
    session.commit()
    session.refresh(tracked)
    assert tracked.id is not None

    disc_first = discover_project_monitoring_tasks(session, now=ref_now)
    assert disc_first["created"] == 1
    assert disc_first["skipped_existing"] == 0

    tasks = list(
        session.exec(
            select(EnrichmentTask).where(
                EnrichmentTask.target_kind == "project",
                EnrichmentTask.task_kind == "project_followup",
                EnrichmentTask.project_id == tracked.id,
            )
        )
    )
    assert len(tasks) == 1
    assert tasks[0].status == "pending"

    disc_repeat = discover_project_monitoring_tasks(session, now=ref_now)
    assert disc_repeat["created"] == 0
    assert disc_repeat["skipped_existing"] == 1

    # Silence / no new evidence must NOT alter project.status to abandoned/cancelled.
    res_silent = run_project_followup_batch(
        session,
        now=ref_now,
        search_fetcher=lambda proj, query: [],
    )
    assert res_silent["monitored"] == 1
    assert res_silent["no_new_evidence"] == 1

    session.refresh(tracked)
    assert tracked.status == "contract_awarded"
    assert tracked.monitor_cadence_days == 14
    assert _utc(tracked.next_monitor_at) == ref_now + timedelta(days=14)

    silent_runs = list(
        session.exec(
            select(ProjectMonitoringRun)
            .where(ProjectMonitoringRun.project_id == tracked.id)
            .order_by(ProjectMonitoringRun.id)
        )
    )
    assert len(silent_runs) == 1
    assert silent_runs[0].outcome == "no_new_evidence"

    # Follow-up with material status evidence records ProjectStatusEvent & material_change outcome.
    ref_later = ref_now + timedelta(days=15)
    res_update = run_project_followup_batch(
        session,
        now=ref_later,
        search_fetcher=lambda proj, query: [
            {
                "title": "Contractor mobilises equipment to Abuja Metro Rail Extension site",
                "summary": "Physical construction works have started along Lot 2.",
                "to_status": "under_implementation",
                "event_kind": "status_change",
                "source_name": "Channels TV",
                "source_url": "https://channelstv.com/abuja-metro-update-1",
                "event_date": "2026-12-30",
                "verification_status": "official_claim",
                "confidence": 0.85,
            }
        ],
    )
    assert res_update["monitored"] == 1
    assert res_update["material_changes"] == 1

    session.refresh(tracked)
    assert tracked.status == "under_implementation"

    events = list(
        session.exec(
            select(ProjectStatusEvent).where(ProjectStatusEvent.project_id == tracked.id)
        )
    )
    assert len(events) == 1
    assert events[0].to_status == "under_implementation"

    latest_run = session.exec(
        select(ProjectMonitoringRun)
        .where(ProjectMonitoringRun.project_id == tracked.id)
        .order_by(ProjectMonitoringRun.id.desc())  # type: ignore[union-attr]
    ).first()
    assert latest_run is not None
    assert latest_run.outcome in ("material_change", "new_evidence")


def test_historical_backfill_batch_and_scheduler_registration(session: Session) -> None:
    if session.get(Country, "NG") is None:
        session.add(Country(code="NG", name="Nigeria"))
        session.flush()
    lagos = AdminRegion(slug="lagos", name="Lagos", kind="state", country_code="NG")
    session.add(lagos)
    ministry = Institution(
        slug="federal-ministry-of-works",
        name="Federal Ministry of Works",
        normalized_name="federal ministry of works",
        kind="ministry",
        country_code="NG",
    )
    session.add(ministry)
    official = Official(
        slug="babatunde-fashola",
        name="Babatunde Fashola",
        normalized_name="babatunde fashola",
        publication_status="verified",
        active=True,
    )
    session.add(official)
    session.flush()
    assert ministry.id is not None
    assert official.id is not None

    session.add(
        Position(
            official_id=official.id,
            institution_id=ministry.id,
            title="Minister of Works and Housing",
            branch="executive",
            started_on=date(2019, 8, 21),
            ended_on=date(2023, 5, 29),
            temporal_status="former",
            source_name="Official Gazette",
        )
    )
    session.commit()

    records = [
        {
            "title": "Lagos-Ibadan Expressway Reconstruction",
            "commitment_kind": "infrastructure",
            "sector": "transport",
            "region_slug": "lagos",
            "institution_id": ministry.id,
            "administration_label": "Buhari Administration (2015-2023)",
            "status": "completed",
            "announced_on": "2018-06-15",
            "signed_on": "2018-07-01",
            "budgeted_ngn": 311_000_000_000.0,
            "fiscal_year": 2018,
            "source_name": "Federal Ministry of Works",
            "source_url": "https://works.gov.ng/lagos-ibadan",
            "status_events": [
                {
                    "to_status": "completed",
                    "title": "Expressway commissioned",
                    "event_date": "2023-05-20",
                    "source_name": "State House",
                    "source_url": "https://statehouse.gov.ng/lagos-ibadan-done",
                }
            ],
            "financial_items": [
                {
                    "stage_kind": "contract_award",
                    "amount_original": 311_000_000_000.0,
                    "currency": "NGN",
                    "valuation_date": "2018-07-01",
                    "fiscal_year": 2018,
                    "source_name": "BPP",
                }
            ],
            "officials": [
                {
                    "official_id": official.id,
                    "role": "commissioned_by",
                    "event_date": "2023-05-20",
                    "administration_label": "Buhari Administration (2015-2023)",
                }
            ],
            "organizations": [
                {
                    "name": "Julius Berger Nigeria Plc",
                    "role": "contractor",
                    "is_binding_contract": True,
                }
            ],
        },
        {
            "title": "Lagos-Ibadan Expressway Reconstruction Section 1",
            "commitment_kind": "infrastructure",
            "sector": "transport",
            "region_slug": "lagos",
            "institution_id": ministry.id,
            "administration_label": "Buhari Administration (2015-2023)",
            "status": "completed",
            "announced_on": "2018-06-15",
            "budgeted_ngn": 134_000_000_000.0,
            "fiscal_year": 2018,
            "source_name": "Federal Ministry of Works",
            "relations": [
                {
                    "relation_kind": "parent_of",
                    "direction": "incoming",
                    "source_title": "Lagos-Ibadan Expressway Reconstruction",
                }
            ],
        },
    ]

    first = run_historical_backfill_batch(session, records=records)
    assert first["errors"] == []
    assert first["processed"] == 2
    assert first["created"] == 2
    assert first["matched"] == 0
    assert first["events_added"] == 1
    assert first["financials_added"] == 1
    assert first["attributions_added"] == 1

    second = run_historical_backfill_batch(session, records=records)
    assert second["errors"] == []
    assert second["processed"] == 2
    assert second["created"] == 0
    assert second["matched"] == 2
    assert second["events_added"] == 0
    assert second["financials_added"] == 0
    assert second["attributions_added"] == 0

    parent = session.exec(
        select(GovernmentProject).where(
            GovernmentProject.title == "Lagos-Ibadan Expressway Reconstruction"
        )
    ).one()
    child = session.exec(
        select(GovernmentProject).where(
            GovernmentProject.title == "Lagos-Ibadan Expressway Reconstruction Section 1"
        )
    ).one()

    assert parent.administration_label == "Buhari Administration (2015-2023)"
    assert parent.announced_on == date(2018, 6, 15)
    assert parent.signed_on == date(2018, 7, 1)
    assert parent.counts_toward_totals is True

    assert child.parent_project_id == parent.id
    assert child.counts_toward_totals is False
    assert child.administration_label == "Buhari Administration (2015-2023)"

    rel = session.exec(
        select(ProjectRelation).where(
            ProjectRelation.source_project_id == parent.id,
            ProjectRelation.target_project_id == child.id,
            ProjectRelation.relation_kind == "parent_of",
        )
    ).first()
    assert rel is not None

    attr = session.exec(
        select(ProjectOfficialAttribution).where(
            ProjectOfficialAttribution.project_id == parent.id,
            ProjectOfficialAttribution.official_id == official.id,
        )
    ).one()
    assert attr.administration_label == "Buhari Administration (2015-2023)"
    assert attr.office_title_at_time == "Minister of Works and Housing"

    org_role = session.exec(
        select(ProjectOrganizationRole).where(
            ProjectOrganizationRole.project_id == parent.id,
            ProjectOrganizationRole.role == "contractor",
        )
    ).one()
    assert org_role.is_binding_contract is True

    stop_scheduler()
    try:
        scheduler = start_scheduler()
        job = scheduler.get_job("project_followup_monitor")
        assert job is not None
        assert job.max_instances == 1
        assert job.coalesce is True
    finally:
        stop_scheduler()


def test_projects_guardian_checks_and_reconciliation(session: Session) -> None:
    if session.get(Country, "NG") is None:
        session.add(Country(code="NG", name="Nigeria"))
        session.flush()

    today = utcnow().date()

    proj_missing_uid = GovernmentProject(
        canonical_uid=None,
        slug="kano-irrigation-dam",
        title="Kano Irrigation Dam",
        sector="water",
        status="announced",
        source_name="Public Record",
    )
    proj_expired_mou = GovernmentProject(
        canonical_uid="GI-MOU-2024-0001",
        slug="ajaokuta-steel-mou",
        title="Ajaokuta Steel Framework MOU",
        commitment_kind="mou",
        sector="industrial",
        status="mou_signed",
        mou_expires_on=today - timedelta(days=45),
        source_name="Public Record",
    )
    parent_proj = GovernmentProject(
        canonical_uid="GI-PRJ-2025-0001",
        slug="eastern-rail-corridor",
        title="Eastern Rail Corridor",
        sector="transport",
        status="under_implementation",
        counts_toward_totals=True,
        source_name="Public Record",
    )
    proj_conflicting = GovernmentProject(
        canonical_uid="GI-PRJ-2025-0002",
        slug="benue-river-bridge",
        title="Benue River Bridge",
        sector="transport",
        status="cancelled",
        source_name="Public Record",
    )
    proj_completed_no_event = GovernmentProject(
        canonical_uid="GI-PRJ-2025-0003",
        slug="enugu-solar-mini-grid",
        title="Enugu Solar Mini-Grid",
        sector="energy_power",
        status="completed",
        source_name="Public Record",
    )
    partner_org = Institution(
        slug="partner-energy-ltd",
        name="Partner Energy Ltd",
        normalized_name="partner energy ltd",
        kind="company",
        country_code="NG",
    )
    session.add_all(
        [
            proj_missing_uid,
            proj_expired_mou,
            parent_proj,
            proj_conflicting,
            proj_completed_no_event,
            partner_org,
        ]
    )
    session.flush()
    assert proj_expired_mou.id is not None
    assert parent_proj.id is not None
    assert proj_conflicting.id is not None
    assert partner_org.id is not None

    child_proj = GovernmentProject(
        canonical_uid="GI-PRJ-2025-0004",
        slug="eastern-rail-corridor-lot-1",
        title="Eastern Rail Corridor Lot 1",
        sector="transport",
        status="under_implementation",
        parent_project_id=parent_proj.id,
        counts_toward_totals=True,
        source_name="Public Record",
    )
    bad_mou_role = ProjectOrganizationRole(
        project_id=proj_expired_mou.id,
        institution_id=partner_org.id,
        role="mou_partner",
        is_binding_contract=True,
        source_name="Public Record",
    )
    conflict_ev = ProjectStatusEvent(
        project_id=proj_conflicting.id,
        event_kind="conflict_flag",
        from_status="cancelled",
        to_status="cancelled",
        title="Conflicting completion claim",
        source_name="Daily Trust",
        verification_status="conflicting",
    )
    session.add_all([child_proj, bad_mou_role, conflict_ev])
    session.commit()

    before = run_all_checks(session)
    by_id = {c["id"]: c for c in before["checks"]}
    for check_id in (
        "projects_duplicate_and_attribution_integrity",
        "projects_lifecycle_and_evidence_integrity",
        "projects_financial_double_count_guard",
        "projects_monitoring_and_mou_expiry",
    ):
        assert by_id[check_id]["status"] == "warn", f"Expected {check_id} to warn: {by_id[check_id]}"

    reconcile_summary = reconcile_project_guardian_issues(session)
    assert reconcile_summary["uids_backfilled"] >= 1
    assert reconcile_summary["mou_partner_fixed"] >= 1
    assert reconcile_summary["double_counts_fixed"] >= 1
    assert reconcile_summary["mous_expired"] >= 1
    assert reconcile_summary["escalated_conflicts"] >= 1

    session.refresh(proj_missing_uid)
    session.refresh(bad_mou_role)
    session.refresh(child_proj)
    session.refresh(proj_expired_mou)
    session.refresh(proj_conflicting)

    assert bool((proj_missing_uid.canonical_uid or "").strip())
    assert bad_mou_role.is_binding_contract is False
    assert child_proj.counts_toward_totals is False
    assert proj_expired_mou.status == "mou_expired"
    assert proj_conflicting.status == "cancelled"

    # Prolonged info gap (>180d) alone must keep projects_monitoring_and_mou_expiry at "pass" (silence != failure).
    parent_proj.last_verified_at = utcnow() - timedelta(days=200)
    session.add(parent_proj)
    session.commit()

    after = run_all_checks(session)
    after_by_id = {c["id"]: c for c in after["checks"]}
    mon_check = after_by_id["projects_monitoring_and_mou_expiry"]
    assert mon_check["status"] == "pass"
    assert "silence != failure" in mon_check["detail"]
    assert ">180d info gap" in mon_check["detail"]
