"""Step 3 tests: Pro entitlements, 4 automated PDF briefs, /seats, /pro, cache generation, and Alembic head."""
from __future__ import annotations

import html
import os
import subprocess
import sys
from datetime import date
from pathlib import Path
from urllib.parse import unquote_plus

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import inspect
from sqlmodel import Session, create_engine, select
from starlette.requests import Request

from app.auth.entitlements import (
    PRO_COOKIE_NAME,
    SUBSCRIBER_KEY_HEADER,
    PlanTier,
    create_subscriber_key,
    hash_subscriber_key,
    resolve_plan_tier,
)
from app.config import get_settings
from app.models import (
    ActivityEvent,
    EducationRecord,
    GeneratedReport,
    Institution,
    OfficeMove,
    Official,
    PartyMembership,
    Position,
    ProInquiry,
    SubscriberKey,
)
from app.reports.generator import REPORT_CATALOG, generate_report_pdf
from app.web.ratelimit import reset_rate_limits
from app.web.sharedcache import (
    bump_generation,
    cached_json_or_compute,
    current_generation,
    reset_shared_cache,
)

ROOT_DIR = Path(__file__).resolve().parent.parent


def _make_request(headers: list[tuple[bytes, bytes]]) -> Request:
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/",
            "query_string": b"",
            "headers": headers,
        }
    )


