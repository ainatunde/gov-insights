"""Phase 2 regression suite: enrichment queue, official-source adapters, national coverage, and admin routes."""
from __future__ import annotations

import io
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sqlmodel import Session, select

from app.analytics.coverage import national_coverage_report
from app.config import get_settings
from app.curation.enrichment_queue import discover_enrichment_gaps, process_enrichment_queue
from app.curation.official_sources import (
    ingest_inec_officials_csv,
    parse_njc_press_releases,
    parse_state_house_releases,
)
from app.guardian.checks import run_all_checks
from app.models import (
    AdminRegion,
    EnrichmentTask,
    Institution,
    OfficeSeat,
    Official,
    Position,
    PositionEvidence,
)


def _make_png_bytes(width: int = 40, height: int = 40) -> bytes:
    """Create valid PNG image bytes >= MIN_SIDE (32px) for portrait caching tests."""
    img = Image.new("RGB", (width, height), color=(0, 135, 81))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _create_official_with_role(
    session: Session,
    *,
    slug: str,
    name: str,
    inst_slug: str,
    inst_name: str,
    inst_kind: str,
    pos_title: str,
    branch: str,
    publication_status: str = "verified",
    confirmed_at: datetime | None = None,
) -> Official:
    inst = Institution(
        slug=inst_slug,
        name=inst_name,
        normalized_name=inst_name.lower(),
        kind=inst_kind,
        country_code="NG",
        active=True,
    )
    session.add(inst)
    session.flush()
    assert inst.id is not None

    off = Official(
        slug=slug,
        name=name,
        normalized_name=name.lower(),
        publication_status=publication_status,
        active=True,
    )
    session.add(off)
    session.flush()
    assert off.id is not None

    pos = Position(
        official_id=off.id,
        institution_id=inst.id,
        title=pos_title,
        branch=branch,
        mandate_kind="appointed",
        temporal_status="current",
        temporal_basis="corroborated",
        source_name="Official Gazette",
        last_confirmed_at=confirmed_at,
    )
    session.add(pos)
    session.flush()
    return off


def test_enrichment_gap_discovery_priority_and_dedup(session: Session):
    """Federal officials rank above state, LGA, and vacant seats; re-discovery deduplicates; pending excluded."""
    now = datetime(2026, 5, 1, 12, 0, tzinfo=timezone.utc)

    fed = _create_official_with_role(
        session,
        slug="fed-minister",
        name="Amina Federal",
        inst_slug="fed-ministry-finance",
        inst_name="Federal Ministry of Finance",
        inst_kind="ministry",
        pos_title="Minister of Finance",
        branch="executive",
        confirmed_at=now,
    )
    state_off = _create_official_with_role(
        session,
        slug="state-governor",
        name="Bola State",
        inst_slug="lagos-state-gov",
        inst_name="Lagos State Government",
        inst_kind="state_government",
        pos_title="Governor of Lagos State",
        branch="executive",
        confirmed_at=now,
    )
    lga_off = _create_official_with_role(
        session,
        slug="lga-chair",
        name="Chidi Local",
        inst_slug="ikeja-lga-council",
        inst_name="Ikeja Local Government Council",
        inst_kind="local_government",
        pos_title="Chairman, Ikeja LGA",
        branch="local_government",
        confirmed_at=now,
    )
    pending_off = _create_official_with_role(
        session,
        slug="unverified-official",
        name="Pending Person",
        inst_slug="fed-ministry-works",
        inst_name="Federal Ministry of Works",
        inst_kind="ministry",
        pos_title="Minister of Works",
        branch="executive",
        publication_status="pending",
        confirmed_at=now,
    )

    board_inst = Institution(
        slug="nigeria-ports-board",
        name="Nigeria Ports Board",
        normalized_name="nigeria ports board",
        kind="other",
        country_code="NG",
        active=True,
    )
    session.add(board_inst)
    session.flush()
    assert board_inst.id is not None

    vacant_seat = OfficeSeat(
        slug="board-member-ports",
        title="Board Member",
        institution_id=board_inst.id,
        branch="other",
        mandate_kind="appointed",
        occupancy_status="incumbent_unknown",
    )
    session.add(vacant_seat)
    session.commit()

    first = discover_enrichment_gaps(session, limit=100, now=now)
    assert first["created"] > 0
    assert first["skipped_existing"] == 0

    tasks = list(session.exec(select(EnrichmentTask)))
    fed_tasks = [t for t in tasks if t.official_id == fed.id]
    state_tasks = [t for t in tasks if t.official_id == state_off.id]
    lga_tasks = [t for t in tasks if t.official_id == lga_off.id]
    seat_tasks = [t for t in tasks if t.seat_id == vacant_seat.id]
    pending_tasks = [t for t in tasks if t.official_id == pending_off.id]

    assert fed_tasks and all(t.priority == 90 for t in fed_tasks)
    assert state_tasks and all(t.priority == 80 for t in state_tasks)
    assert lga_tasks and all(t.priority == 60 for t in lga_tasks)
    assert seat_tasks and all(t.priority == 50 and t.target_kind == "seat" for t in seat_tasks)
    assert fed_tasks[0].priority > state_tasks[0].priority > lga_tasks[0].priority > seat_tasks[0].priority
    assert pending_tasks == []

    # Second run must not create duplicate pending tasks
    second = discover_enrichment_gaps(session, limit=100, now=now)
    assert second["created"] == 0
    assert second["skipped_existing"] == len(tasks)
    assert len(list(session.exec(select(EnrichmentTask)))) == len(tasks)


