"""Phase 4 tests: 8 Pro PDF briefs, cadence entitlements, watchlists, security hardening, and scheduler."""
from __future__ import annotations

from datetime import date, datetime, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from app.alerts.service import dispatch_alerts_for_recent_items
from app.auth.entitlements import SUBSCRIBER_KEY_HEADER, create_subscriber_key
from app.auth.service import ADMIN_COOKIE_NAME
from app.config import get_settings
from app.guardian.checks import run_all_checks
from app.models import (
    ActivityEvent,
    AdminRegion,
    AlertEvent,
    AlertSubscription,
    CuratedItem,
    CuratedItemOfficial,
    EducationRecord,
    GeneratedReport,
    GkgArticle,
    GkgArticleOfficial,
    Institution,
    OfficeMove,
    OfficeSeat,
    Official,
    PartyMembership,
    Position,
    Source,
    utcnow,
)
from app.reports.generator import (
    REPORT_CATALOG,
    generate_report_pdf,
    generate_scheduled_reports,
)
from app.scheduler import get_scheduler, start_scheduler, stop_scheduler
from app.web.ratelimit import reset_rate_limits


def _make_official(
    session: Session,
    *,
    slug: str,
    name: str,
    state_region_id: int | None = None,
    lga_region_id: int | None = None,
    birth_year: int | None = None,
    bar_call_year: int | None = None,
    party_slug: str | None = None,
    summary: str | None = None,
) -> Official:
    off = Official(
        slug=slug,
        name=name,
        normalized_name=name.lower(),
        state_region_id=state_region_id,
        lga_region_id=lga_region_id,
        birth_year=birth_year,
        bar_call_year=bar_call_year,
        party_slug=party_slug,
        summary=summary,
        publication_status="verified",
        active=True,
    )
    session.add(off)
    session.flush()
    return off