def _make_official(
    session: Session,
    *,
    slug: str,
    name: str,
    birth_year: int | None = None,
    bar_call_year: int | None = None,
    party_slug: str | None = None,
    summary: str | None = None,
) -> Official:
    off = Official(
        slug=slug,
        name=name,
        normalized_name=name.lower(),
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


def test_entitlements_and_subscriber_keys(
    session: Session,
    client: TestClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("EVIDENCE_VAULT_ROOT", str(tmp_path / "vault"))
    get_settings.cache_clear()

    pro_row, pro_raw = create_subscriber_key(
        session,
        org_name="Channels Media Group",
        org_type="media",
        email="desk@channels.example.ng",
        plan_tier="pro",
    )
    ent_row, ent_raw = create_subscriber_key(
        session,
        org_name="Zenith Research",
        org_type="bank_investor",
        email="intel@zenith.example.ng",
        plan_tier="enterprise",
    )

    assert pro_row.key_hash != pro_raw
    assert pro_row.key_hash == hash_subscriber_key(pro_raw)
    assert pro_row.key_prefix == pro_raw[:14]
    assert pro_row.plan_tier == PlanTier.PRO.value
    assert ent_row.key_hash != ent_raw
    assert ent_row.plan_tier == PlanTier.ENTERPRISE.value

    # Missing / invalid key resolves to FREE
    tier_missing, sub_missing = resolve_plan_tier(_make_request([]), session)
    assert tier_missing == PlanTier.FREE
    assert sub_missing is None

    tier_invalid, sub_invalid = resolve_plan_tier(
        _make_request([(b"x-subscriber-key", b"gi_pro_invalid_key")]),
        session,
    )
    assert tier_invalid == PlanTier.FREE
    assert sub_invalid is None

    # Valid header resolves to PRO
    tier_hdr, sub_hdr = resolve_plan_tier(
        _make_request([(b"x-subscriber-key", pro_raw.encode("utf-8"))]),
        session,
    )
    assert tier_hdr == PlanTier.PRO
    assert sub_hdr is not None
    assert sub_hdr.id == pro_row.id

    # Valid gov_pro_key cookie resolves to ENTERPRISE
    tier_cookie, sub_cookie = resolve_plan_tier(
        _make_request([(b"cookie", f"{PRO_COOKIE_NAME}={ent_raw}".encode("utf-8"))]),
        session,
    )
    assert tier_cookie == PlanTier.ENTERPRISE
    assert sub_cookie is not None
    assert sub_cookie.id == ent_row.id

    # Unauthenticated PDF downloads return 402
    unauth_web = client.get("/pro/reports/nigeria-government-brief.pdf")
    assert unauth_web.status_code == 402
    unauth_api = client.get("/api/v1/pro/reports/nigeria-government-brief.pdf")
    assert unauth_api.status_code == 402

    # Valid X-Subscriber-Key header succeeds on both web and API routes
    hdr_web = client.get(
        "/pro/reports/nigeria-government-brief.pdf",
        headers={SUBSCRIBER_KEY_HEADER: pro_raw},
    )
    assert hdr_web.status_code == 200
    assert hdr_web.headers["content-type"].startswith("application/pdf")
    assert hdr_web.content.startswith(b"%PDF-")

    hdr_api = client.get(
        "/api/v1/pro/reports/nigeria-government-brief.pdf",
        headers={SUBSCRIBER_KEY_HEADER: pro_raw},
    )
    assert hdr_api.status_code == 200
    assert hdr_api.headers["content-type"].startswith("application/pdf")
    assert hdr_api.content.startswith(b"%PDF-")

    # Invalid signin redirects with error; valid signin sets gov_pro_key cookie
    bad_signin = client.post(
        "/pro/signin",
        data={"subscriber_key": "gi_pro_wrong"},
        follow_redirects=False,
    )
    assert bad_signin.status_code == 303
    assert "/pro?signin_error=" in bad_signin.headers["location"]

    good_signin = client.post(
        "/pro/signin",
        data={"subscriber_key": ent_raw},
        follow_redirects=False,
    )
    assert good_signin.status_code == 303
    assert good_signin.headers["location"] == "/pro"
    assert PRO_COOKIE_NAME in good_signin.cookies

    cookie_web = client.get("/pro/reports/nigeria-government-brief.pdf")
    assert cookie_web.status_code == 200
    assert cookie_web.headers["content-type"].startswith("application/pdf")
    assert cookie_web.content.startswith(b"%PDF-")

    persisted = list(session.exec(select(GeneratedReport)))
    assert len(persisted) == 3
    assert all(r.report_type == "nigeria-government-brief" for r in persisted)


def test_generate_all_four_pdf_intelligence_briefs(
    seeded_session: Session,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("EVIDENCE_VAULT_ROOT", str(tmp_path / "vault"))
    get_settings.cache_clear()

    min_finance = seeded_session.exec(
        select(Institution).where(Institution.slug == "federal-ministry-of-finance")
    ).one()
    min_justice = seeded_session.exec(
        select(Institution).where(Institution.slug == "federal-ministry-of-justice")
    ).one()
    supreme_court = seeded_session.exec(
        select(Institution).where(Institution.slug == "supreme-court-of-nigeria")
    ).one()
    senate = seeded_session.exec(
        select(Institution).where(Institution.slug == "senate-of-nigeria")
    ).one()
    law_school = seeded_session.exec(
        select(Institution).where(Institution.slug == "nigerian-law-school")
    ).one()
    apc = seeded_session.exec(
        select(Institution).where(Institution.slug == "all-progressives-congress")
    ).one()
    pdp = seeded_session.exec(
        select(Institution).where(Institution.slug == "peoples-democratic-party")
    ).one()

    former_fin = _make_official(
        seeded_session,
        slug="step3-former-finance",
        name="Amina Danjuma",
        party_slug="apc",
        summary="Oversaw “Fiscal Consolidation — ₦28.7 Trillion” budget reform.",
    )
    acting_agf = _make_official(
        seeded_session,
        slug="step3-acting-agf",
        name="Chukwuma Okafor",
        party_slug="apc",
        summary="Designated acting Attorney-General — ‘Interim Mandate’.",
    )
    senior_judge = _make_official(
        seeded_session,
        slug="step3-senior-justice",
        name="Justice Ibrahim Bello",
        birth_year=1950,
        bar_call_year=1976,
        summary="Presided over constitutional appeal — ₦4.5 billion award review.",
    )
    senator = _make_official(
        seeded_session,
        slug="step3-senator-cross",
        name="Tunde Adeyemi",
        party_slug="apc",
        summary="Sponsored “Electoral Reform Bill — 2026” in Senate.",
    )

    seeded_session.add_all(
        [
            Position(
                official_id=former_fin.id,
                institution_id=min_finance.id,
                title="Minister of Finance",
                seat_slug="minister-of-finance",
                is_acting=False,
                branch="executive",
                mandate_kind="appointed",
                started_on=date(2023, 8, 21),
                ended_on=date(2025, 2, 10),
                temporal_status="former",
                temporal_basis="source",
                source_name="State House Gazette",
            ),
            Position(
                official_id=acting_agf.id,
                institution_id=min_justice.id,
                title="Attorney-General of the Federation",
                seat_slug="attorney-general-of-the-federation",
                is_acting=True,
                branch="executive",
                mandate_kind="appointed",
                started_on=date(2025, 3, 1),
                temporal_status="current",
                temporal_basis="source",
                source_name="Federal Ministry of Justice",
            ),
            Position(
                official_id=senior_judge.id,
                institution_id=supreme_court.id,
                title="Justice of the Supreme Court",
                seat_slug="jsc-seat-1",
                is_acting=False,
                branch="judicial",
                mandate_kind="career",
                started_on=date(2016, 11, 7),
                temporal_status="current",
                temporal_basis="source",
                source_name="Supreme Court of Nigeria",
            ),
            Position(
                official_id=senator.id,
                institution_id=senate.id,
                title="Senator (Lagos Central)",
                branch="legislative",
                mandate_kind="elected",
                started_on=date(2023, 6, 13),
                temporal_status="current",
                temporal_basis="source",
                source_name="National Assembly",
            ),
            EducationRecord(
                official_id=senior_judge.id,
                institution_id=law_school.id,
                degree="BL",
                start_year=1975,
                end_year=1976,
                source_name="Nigerian Law School",
            ),
            OfficeMove(
                official_id=acting_agf.id,
                to_institution_id=min_justice.id,
                to_title="Attorney-General of the Federation",
                to_seat_slug="attorney-general-of-the-federation",
                to_is_acting=True,
                to_branch="executive",
                move_kind="appointment",
                effective_on=date(2025, 3, 1),
                source_name="State House",
                source_excerpt="Acting mandate — ‘₦12.4B justice modernization’ oversight.",
                status="approved",
            ),
            OfficeMove(
                official_id=senator.id,
                to_institution_id=senate.id,
                to_title="Chairman, Senate Committee on Judiciary",
                to_branch="legislative",
                move_kind="transfer",
                effective_on=date(2025, 3, 15),
                source_name="Senate Votes & Proceedings",
                source_excerpt="Pending committee reassignment — “Upper Chamber”.",
                status="pending",
            ),
            ActivityEvent(
                official_id=senior_judge.id,
                institution_id=supreme_court.id,
                kind="ruling",
                status="concluded",
                title="Constitutional Allocation Ruling — ₦50B Federation Account",
                summary="Delivered lead judgment on ‘LGA Direct Disbursement’ compliance.",
                event_date=date(2025, 2, 20),
                source_name="Supreme Court Law Reports",
            ),
            ActivityEvent(
                official_id=senator.id,
                institution_id=senate.id,
                kind="bill",
                status="introduced",
                title="“Digital Governance & ₦10B Civic Transparency” Bill",
                summary="First reading — mandates open gazette feeds across 774 LGAs.",
                event_date=date(2025, 3, 5),
                source_name="NASS Order Paper",
            ),
            PartyMembership(
                official_id=senator.id,
                party_slug="pdp",
                party_institution_id=pdp.id,
                started_on=date(2018, 5, 1),
                ended_on=date(2022, 10, 15),
                source_name="INEC Registry",
                note="Earlier affiliation — ‘2019–2022’ cycle.",
            ),
            PartyMembership(
                official_id=senator.id,
                party_slug="apc",
                party_institution_id=apc.id,
                started_on=date(2022, 10, 20),
                source_name="APC Secretariat",
                note="Cross-carpeted ahead of “2023 General Election — ₦100M” campaign.",
            ),
        ]
    )
    seeded_session.commit()

    expected_keys = {
        "nigeria-government-brief",
        "appointments-tracker",
        "judiciary-report",
        "nass-party-monitor",
    }
    assert set(REPORT_CATALOG.keys()) == expected_keys

    for report_type in expected_keys:
        pdf_bytes, record = generate_report_pdf(seeded_session, report_type, persist=True)
        assert pdf_bytes.startswith(b"%PDF-"), f"{report_type} did not produce PDF header"
        assert len(pdf_bytes) > 500, f"{report_type} PDF too small: {len(pdf_bytes)}"
        assert record is not None
        assert record.id is not None
        assert record.report_type == report_type
        assert record.bytes_size == len(pdf_bytes)
        assert Path(record.file_path).is_file()

    rows = list(seeded_session.exec(select(GeneratedReport)))
    assert {r.report_type for r in rows} == expected_keys


def test_seats_explorer_pro_hub_inquiry_and_admin_key_creation(
    seeded_session: Session,
    client: TestClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    reset_rate_limits()
    monkeypatch.setenv("EVIDENCE_VAULT_ROOT", str(tmp_path / "vault"))
    get_settings.cache_clear()

    try:
        min_power = seeded_session.exec(
            select(Institution).where(Institution.slug == "federal-ministry-of-power")
        ).one()
        min_justice = seeded_session.exec(
            select(Institution).where(Institution.slug == "federal-ministry-of-justice")
        ).one()

        ex_power = _make_official(seeded_session, slug="ex-power-min", name="Babatunde Power")
        acting_agf = _make_official(seeded_session, slug="acting-agf-web", name="Ngozi Justice")

        seeded_session.add_all(
            [
                Position(
                    official_id=ex_power.id,
                    institution_id=min_power.id,
                    title="Minister of Power",
                    seat_slug="minister-of-power",
                    is_acting=False,
                    branch="executive",
                    mandate_kind="appointed",
                    started_on=date(2023, 8, 21),
                    ended_on=date(2025, 1, 15),
                    temporal_status="former",
                    temporal_basis="source",
                    source_name="State House",
                ),
                Position(
                    official_id=acting_agf.id,
                    institution_id=min_justice.id,
                    title="Attorney-General of the Federation",
                    seat_slug="attorney-general-of-the-federation",
                    is_acting=True,
                    branch="executive",
                    mandate_kind="appointed",
                    started_on=date(2025, 2, 1),
                    temporal_status="current",
                    temporal_basis="source",
                    source_name="State House",
                ),
            ]
        )
        seeded_session.commit()

        # /seats list view
        seats_resp = client.get("/seats")
        assert seats_resp.status_code == 200
        assert "bg-slate-50" in seats_resp.text
        assert "dark:" not in seats_resp.text
        assert "minister-of-power" in seats_resp.text
        assert "Vacant Seat" in seats_resp.text
        assert "Ngozi Justice" in seats_resp.text
        assert "Acting" in seats_resp.text

        # /seats?seat=<slug> timeline view
        seat_detail = client.get("/seats?seat=attorney-general-of-the-federation")
        assert seat_detail.status_code == 200
        assert "bg-slate-50" in seat_detail.text
        assert "dark:" not in seat_detail.text
        assert "Succession Timeline:" in seat_detail.text
        assert "Ngozi Justice" in seat_detail.text
        assert "Acting" in seat_detail.text

        # /pro hub lists all 4 report titles
        pro_resp = client.get("/pro")
        assert pro_resp.status_code == 200
        assert "bg-slate-50" in pro_resp.text
        assert "dark:" not in pro_resp.text
        pro_unescaped = html.unescape(pro_resp.text)
        for meta in REPORT_CATALOG.values():
            assert meta["title"] in pro_unescaped

        # /pro/inquiry persists ProInquiry row and redirects 303
        inq_resp = client.post(
            "/pro/inquiry",
            data={
                "org_name": "Abuja Policy Forum",
                "org_type": "ngo",
                "contact_name": "Kemi Adeola",
                "email": "kemi@abujapolicy.example.ng",
                "needs": "Weekly briefs and judiciary retirement alerts.",
            },
            follow_redirects=False,
        )
        assert inq_resp.status_code == 303
        assert inq_resp.headers["location"] == "/pro?inquiry_saved=1"

        inquiries = list(seeded_session.exec(select(ProInquiry)))
        assert len(inquiries) == 1
        assert inquiries[0].org_name == "Abuja Policy Forum"
        assert inquiries[0].email == "kemi@abujapolicy.example.ng"

        # /admin/pro/keys/create with same-origin creates SubscriberKey and flashes raw key
        create_resp = client.post(
            "/admin/pro/keys/create",
            headers={"Origin": "http://testserver"},
            data={
                "org_name": "Lagos Law Partners",
                "org_type": "law_firm",
                "email": "research@lagoslaw.example.ng",
                "plan_tier": "pro",
            },
            follow_redirects=False,
        )
        assert create_resp.status_code == 303
        location = create_resp.headers["location"]
        assert location.startswith("/admin?msg=")
        flashed_msg = unquote_plus(location.split("msg=", 1)[1])
        assert "Created PRO key for Lagos Law Partners: gi_pro_" in flashed_msg
        flashed_raw_key = flashed_msg.split(": ", 1)[1].strip()

        sub_row = seeded_session.exec(
            select(SubscriberKey).where(SubscriberKey.email == "research@lagoslaw.example.ng")
        ).first()
        assert sub_row is not None
        assert sub_row.key_hash == hash_subscriber_key(flashed_raw_key)
        assert sub_row.key_hash != flashed_raw_key

        # Generate a report so `recent` is populated, then inspect /api/v1/pro/reports
        dl_resp = client.get(
            "/api/v1/pro/reports/appointments-tracker.pdf",
            headers={SUBSCRIBER_KEY_HEADER: flashed_raw_key},
        )
        assert dl_resp.status_code == 200

        api_reports = client.get("/api/v1/pro/reports")
        assert api_reports.status_code == 200
        payload = api_reports.json()
        assert set(payload["catalog"].keys()) == set(REPORT_CATALOG.keys())
        assert len(payload["recent"]) >= 1
        assert payload["recent"][0]["report_type"] == "appointments-tracker"
    finally:
        reset_rate_limits()


def test_shared_cache_generation_invalidation():
    reset_shared_cache()
    try:
        calls = 0

        def _compute():
            nonlocal calls
            calls += 1
            return {"count": calls, "status": "ok"}

        first = cached_json_or_compute("step3", "brief-meta", _compute, ttl_seconds=60)
        second = cached_json_or_compute("step3", "brief-meta", _compute, ttl_seconds=60)
        assert first == {"count": 1, "status": "ok"}
        assert second == {"count": 1, "status": "ok"}
        assert calls == 1

        gen_before = current_generation()
        gen_after = bump_generation()
        assert gen_after == gen_before + 1
        assert current_generation() == gen_after

        third = cached_json_or_compute("step3", "brief-meta", _compute, ttl_seconds=60)
        assert third == {"count": 2, "status": "ok"}
        assert calls == 2
    finally:
        reset_shared_cache()


def test_alembic_upgrade_head_creates_step3_tables(tmp_path: Path):
    db_path = (tmp_path / "step3_mig.db").resolve()
    db_url = f"sqlite:///{db_path.as_posix()}"
    env = os.environ.copy()
    env["DATABASE_URL"] = db_url
    env["AUTO_CREATE_SCHEMA"] = "false"

    up = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=ROOT_DIR,
        env=env,
        capture_output=True,
        text=True,
    )
    assert up.returncode == 0, f"alembic upgrade failed:\n{up.stdout}\n{up.stderr}"

    cur = subprocess.run(
        [sys.executable, "-m", "alembic", "current"],
        cwd=ROOT_DIR,
        env=env,
        capture_output=True,
        text=True,
    )
    assert cur.returncode == 0, f"alembic current failed:\n{cur.stdout}\n{cur.stderr}"
    assert "276baf933cd9" in cur.stdout

    chk = subprocess.run(
        [sys.executable, "-m", "alembic", "check"],
        cwd=ROOT_DIR,
        env=env,
        capture_output=True,
        text=True,
    )
    assert chk.returncode == 0, f"alembic check failed:\n{chk.stdout}\n{chk.stderr}"

    engine = create_engine(db_url)
    try:
        tables = set(inspect(engine).get_table_names())
        assert {"subscriberkey", "generatedreport", "proinquiry"}.issubset(tables)
    finally:
        engine.dispose()