def test_enrichment_queue_execution_retry_backoff_and_max_attempts(
    session: Session,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """Queue execution enriches Wikipedia/portrait fields and enforces exponential backoff up to max_attempts."""
    monkeypatch.setenv("EVIDENCE_VAULT_ROOT", str(tmp_path / "vault"))
    get_settings.cache_clear()

    t0 = datetime(2026, 5, 2, 10, 0, tzinfo=timezone.utc)

    success_off = Official(
        slug="kudirat-kekere-ekun-test",
        name="Kudirat Kekere-Ekun",
        normalized_name="kudirat kekere ekun",
        wikipedia_title="Kudirat_Kekere-Ekun",
        portrait_url="https://upload.wikimedia.org/example/portrait.png",
        wikidata_qid="Q123456",
        publication_status="verified",
        active=True,
    )
    retry_off = Official(
        slug="retry-portrait-official",
        name="Retry Portrait Official",
        normalized_name="retry portrait official",
        portrait_url="https://upload.wikimedia.org/example/failing.png",
        summary="Existing summary",
        wikipedia_title="Retry_Portrait_Official",
        wikidata_qid="Q654321",
        publication_status="verified",
        active=True,
    )
    session.add(success_off)
    session.add(retry_off)
    session.flush()
    assert success_off.id is not None and retry_off.id is not None

    wiki_task = EnrichmentTask(
        target_kind="official",
        official_id=success_off.id,
        task_kind="wikipedia_bio",
        status="pending",
        priority=95,
        created_at=t0,
        updated_at=t0,
    )
    portrait_ok_task = EnrichmentTask(
        target_kind="official",
        official_id=success_off.id,
        task_kind="portrait_cache",
        status="pending",
        priority=90,
        created_at=t0,
        updated_at=t0,
    )
    session.add(wiki_task)
    session.add(portrait_ok_task)
    session.commit()

    sample_wikitext = (
        "{{Infobox judge\n"
        "| name = Kudirat Kekere-Ekun\n"
        "| alma_mater = [[University of Lagos]]\n"
        "| called_to_bar = 1981\n"
        "}}\n"
        "'''Kudirat Kekere-Ekun''' is a Nigerian jurist who serves as Chief Justice of Nigeria. "
        "She was called to the Nigerian Bar in 1981."
    )
    png_bytes = _make_png_bytes(48, 48)

    run_ok = process_enrichment_queue(
        session,
        limit=10,
        now=t0,
        wikipedia_fetcher=lambda _off: (sample_wikitext, "https://en.wikipedia.org/wiki/Kudirat_Kekere-Ekun"),
        portrait_fetcher=lambda _url: png_bytes,
    )
    assert run_ok == {"processed": 2, "completed": 2, "retried": 0, "failed": 0, "skipped": 0}

    session.refresh(success_off)
    session.refresh(wiki_task)
    session.refresh(portrait_ok_task)

    assert success_off.bar_call_year == 1981
    assert success_off.summary is not None and "Nigerian jurist" in success_off.summary
    assert success_off.portrait_path is not None and success_off.portrait_path.startswith("/media/img/")
    assert wiki_task.status == "completed"
    assert "[completed]" in wiki_task.decision_log
    assert portrait_ok_task.status == "completed"
    assert "[completed]" in portrait_ok_task.decision_log

    # Now verify exponential backoff & max_attempts failure transition
    failing_task = EnrichmentTask(
        target_kind="official",
        official_id=retry_off.id,
        task_kind="portrait_cache",
        status="pending",
        priority=85,
        max_attempts=3,
        created_at=t0,
        updated_at=t0,
    )
    session.add(failing_task)
    session.commit()

    def _timeout_fetcher(_url: str) -> bytes | None:
        raise RuntimeError("timeout")

    # Attempt 1 -> pending with 30m backoff (15 * 2^1)
    r1 = process_enrichment_queue(session, limit=10, now=t0, portrait_fetcher=_timeout_fetcher)
    assert r1["retried"] == 1
    assert r1["failed"] == 0
    session.refresh(failing_task)
    assert failing_task.attempts == 1
    assert failing_task.status == "pending"
    assert failing_task.next_attempt_at is not None
    expected_next_1 = (t0 + timedelta(minutes=30)).replace(tzinfo=None)
    assert failing_task.next_attempt_at.replace(tzinfo=None) == expected_next_1
    assert "timeout" in (failing_task.last_error or "")

    # Before next_attempt_at -> not picked up
    r_early = process_enrichment_queue(
        session,
        limit=10,
        now=t0 + timedelta(minutes=15),
        portrait_fetcher=_timeout_fetcher,
    )
    assert r_early["processed"] == 0

    # Attempt 2 -> pending with 60m backoff (15 * 2^2)
    t1 = t0 + timedelta(minutes=31)
    r2 = process_enrichment_queue(session, limit=10, now=t1, portrait_fetcher=_timeout_fetcher)
    assert r2["retried"] == 1
    session.refresh(failing_task)
    assert failing_task.attempts == 2
    assert failing_task.status == "pending"
    expected_next_2 = (t1 + timedelta(minutes=60)).replace(tzinfo=None)
    assert failing_task.next_attempt_at is not None
    assert failing_task.next_attempt_at.replace(tzinfo=None) == expected_next_2

    # Attempt 3 (>= max_attempts) -> failed
    t2 = t1 + timedelta(minutes=61)
    r3 = process_enrichment_queue(session, limit=10, now=t2, portrait_fetcher=_timeout_fetcher)
    assert r3["failed"] == 1
    assert r3["retried"] == 0
    session.refresh(failing_task)
    assert failing_task.attempts == 3
    assert failing_task.status == "failed"
    assert failing_task.next_attempt_at is None
    assert "[failed attempt 3/3]" in failing_task.decision_log


def test_parse_njc_and_state_house_press_releases():
    """NJC and State House parsers extract structured appointments, retirements, suspensions, and acting flags."""
    njc_html = """
    <article>
      <h1>National Judicial Council Press Release — 15 May 2025</h1>
      <p>The National Judicial Council recommended the appointment of Hon. Justice Amina Yusuf as Justice of the Supreme Court.</p>
      <p>The Council approved the compulsory retirement of Hon. Justice Musa Danladi of the High Court of Kano State.</p>
      <p>Furthermore, the Council approved the suspension of Hon. Justice Chinedu Okafor of the Federal High Court.</p>
    </article>
    """
    njc_items = parse_njc_press_releases(njc_html, source_url="https://njc.gov.ng/news/may-2025")
    assert len(njc_items) == 3
    by_name_njc = {item["official_name"]: item for item in njc_items}

    assert set(by_name_njc) == {"Amina Yusuf", "Musa Danladi", "Chinedu Okafor"}
    assert by_name_njc["Amina Yusuf"]["action"] == "appointment"
    assert by_name_njc["Amina Yusuf"]["court_level"] == "supreme_court"
    assert by_name_njc["Amina Yusuf"]["institution_name"] == "Supreme Court of Nigeria"
    assert by_name_njc["Amina Yusuf"]["source_name"] == "National Judicial Council"

    assert by_name_njc["Musa Danladi"]["action"] == "retirement"
    assert by_name_njc["Musa Danladi"]["court_level"] == "state_high_court"
    assert by_name_njc["Musa Danladi"]["institution_name"] == "High Court of Kano State"
    assert by_name_njc["Musa Danladi"]["source_name"] == "National Judicial Council"

    assert by_name_njc["Chinedu Okafor"]["action"] == "suspension"
    assert by_name_njc["Chinedu Okafor"]["court_level"] == "federal_high_court"
    assert by_name_njc["Chinedu Okafor"]["institution_name"] == "Federal High Court"
    assert by_name_njc["Chinedu Okafor"]["source_name"] == "National Judicial Council"

    sh_html = """
    <section>
      <h2>State House Press Release — 20 June 2025</h2>
      <p>President Bola Tinubu has approved the appointment of Dr. Ngozi Adeyemi as Minister of Finance.</p>
      <p>The President also appointed Alhaji Ibrahim Shehu as Director-General of the National Agency for Food and Drug Administration and Control.</p>
      <p>President Tinubu appointed Engr. Tunde Bakare as Acting Chairman of the Federal Inland Revenue Service.</p>
      <p>The President relieved Mr. Femi Adesina of his appointment as Special Adviser on Media and Publicity.</p>
    </section>
    """
    sh_items = parse_state_house_releases(sh_html, source_url="https://statehouse.gov.ng/releases/june-2025")
    assert len(sh_items) == 4
    by_name_sh = {item["official_name"]: item for item in sh_items}

    assert by_name_sh["Ngozi Adeyemi"]["action"] == "appointment"
    assert by_name_sh["Ngozi Adeyemi"]["is_acting"] is False
    assert by_name_sh["Ibrahim Shehu"]["action"] == "appointment"
    assert by_name_sh["Ibrahim Shehu"]["is_acting"] is False
    assert by_name_sh["Tunde Bakare"]["action"] == "appointment"
    assert by_name_sh["Tunde Bakare"]["is_acting"] is True
    assert by_name_sh["Femi Adesina"]["action"] == "removal"
    assert by_name_sh["Femi Adesina"]["is_acting"] is False
    assert all(item["source_name"] == "State House Abuja" for item in sh_items)


def test_inec_csv_ingestion_homonyms_and_seat_reconciliation(seeded_session: Session):
    """Same-named officials in different states/LGAs stay distinct; seats reconcile and re-ingestion is idempotent."""
    csv_payload = "\n".join(
        [
            "full_name,office_title,state,lga,party,is_acting,start_date,source_url",
            "Ibrahim Musa,Chairman,Benue,Gboko,APC,false,2024-10-05,https://inecnigeria.org/benue-gboko",
            "Ibrahim Musa,Chairman,Kano,Dala,NNPP,true,2024-11-01,https://inecnigeria.org/kano-dala",
        ]
    )

    first = ingest_inec_officials_csv(
        seeded_session,
        csv_payload,
        source_name="INEC Official List",
        source_url="https://inecnigeria.org/chairmen",
    )
    assert first["rows_processed"] == 2
    assert first["officials_created"] == 2
    assert first["positions_upserted"] == 2
    assert first["errors"] == []

    homonyms = list(
        seeded_session.exec(
            select(Official).where(Official.normalized_name == "ibrahim musa").order_by(Official.id)
        )
    )
    assert len(homonyms) == 2
    assert homonyms[0].state_region_id != homonyms[1].state_region_id
    assert homonyms[0].lga_region_id != homonyms[1].lga_region_id

    benue_gboko = seeded_session.exec(select(AdminRegion).where(AdminRegion.slug == "benue-gboko")).first()
    kano_dala = seeded_session.exec(select(AdminRegion).where(AdminRegion.slug == "kano-dala")).first()
    assert benue_gboko is not None and kano_dala is not None

    gboko_seat = seeded_session.exec(select(OfficeSeat).where(OfficeSeat.region_id == benue_gboko.id)).first()
    dala_seat = seeded_session.exec(select(OfficeSeat).where(OfficeSeat.region_id == kano_dala.id)).first()
    assert gboko_seat is not None and dala_seat is not None
    assert gboko_seat.occupancy_status == "occupied_verified"
    assert dala_seat.occupancy_status == "occupied_acting"

    positions = list(
        seeded_session.exec(
            select(Position).where(Position.official_id.in_([homonyms[0].id, homonyms[1].id]))
        )
    )
    assert len(positions) == 2
    assert {p.seat_id for p in positions} == {gboko_seat.id, dala_seat.id}

    evidences = list(
        seeded_session.exec(
            select(PositionEvidence).where(
                PositionEvidence.position_id.in_([p.id for p in positions if p.id is not None]),
                PositionEvidence.stance == "corroborates_current",
            )
        )
    )
    assert len(evidences) == 2

    # Idempotent re-ingestion: matches existing officials & updates without duplicating
    second = ingest_inec_officials_csv(
        seeded_session,
        csv_payload,
        source_name="INEC Official List",
        source_url="https://inecnigeria.org/chairmen",
    )
    assert second["officials_created"] == 0
    assert second["officials_matched"] == 2
    assert second["positions_upserted"] == 2
    assert (
        len(list(seeded_session.exec(select(Official).where(Official.normalized_name == "ibrahim musa"))))
        == 2
    )
    assert (
        len(
            list(
                seeded_session.exec(
                    select(Position).where(Position.official_id.in_([homonyms[0].id, homonyms[1].id]))
                )
            )
        )
        == 2
    )


def test_national_coverage_report_and_guardian_checks(seeded_session: Session):
    """Coverage report aggregates branch/mandate/LGA->state rollups and Guardian exposes Phase 2 checks."""
    csv_payload = "\n".join(
        [
            "full_name,office_title,state,lga,party,is_acting,start_date,source_url",
            "Babajide Sanwo-Olu,Governor of Lagos State,Lagos,,APC,false,2023-05-29,https://inecnigeria.org/lagos-gov",
            "Ibrahim Gboko,Chairman,Benue,Gboko,APC,false,2024-10-05,https://inecnigeria.org/gboko",
        ]
    )
    ingest_inec_officials_csv(seeded_session, csv_payload)

    # Also create an official missing bio/portrait/QID and an EnrichmentTask
    extra_off = Official(
        slug="incomplete-official",
        name="Incomplete Official",
        normalized_name="incomplete official",
        publication_status="verified",
        active=True,
    )
    seeded_session.add(extra_off)
    seeded_session.flush()
    assert extra_off.id is not None

    seeded_session.add(
        EnrichmentTask(
            target_kind="official",
            official_id=extra_off.id,
            task_kind="wikipedia_bio",
            status="pending",
            priority=70,
        )
    )
    seeded_session.commit()

    report = national_coverage_report(seeded_session)
    assert set(report.keys()) >= {
        "overall",
        "by_branch",
        "by_mandate",
        "by_state",
        "completeness",
        "enrichment_queue",
    }
    assert report["overall"]["occupied_verified"] >= 2
    assert report["overall"]["total_seats"] >= 774
    assert "executive" in report["by_branch"]
    assert "local_government" in report["by_branch"]
    assert "elected" in report["by_mandate"]

    by_state_map = {row["state_slug"]: row for row in report["by_state"]}
    assert len(by_state_map) == 37
    # Benue rolls up governor seat + all Benue LGA chairmanship seats (including verified Gboko LGA)
    assert by_state_map["benue"]["total_seats"] > 1
    assert by_state_map["benue"]["occupied_verified"] >= 1
    assert by_state_map["lagos"]["occupied_verified"] >= 1

    assert report["completeness"]["total_verified_officials"] >= 3
    assert report["completeness"]["missing_bio"] >= 3
    assert report["completeness"]["missing_portrait"] >= 3
    assert report["completeness"]["missing_wikidata_qid"] >= 3
    assert report["enrichment_queue"]["pending"] == 1
    assert report["enrichment_queue"]["by_kind"]["wikipedia_bio"]["pending"] == 1

    guardian = run_all_checks(seeded_session)
    check_ids = {c["id"]: c for c in guardian["checks"]}
    assert "seat_coverage_snapshot" in check_ids
    assert "enrichment_queue_health" in check_ids
    assert check_ids["seat_coverage_snapshot"]["status"] == "pass"
    assert check_ids["enrichment_queue_health"]["status"] == "pass"


def test_phase2_api_and_admin_coverage_routes(
    client: TestClient,
    seeded_session: Session,
    monkeypatch: pytest.MonkeyPatch,
):
    """Public coverage API and admin coverage/INEC/enrichment routes enforce auth, light theme, and workflows."""
    _ = seeded_session
    monkeypatch.setenv("DEBUG", "false")
    monkeypatch.setenv("ADMIN_API_KEY", "phase2-secret-key")
    get_settings.cache_clear()

    # 1. Public JSON API
    api_resp = client.get("/api/v1/coverage")
    assert api_resp.status_code == 200
    payload = api_resp.json()
    for key in ("overall", "by_state", "completeness", "enrichment_queue"):
        assert key in payload

    # 2. Unauthenticated admin routes are rejected
    unauth_get = client.get("/admin/coverage", follow_redirects=False)
    assert unauth_get.status_code in (401, 303)
    unauth_html = client.get(
        "/admin/coverage",
        headers={"Accept": "text/html"},
        follow_redirects=False,
    )
    assert unauth_html.status_code == 303
    assert unauth_html.headers["location"] == "/admin/login"

    unauth_enrich = client.post(
        "/admin/jobs/run-enrichment",
        headers={"Origin": "http://testserver"},
        follow_redirects=False,
    )
    assert unauth_enrich.status_code == 401

    unauth_inec = client.post(
        "/admin/import/inec",
        headers={"Origin": "http://testserver"},
        data={"csv_text": "full_name,office_title,state\nA,B,Lagos"},
        follow_redirects=False,
    )
    assert unauth_inec.status_code == 401

    # 3. Authenticate via /admin/login cookie over HTTPS (Secure cookie requires https) and verify X-API-Key
    key_get = client.get("/admin/coverage", headers={"X-API-Key": "phase2-secret-key"})
    assert key_get.status_code == 200

    client.base_url = "https://testserver"
    login_resp = client.post(
        "/admin/login",
        headers={"Origin": "https://testserver"},
        data={"api_key": "phase2-secret-key"},
        follow_redirects=False,
    )
    assert login_resp.status_code == 303

    # 4. Authenticated GET /admin/coverage renders light-theme HTML with no dark classes
    cov_resp = client.get("/admin/coverage")
    assert cov_resp.status_code == 200
    html_body = cov_resp.text
    assert "Coverage &amp; Enrichment Dashboard" in html_body
    assert "bg-slate-50" in html_body
    assert "bg-white" in html_body
    for dark_token in ("bg-slate-950", "bg-gray-900", "bg-zinc-950", "dark:"):
        assert dark_token not in html_body

    # 5. Authenticated POST /admin/import/inec imports CSV and redirects cleanly
    csv_text = (
        "full_name,office_title,state,lga,party,is_acting,start_date,source_url\n"
        "Adebayo Ogunlesi,Chairman,Lagos,Ikeja,APC,false,2024-09-12,https://inecnigeria.org/ikeja\n"
    )
    import_resp = client.post(
        "/admin/import/inec",
        headers={"Origin": "https://testserver"},
        data={
            "csv_text": csv_text,
            "source_name": "INEC Official List",
            "source_url": "https://inecnigeria.org/ikeja",
        },
        follow_redirects=False,
    )
    assert import_resp.status_code == 303
    assert import_resp.headers["location"].startswith("/admin/coverage?msg=")

    # Verify imported official is reflected in /api/v1/coverage
    after_import = client.get("/api/v1/coverage").json()
    assert after_import["overall"]["occupied_verified"] >= 1

    # 6. Authenticated POST /admin/jobs/run-enrichment runs and redirects cleanly
    enrich_resp = client.post(
        "/admin/jobs/run-enrichment",
        headers={"Origin": "https://testserver"},
        data={"limit": "10"},
        follow_redirects=False,
    )
    assert enrich_resp.status_code == 303
    assert enrich_resp.headers["location"].startswith("/admin/coverage?msg=")