def _seed_phase4_intelligence_data(session: Session) -> dict[str, object]:
    """Populate representative officials, seats, positions, moves, activities, and news/GDELT data."""
    lagos = session.exec(select(AdminRegion).where(AdminRegion.slug == "lagos")).one()
    lagos_lga = session.exec(
        select(AdminRegion).where(AdminRegion.kind == "lga", AdminRegion.parent_id == lagos.id)
    ).first()
    assert lagos_lga is not None

    presidency = session.exec(
        select(Institution).where(Institution.slug == "presidency-of-nigeria")
    ).one()
    min_finance = session.exec(
        select(Institution).where(Institution.slug == "federal-ministry-of-finance")
    ).one()
    supreme_court = session.exec(
        select(Institution).where(Institution.slug == "supreme-court-of-nigeria")
    ).one()
    senate = session.exec(
        select(Institution).where(Institution.slug == "senate-of-nigeria")
    ).one()
    cbn = session.exec(
        select(Institution).where(Institution.slug == "central-bank-of-nigeria")
    ).one()
    law_school = session.exec(
        select(Institution).where(Institution.slug == "nigerian-law-school")
    ).one()
    apc = session.exec(
        select(Institution).where(Institution.slug == "all-progressives-congress")
    ).one()
    pdp = session.exec(
        select(Institution).where(Institution.slug == "peoples-democratic-party")
    ).one()
    source = session.exec(select(Source).where(Source.active == True)).first()  # noqa: E712
    assert source is not None and source.id is not None

    lga_council = session.exec(
        select(Institution).where(Institution.slug == f"{lagos_lga.slug}-lga-council")
    ).one()
    lga_seat = session.exec(
        select(OfficeSeat).where(OfficeSeat.slug == f"chairman-{lagos_lga.slug}")
    ).one()
    lga_seat.occupancy_status = "occupied_verified"
    lga_seat.last_verified_at = utcnow()
    session.add(lga_seat)

    vacant_seat = OfficeSeat(
        slug="minister-of-test-affairs",
        title="Minister of Special Duties (Test Seat)",
        institution_id=presidency.id,
        branch="executive",
        mandate_kind="appointed",
        occupancy_status="confirmed_vacant",
        last_verified_at=utcnow(),
    )
    session.add(vacant_seat)
    session.flush()

    minister = _make_official(
        session,
        slug="phase4-minister-finance",
        name="Dr. Zainab Okonkwo",
        state_region_id=lagos.id,
        party_slug="apc",
        summary="Appointed to oversee federal revenue and CBN policy coordination.",
    )
    justice = _make_official(
        session,
        slug="phase4-supreme-justice",
        name="Hon. Justice Musa Abdullahi",
        birth_year=1953,
        bar_call_year=1979,
        summary="Senior Supreme Court justice handling constitutional appeals.",
    )
    senator = _make_official(
        session,
        slug="phase4-senator-lagos",
        name="Senator Babatunde Adewale",
        state_region_id=lagos.id,
        party_slug="apc",
        summary="Senate Finance Committee chair sponsoring fiscal accountability bills.",
    )
    lga_chair = _make_official(
        session,
        slug="phase4-lga-chairman",
        name="Hon. Rasheed Balogun",
        state_region_id=lagos.id,
        lga_region_id=lagos_lga.id,
        party_slug="apc",
        summary="Elected local government chairman driving market sanitation reforms.",
    )
    regulator = _make_official(
        session,
        slug="phase4-cbn-governor",
        name="Olayemi Cardoso Test",
        state_region_id=lagos.id,
        summary="Monetary policy and banking sector supervision lead.",
    )

    today = date.today()
    positions = [
        Position(
            official_id=minister.id,
            institution_id=min_finance.id,
            title="Minister of Finance",
            seat_slug="minister-of-finance",
            branch="executive",
            mandate_kind="appointed",
            started_on=date(2024, 1, 15),
            temporal_status="current",
            temporal_basis="corroborated",
            source_name="State House Gazette",
            last_confirmed_at=utcnow(),
        ),
        Position(
            official_id=justice.id,
            institution_id=supreme_court.id,
            title="Justice of the Supreme Court",
            seat_slug="justice-supreme-court-ng",
            branch="judicial",
            mandate_kind="appointed",
            started_on=date(2020, 11, 6),
            temporal_status="current",
            temporal_basis="corroborated",
            source_name="NJC Official Roster",
            last_confirmed_at=utcnow(),
        ),
        Position(
            official_id=senator.id,
            institution_id=senate.id,
            title="Senator, Lagos Central",
            seat_slug="senator-lagos-central",
            branch="legislative",
            mandate_kind="elected",
            started_on=date(2023, 6, 13),
            temporal_status="current",
            temporal_basis="corroborated",
            source_name="INEC Final List",
            last_confirmed_at=utcnow(),
        ),
        Position(
            official_id=lga_chair.id,
            institution_id=lga_council.id,
            seat_id=lga_seat.id,
            title=f"Chairman, {lagos_lga.name} LGA",
            seat_slug=lga_seat.slug,
            branch="local_government",
            mandate_kind="elected",
            started_on=date(2024, 7, 1),
            temporal_status="current",
            temporal_basis="corroborated",
            source_name="LASIEC Certified Return",
            last_confirmed_at=utcnow(),
        ),
        Position(
            official_id=regulator.id,
            institution_id=cbn.id,
            title="Governor, Central Bank of Nigeria",
            seat_slug="governor-central-bank-of-nigeria",
            branch="agency",
            mandate_kind="appointed",
            started_on=date(2023, 9, 22),
            temporal_status="current",
            temporal_basis="corroborated",
            source_name="Senate Confirmation Journal",
            last_confirmed_at=utcnow(),
        ),
    ]
    for pos in positions:
        session.add(pos)

    session.add(
        EducationRecord(
            official_id=justice.id,
            institution_id=law_school.id,
            degree="BL",
            start_year=1978,
            end_year=1979,
            source_name="Council of Legal Education",
        )
    )
    session.add(
        PartyMembership(
            official_id=senator.id,
            party_slug="pdp",
            party_institution_id=pdp.id,
            started_on=date(2015, 1, 1),
            ended_on=date(2022, 5, 1),
            source_name="Premium Times",
        )
    )
    session.add(
        PartyMembership(
            official_id=senator.id,
            party_slug="apc",
            party_institution_id=apc.id,
            started_on=date(2022, 5, 2),
            source_name="TheCable",
        )
    )

    activities = [
        ActivityEvent(
            official_id=justice.id,
            institution_id=supreme_court.id,
            kind="ruling",
            status="concluded",
            title="Supreme Court upholds fiscal autonomy for all 774 LGAs",
            summary="Landmark constitutional ruling enforcing direct statutory allocations.",
            event_date=today,
            source_name="Channels Television",
            source_url="https://channelstv.com/example-ruling",
        ),
        ActivityEvent(
            official_id=senator.id,
            institution_id=senate.id,
            kind="bill",
            status="passed",
            title="Public Procurement Amendment Bill 2026",
            summary="Strengthens beneficial ownership disclosure in federal tenders.",
            event_date=today,
            source_name="NASS Order Paper",
            source_url="https://nass.gov.ng/example-bill",
        ),
        ActivityEvent(
            official_id=regulator.id,
            institution_id=cbn.id,
            kind="probe",
            status="ongoing",
            title="CBN Foreign Exchange Liquidity Directive & Banking Recapitalisation",
            summary="Regulatory circular establishing new capital adequacy timelines.",
            event_date=today,
            source_name="CBN Circular",
            source_url="https://cbn.gov.ng/example-circular",
        ),
    ]
    for act in activities:
        session.add(act)

    moves = [
        OfficeMove(
            official_id=minister.id,
            to_institution_id=min_finance.id,
            to_title="Minister of Finance",
            to_branch="executive",
            move_kind="appointment",
            effective_on=today,
            source_name="State House Press Release",
            source_url="https://statehouse.gov.ng/example-appointment",
            source_excerpt="Confirmed by the Senate following screening.",
            origin="operator",
            status="approved",
        ),
        OfficeMove(
            official_id=lga_chair.id,
            to_institution_id=lga_council.id,
            to_title=f"Chairman, {lagos_lga.name} LGA",
            to_branch="local_government",
            move_kind="election",
            effective_on=today,
            source_name="State Electoral Commission",
            source_url="https://lasiec.gov.ng/example-return",
            origin="operator",
            status="approved",
        ),
    ]
    for mv in moves:
        session.add(mv)

    news = CuratedItem(
        source_id=source.id,
        title="Senate confirms CBN monetary directives and LGA autonomy implementation",
        url="https://example.ng/news/phase4-governance-update",
        publisher_domain="example.ng",
        summary="Executive, judicial, and regulatory officials align on fiscal reform.",
        published_at=utcnow(),
        sentiment_score=0.25,
        sentiment_label="positive",
        category="governance",
    )
    session.add(news)
    session.flush()
    assert news.id is not None and minister.id is not None and regulator.id is not None
    session.add(CuratedItemOfficial(item_id=news.id, official_id=minister.id))
    session.add(CuratedItemOfficial(item_id=news.id, official_id=regulator.id))

    gkg = GkgArticle(
        gkg_record_id="20261218000000-phase4-test",
        published_at=utcnow(),
        domain="premiumtimesng.com",
        url="https://premiumtimesng.com/example-gkg",
        title="Nigerian governance reform update across ministries and states",
        tone=1.2,
        nigeria_mentions=4,
    )
    session.add(gkg)
    session.flush()
    assert gkg.id is not None
    session.add(GkgArticleOfficial(article_id=gkg.id, official_id=minister.id))

    session.commit()
    return {
        "lagos": lagos,
        "lagos_lga": lagos_lga,
        "min_finance": min_finance,
        "lga_council": lga_council,
        "minister": minister,
        "lga_chair": lga_chair,
        "news": news,
    }


def test_all_eight_pro_reports_generate_valid_pdfs(
    seeded_session: Session,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("EVIDENCE_VAULT_ROOT", str(tmp_path / "vault"))
    get_settings.cache_clear()

    _seed_phase4_intelligence_data(seeded_session)

    expected_keys = {
        "nigeria-government-brief",
        "appointments-tracker",
        "judiciary-report",
        "nass-party-monitor",
        "daily-governance-brief",
        "state-lga-monitor",
        "regulatory-policy-monitor",
        "government-leadership-directory",
    }
    assert expected_keys.issubset(set(REPORT_CATALOG.keys()))

    for report_type in expected_keys:
        pdf_bytes, record = generate_report_pdf(seeded_session, report_type, persist=True)
        assert pdf_bytes.startswith(b"%PDF-"), f"{report_type} did not produce PDF header"
        assert len(pdf_bytes) > 500, f"{report_type} PDF too small: {len(pdf_bytes)} bytes"
        assert record is not None
        assert record.id is not None
        assert record.report_type == report_type
        assert record.bytes_size == len(pdf_bytes)
        assert Path(record.file_path).is_file()

    persisted = list(seeded_session.exec(select(GeneratedReport)))
    assert len(persisted) == 8
    assert {r.report_type for r in persisted} == expected_keys


def test_cadence_entitlements_and_immutable_edition_reuse(
    seeded_session: Session,
    client: TestClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("EVIDENCE_VAULT_ROOT", str(tmp_path / "vault"))
    get_settings.cache_clear()

    _, free_raw = create_subscriber_key(
        seeded_session,
        org_name="Free Reader Org",
        org_type="other",
        email="free@example.ng",
        plan_tier="free",
    )
    _, pro_raw = create_subscriber_key(
        seeded_session,
        org_name="Channels Media Pro",
        org_type="media",
        email="pro@example.ng",
        plan_tier="pro",
    )
    _, ent_raw = create_subscriber_key(
        seeded_session,
        org_name="Zenith Bank Enterprise",
        org_type="bank_investor",
        email="enterprise@example.ng",
        plan_tier="enterprise",
    )

    # Unauthenticated & Free tier -> 402 on API and Web gated reports
    assert client.get("/api/v1/pro/reports/daily-governance-brief.pdf").status_code == 402
    assert client.get("/pro/reports/nigeria-government-brief.pdf").status_code == 402
    assert (
        client.get(
            "/api/v1/pro/reports/daily-governance-brief.pdf",
            headers={SUBSCRIBER_KEY_HEADER: free_raw},
        ).status_code
        == 402
    )
    assert (
        client.get(
            "/pro/reports/nigeria-government-brief.pdf",
            headers={SUBSCRIBER_KEY_HEADER: free_raw},
        ).status_code
        == 402
    )
    assert client.get("/api/v1/pro/reports/archive").status_code == 402
    assert (
        client.get(
            "/api/v1/pro/reports/archive",
            headers={SUBSCRIBER_KEY_HEADER: free_raw},
        ).status_code
        == 402
    )

    # Pro tier -> 200 on weekly & monthly, 402 on daily (both API and Web)
    pro_weekly_api = client.get(
        "/api/v1/pro/reports/state-lga-monitor.pdf",
        headers={SUBSCRIBER_KEY_HEADER: pro_raw},
    )
    assert pro_weekly_api.status_code == 200
    assert pro_weekly_api.content.startswith(b"%PDF-")

    pro_weekly_web = client.get(
        "/pro/reports/state-lga-monitor.pdf",
        headers={SUBSCRIBER_KEY_HEADER: pro_raw},
    )
    assert pro_weekly_web.status_code == 200
    assert pro_weekly_web.content == pro_weekly_api.content

    pro_monthly_api = client.get(
        "/api/v1/pro/reports/government-leadership-directory.pdf",
        headers={SUBSCRIBER_KEY_HEADER: pro_raw},
    )
    assert pro_monthly_api.status_code == 200
    assert pro_monthly_api.content.startswith(b"%PDF-")

    pro_monthly_web = client.get(
        "/pro/reports/government-leadership-directory.pdf",
        headers={SUBSCRIBER_KEY_HEADER: pro_raw},
    )
    assert pro_monthly_web.status_code == 200
    assert pro_monthly_web.content == pro_monthly_api.content

    assert (
        client.get(
            "/api/v1/pro/reports/daily-governance-brief.pdf",
            headers={SUBSCRIBER_KEY_HEADER: pro_raw},
        ).status_code
        == 402
    )
    assert (
        client.get(
            "/pro/reports/daily-governance-brief.pdf",
            headers={SUBSCRIBER_KEY_HEADER: pro_raw},
        ).status_code
        == 402
    )

    # Enterprise tier -> 200 on daily (both API and Web)
    ent_daily_api = client.get(
        "/api/v1/pro/reports/daily-governance-brief.pdf",
        headers={SUBSCRIBER_KEY_HEADER: ent_raw},
    )
    assert ent_daily_api.status_code == 200
    assert ent_daily_api.content.startswith(b"%PDF-")

    ent_daily_web = client.get(
        "/pro/reports/daily-governance-brief.pdf",
        headers={SUBSCRIBER_KEY_HEADER: ent_raw},
    )
    assert ent_daily_web.status_code == 200
    assert ent_daily_web.content == ent_daily_api.content

    # Immutable edition reuse within the same canonical period
    state_rows = list(
        seeded_session.exec(
            select(GeneratedReport).where(GeneratedReport.report_type == "state-lga-monitor")
        )
    )
    assert len(state_rows) == 1
    daily_rows = list(
        seeded_session.exec(
            select(GeneratedReport).where(GeneratedReport.report_type == "daily-governance-brief")
        )
    )
    assert len(daily_rows) == 1

    # Archive endpoint returns 200 with persisted editions when authenticated with Pro/Enterprise
    pro_archive = client.get(
        "/api/v1/pro/reports/archive",
        headers={SUBSCRIBER_KEY_HEADER: pro_raw},
    )
    assert pro_archive.status_code == 200
    archive_data = pro_archive.json()
    assert archive_data["count"] == 3
    returned_types = {e["report_type"] for e in archive_data["editions"]}
    assert returned_types == {
        "state-lga-monitor",
        "government-leadership-directory",
        "daily-governance-brief",
    }

    ent_archive = client.get(
        "/api/v1/pro/reports/archive",
        params={"report_type": "daily-governance-brief"},
        headers={SUBSCRIBER_KEY_HEADER: ent_raw},
    )
    assert ent_archive.status_code == 200
    assert ent_archive.json()["count"] == 1


def test_generate_scheduled_reports_idempotent_and_admin_job(
    seeded_session: Session,
    client: TestClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("EVIDENCE_VAULT_ROOT", str(tmp_path / "vault"))
    monkeypatch.setenv("DEBUG", "false")
    monkeypatch.setenv("ADMIN_API_KEY", "phase4-admin-secret")
    get_settings.cache_clear()

    fixed_now = datetime(2026, 12, 14, 6, 30, tzinfo=timezone.utc)
    first = generate_scheduled_reports(seeded_session, cadence="weekly", now=fixed_now)
    assert first["cadence"] == "weekly"
    assert first["generated"] >= 4
    assert first["reused"] == 0

    second = generate_scheduled_reports(seeded_session, cadence="weekly", now=fixed_now)
    assert second["generated"] == 0
    assert second["reused"] == first["generated"]
    assert second["reused"] >= 4

    resp = client.post(
        "/admin/jobs/generate-reports",
        data={"cadence": "daily"},
        headers={"X-API-Key": "phase4-admin-secret", "Origin": "http://testserver"},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert resp.headers["location"].startswith("/admin?msg=")
    daily_rows = list(
        seeded_session.exec(
            select(GeneratedReport).where(GeneratedReport.report_type == "daily-governance-brief")
        )
    )
    assert len(daily_rows) == 1


def test_institutional_watchlists_unsubscribe_and_retry_tracking(
    seeded_session: Session,
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
):
    reset_rate_limits()
    lagos = seeded_session.exec(select(AdminRegion).where(AdminRegion.slug == "lagos")).one()
    lagos_lga = seeded_session.exec(
        select(AdminRegion).where(AdminRegion.kind == "lga", AdminRegion.parent_id == lagos.id)
    ).first()
    min_finance = seeded_session.exec(
        select(Institution).where(Institution.slug == "federal-ministry-of-finance")
    ).one()
    source = seeded_session.exec(select(Source).where(Source.active == True)).first()  # noqa: E712
    assert lagos_lga is not None and source is not None and source.id is not None

    # Create an official whose region is at LGA level (child of Lagos state) and has a current position at min_finance
    lga_off = _make_official(
        seeded_session,
        slug="phase4-watchlist-lga-official",
        name="Chief Folake Ogunleye",
        state_region_id=None,
        lga_region_id=lagos_lga.id,
        summary="LGA coordinator working with federal finance teams.",
    )
    assert lga_off.id is not None and min_finance.id is not None
    seeded_session.add(
        Position(
            official_id=lga_off.id,
            institution_id=min_finance.id,
            title="Special Adviser on Subnational Finance",
            branch="executive",
            mandate_kind="appointed",
            temporal_status="current",
            temporal_basis="corroborated",
            source_name="Official Gazette",
            last_confirmed_at=utcnow(),
        )
    )
    alert_item = CuratedItem(
        source_id=source.id,
        title="Subnational Fiscal Compact signed with Lagos LGA delegates",
        url="https://example.ng/news/phase4-watchlist-dispatch",
        publisher_domain="example.ng",
        summary="Keyword fiscal-compact rollout across local government councils.",
        published_at=utcnow(),
        category="governance",
    )
    seeded_session.add(alert_item)
    seeded_session.flush()
    assert alert_item.id is not None
    seeded_session.add(CuratedItemOfficial(item_id=alert_item.id, official_id=lga_off.id))
    seeded_session.commit()

    try:
        # 1. Institution watchlist via webhook (public IP literal passes SSRF check without DNS)
        r_inst = client.post(
            "/api/v1/watchlists",
            json={
                "institution_id": min_finance.id,
                "webhook_url": "https://93.184.216.34/webhook",
                "digest_mode": "instant",
            },
        )
        assert r_inst.status_code == 201
        inst_body = r_inst.json()
        assert inst_body["institution_id"] == min_finance.id
        assert inst_body["unsubscribe_token"]

        # 2. State-level region watchlist matching child LGA official
        r_reg = client.post(
            "/api/v1/watchlists",
            json={
                "region_id": lagos.id,
                "email": "state-desk@example.ng",
                "digest_mode": "daily",
            },
        )
        assert r_reg.status_code == 201
        reg_body = r_reg.json()
        assert reg_body["region_id"] == lagos.id
        assert reg_body["unsubscribe_token"]

        # 3. Keyword watchlist
        r_kw = client.post(
            "/api/v1/watchlists",
            json={
                "keyword": "fiscal-compact",
                "email": "kw-desk@example.ng",
                "digest_mode": "instant",
            },
        )
        assert r_kw.status_code == 201
        kw_body = r_kw.json()
        assert kw_body["keyword"] == "fiscal-compact"
        assert kw_body["unsubscribe_token"]

        # Simulate webhook failure during dispatch
        def _boom(_url: str, _payload: dict):
            raise RuntimeError("Simulated webhook timeout")

        monkeypatch.setattr("app.alerts.service.post_json_public", _boom)

        ref_now = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)
        summary = dispatch_alerts_for_recent_items(seeded_session, now=ref_now)
        assert summary["queued"] == 3
        assert summary["failed"] == 1

        # Re-running dispatch must not create duplicate AlertEvents
        dup_summary = dispatch_alerts_for_recent_items(seeded_session, now=ref_now)
        assert dup_summary == {"queued": 0, "sent": 0, "failed": 0}

        events = list(seeded_session.exec(select(AlertEvent)))
        assert len(events) == 3

        webhook_ev = seeded_session.exec(
            select(AlertEvent).where(AlertEvent.subscription_id == inst_body["id"])
        ).one()
        assert webhook_ev.status == "failed"
        assert webhook_ev.retry_count == 1
        assert webhook_ev.next_retry_at is not None

        # HTML unsubscribe endpoint renders light theme (no dark classes) and deactivates subscription
        unsub_token = reg_body["unsubscribe_token"]
        web_unsub = client.get(f"/alerts/unsubscribe/{unsub_token}")
        assert web_unsub.status_code == 200
        assert "bg-slate-50" in web_unsub.text
        assert "dark:" not in web_unsub.text
        assert "bg-slate-900" not in web_unsub.text
        assert "deactivated" in web_unsub.text.lower()

        seeded_session.expire_all()
        sub_after = seeded_session.get(AlertSubscription, reg_body["id"])
        assert sub_after is not None
        assert sub_after.active is False

        # Unknown token -> 404 on API route
        api_missing = client.get("/api/v1/alerts/unsubscribe/nonexistent-token-xyz")
        assert api_missing.status_code == 404

        # Valid token -> 200 JSON on API route
        api_unsub = client.get(f"/api/v1/alerts/unsubscribe/{kw_body['unsubscribe_token']}")
        assert api_unsub.status_code == 200
        assert api_unsub.json() == {"ok": True, "unsubscribed": True}
    finally:
        reset_rate_limits()


def test_admin_login_rate_limiting_and_secure_cookie_hardening(
    client: TestClient,
    session: Session,
    monkeypatch: pytest.MonkeyPatch,
):
    _ = session
    reset_rate_limits()
    monkeypatch.setenv("DEBUG", "false")
    monkeypatch.setenv("ADMIN_API_KEY", "hardened-admin-secret-value")
    get_settings.cache_clear()

    try:
        # Valid login sets HttpOnly, SameSite=lax, Secure cookie and never leaks key in Location
        valid = client.post(
            "/admin/login",
            data={"api_key": "hardened-admin-secret-value"},
            headers={"Origin": "http://testserver"},
            follow_redirects=False,
        )
        assert valid.status_code == 303
        assert valid.headers["location"] == "/admin"
        assert "hardened-admin-secret-value" not in valid.headers["location"]

        set_cookie_hdrs = valid.headers.get_list("set-cookie")
        admin_cookies = [h for h in set_cookie_hdrs if h.startswith(f"{ADMIN_COOKIE_NAME}=")]
        assert len(admin_cookies) == 1
        cookie_lower = admin_cookies[0].lower()
        assert "httponly" in cookie_lower
        assert "samesite=lax" in cookie_lower
        assert "secure" in cookie_lower

        # Remaining 9 attempts within window return 401; 11th triggers 429 Rate limit exceeded
        for _ in range(9):
            attempt = client.post(
                "/admin/login",
                data={"api_key": "wrong-key"},
                headers={"Origin": "http://testserver"},
                follow_redirects=False,
            )
            assert attempt.status_code == 401

        throttled = client.post(
            "/admin/login",
            data={"api_key": "wrong-key"},
            headers={"Origin": "http://testserver"},
            follow_redirects=False,
        )
        assert throttled.status_code == 429
        assert "Rate limit exceeded" in throttled.text
    finally:
        reset_rate_limits()


def test_scheduler_job_registration_and_guardian_report_freshness(
    seeded_session: Session,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("EVIDENCE_VAULT_ROOT", str(tmp_path / "vault"))
    get_settings.cache_clear()

    stop_scheduler()
    try:
        scheduler = start_scheduler()
        assert get_scheduler() is scheduler
        expected_ids = {
            "curation_cycle",
            "pro_daily_reports",
            "pro_weekly_reports",
            "pro_monthly_reports",
        }
        jobs = {job.id: job for job in scheduler.get_jobs()}
        assert expected_ids.issubset(jobs.keys())
        for job_id in expected_ids:
            job = jobs[job_id]
            assert job.max_instances == 1
            assert job.coalesce is True
    finally:
        stop_scheduler()
        assert get_scheduler() is None

    before = run_all_checks(seeded_session)
    checks_before = {c["id"]: c for c in before["checks"]}
    assert "scheduled_reports_freshness" in checks_before
    assert checks_before["scheduled_reports_freshness"]["status"] == "warn"

    generate_report_pdf(seeded_session, "nigeria-government-brief", persist=True)

    after = run_all_checks(seeded_session)
    checks_after = {c["id"]: c for c in after["checks"]}
    assert checks_after["scheduled_reports_freshness"]["status"] == "pass"
