"""Tests for the Zero-Dependency Hardening, Search, Ops & UX Sprint (Items #1-#9)."""
from __future__ import annotations

import json
import math
import pickle
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from app.alerts.service import process_alert_retries, subscribe_watchlist
from app.curation.wikidata_officials import (
    SPARQL_MAX_PAGE,
    sync_wikidata_batch,
    sync_wikidata_qids,
)
from app.documents.service import upsert_public_document
from app.governance.decisions import upsert_government_decision
from app.governance.policies import upsert_policy_regulation
from app.governance.specialized import (
    upsert_audit_finding,
    upsert_diplomatic_engagement,
    upsert_judicial_case,
    upsert_legislative_bill,
)
from app.embeddings.client import EmbeddingClient
from app.embeddings.jobs import index_missing_embeddings
from app.models import (
    AdminRegion,
    AlertEvent,
    AlertSubscription,
    AuditFinding,
    GovernmentDecision,
    JudicialCase,
    LegislativeBill,
    OperationalRun,
    PolicyRegulation,
    TextEmbedding,
)
from app.projects.registry import resolve_or_create_project
from app.scheduler import start_scheduler, stop_scheduler
from app.seed import seed
from app.tasks import enqueue_or_run, run_documents_rss_and_recheck_task
from app.worker import _is_rq_mode

REPO_ROOT = Path(__file__).resolve().parent.parent


def _seed_sample_entities(session: Session) -> None:
    """Insert one verified record for each Wave 1-3 entity type containing 'Zdep'."""
    seed(session)
    lagos = session.exec(select(AdminRegion).where(AdminRegion.slug == "lagos")).first()
    resolve_or_create_project(
        session,
        title="Zdep Lagos Rail Expansion",
        commitment_kind="infrastructure",
        sector="transportation",
        lifecycle_status="under_implementation",
        source_name="Federal Ministry of Transportation",
        source_url="https://example.gov.ng/zdep-rail",
        region_id=lagos.id if lagos else None,
        publication_status="verified",
    )
    doc, _, _ = upsert_public_document(
        session,
        title="Zdep Official Gazette Notice",
        url="https://example.gov.ng/zdep-gazette",
        doc_kind="gazette",
        raw_text="Zdep gazette establishing public reporting standards.",
    )
    doc.publication_status = "verified"
    session.add(doc)
    dec, _ = upsert_government_decision(
        session,
        title="Zdep FEC Approval Directive",
        decision_kind="fec_approval",
        announcing_authority="Federal Executive Council",
        sector="energy",
        implementation_status="announced",
        decision_date=date(2026, 2, 10),
        summary="Zdep approval for grid metering upgrade.",
        source_name="State House",
        source_url="https://example.gov.ng/zdep-fec",
    )
    dec.publication_status = "verified"
    session.add(dec)
    pol, _ = upsert_policy_regulation(
        session,
        title="Zdep CBN FX Circular",
        policy_kind="regulatory_order",
        reference_code="ZDEP-CBN-01",
        sector="finance",
        status="effective",
        effective_on=date(2026, 3, 1),
        what_changed="Updated settlement guidance.",
        source_name="CBN",
        source_url="https://example.gov.ng/zdep-cbn",
    )
    pol.publication_status = "verified"
    session.add(pol)
    bill, _ = upsert_legislative_bill(
        session,
        title="Zdep Civic Transparency Bill",
        bill_number="SB-991",
        chamber="senate",
        stage="second_reading",
        sector="governance",
        introduced_on=date(2026, 1, 15),
        source_name="National Assembly",
        source_url="https://example.gov.ng/zdep-bill",
    )
    bill.publication_status = "verified"
    session.add(bill)
    jc, _ = upsert_judicial_case(
        session,
        title="Zdep Federation vs State Dispute",
        suit_number="SC/CV/991/2026",
        case_kind="constitutional",
        disposition_status="judgment_delivered",
        filed_on=date(2026, 1, 5),
        is_published_judgment=True,
        source_name="Supreme Court",
        source_url="https://example.gov.ng/zdep-case",
    )
    jc.publication_status = "verified"
    session.add(jc)
    aud, _ = upsert_audit_finding(
        session,
        title="Zdep Auditor General Query",
        oversight_body="oaugf",
        finding_kind="reported_finding",
        followup_status="awaiting_followup",
        fiscal_year=2025,
        amount_ngn=125_000_000.0,
        source_name="OAuGF",
        source_url="https://example.gov.ng/zdep-audit",
    )
    aud.publication_status = "verified"
    session.add(aud)
    dip, _ = upsert_diplomatic_engagement(
        session,
        title="Zdep Nigeria-Ghana Energy Dialogue",
        partner_country_code="GHA",
        engagement_kind="bilateral_agreement",
        is_binding_agreement=False,
        source_name="MFA",
        source_url="https://example.gov.ng/zdep-diplo",
    )
    dip.publication_status = "verified"
    session.add(dip)
    # Pending record must NOT appear in public search
    pending_dec, _ = upsert_government_decision(
        session,
        title="Zdep Unverified Secret Memo",
        decision_kind="presidential_directive",
        source_name="Unverified Blog",
    )
    pending_dec.publication_status = "pending_review"
    session.add(pending_dec)
    session.commit()


def test_unified_search_html_and_api(client: TestClient, session: Session):
    _seed_sample_entities(session)

    api_res = client.get("/api/v1/search?q=Zdep")
    assert api_res.status_code == 200
    payload = api_res.json()
    for key in ("projects", "decisions", "policies", "documents", "bills", "cases", "audits", "diplomacy"):
        assert len(payload[key]) >= 1, f"expected matches in {key}"
        assert payload["totals"][key] >= 1
    assert all("Secret Memo" not in d["title"] for d in payload["decisions"])

    html_res = client.get("/search?q=Zdep")
    assert html_res.status_code == 200
    body = html_res.text
    assert "Zdep Lagos Rail Expansion" in body
    assert "Zdep Official Gazette Notice" in body
    assert "Zdep FEC Approval Directive" in body
    assert "Zdep CBN FX Circular" in body
    assert "Zdep Civic Transparency Bill" in body
    assert "Zdep Federation vs State Dispute" in body
    assert "Zdep Auditor General Query" in body
    assert "Zdep Nigeria-Ghana Energy Dialogue" in body
    assert "Zdep Unverified Secret Memo" not in body

    tab_res = client.get("/search?q=Zdep&tab=bills")
    assert tab_res.status_code == 200
    assert "Zdep Civic Transparency Bill" in tab_res.text


def test_homepage_intel_pulse_and_nigeria_map(client: TestClient, session: Session):
    _seed_sample_entities(session)

    home = client.get("/")
    assert home.status_code == 200
    assert "Zdep FEC Approval Directive" in home.text or "Zdep CBN FX Circular" in home.text
    assert 'action="/search"' in home.text

    for path in ("/projects", "/local-governments"):
        res = client.get(path)
        assert res.status_code == 200
        assert 'viewBox="0 0 760 430"' in res.text
        assert "lagos" in res.text.lower()
        assert "fct" in res.text.lower()


def test_admin_quick_add_jobs_and_recent_runs(client: TestClient, session: Session, monkeypatch):
    monkeypatch.setenv("ADMIN_API_KEY", "test-admin-secret-9999")
    seed(session)
    session.add(OperationalRun(job_name="curation_cycle", status="completed", summary_json="{}"))
    session.commit()

    # Unauthenticated calls must be rejected (401/403/303)
    unauth = client.post(
        "/admin/decisions/add",
        data={"title": "Unauth Decision", "source_name": "Nowhere"},
        follow_redirects=False,
    )
    assert unauth.status_code in (401, 403, 303)
    assert session.exec(select(GovernmentDecision).where(GovernmentDecision.title == "Unauth Decision")).first() is None

    headers = {"X-Admin-Key": "test-admin-secret-9999", "Origin": "http://testserver"}

    assert (
        client.post(
            "/admin/decisions/add",
            headers=headers,
            data={"title": "Admin FEC Decision", "source_name": "State House", "decision_date": "2026-04-01"},
            follow_redirects=False,
        ).status_code
        == 303
    )
    assert (
        client.post(
            "/admin/policies/add",
            headers=headers,
            data={"title": "Admin Policy Circular", "source_name": "CBN", "status": "effective"},
            follow_redirects=False,
        ).status_code
        == 303
    )
    assert (
        client.post(
            "/admin/bills/add",
            headers=headers,
            data={"title": "Admin Senate Bill", "bill_number": "SB-404", "source_name": "NASS"},
            follow_redirects=False,
        ).status_code
        == 303
    )
    assert (
        client.post(
            "/admin/cases/add",
            headers=headers,
            data={
                "title": "Admin Alleged Fraud Dispute",
                "suit_number": "FHC/ABJ/12/2026",
                "disposition_status": "hearing",
                "is_published_judgment": "true",
                "summary": "Unproven allegation awaiting court hearing.",
                "source_name": "Court Registry",
            },
            follow_redirects=False,
        ).status_code
        == 303
    )
    assert (
        client.post(
            "/admin/audits/add",
            headers=headers,
            data={"title": "Admin Audit Query", "fiscal_year": "2025", "amount_ngn": "5000000", "source_name": "OAuGF"},
            follow_redirects=False,
        ).status_code
        == 303
    )

    assert session.exec(select(GovernmentDecision).where(GovernmentDecision.title == "Admin FEC Decision")).first() is not None
    assert session.exec(select(PolicyRegulation).where(PolicyRegulation.title == "Admin Policy Circular")).first() is not None
    assert session.exec(select(LegislativeBill).where(LegislativeBill.title == "Admin Senate Bill")).first() is not None
    saved_case = session.exec(select(JudicialCase).where(JudicialCase.title == "Admin Alleged Fraud Dispute")).first()
    assert saved_case is not None
    assert saved_case.is_published_judgment is False
    assert session.exec(select(AuditFinding).where(AuditFinding.title == "Admin Audit Query")).first() is not None

    assert client.post("/admin/jobs/deliver-alerts", headers=headers, follow_redirects=False).status_code == 303
    emb_resp = client.post("/admin/jobs/index-embeddings", headers=headers, follow_redirects=False)
    assert emb_resp.status_code == 303
    assert "skipped" in emb_resp.headers["location"].lower()
    assert "embeddings_url" in emb_resp.headers["location"].lower()

    admin_html = client.get("/admin", headers=headers)
    assert admin_html.status_code == 200
    assert "curation_cycle" in admin_html.text
    assert "/admin/jobs/deliver-alerts" in admin_html.text
    assert "/admin/jobs/index-embeddings" in admin_html.text
    assert "/admin/decisions/add" in admin_html.text


def test_rq_task_helper_and_worker_mode(monkeypatch):
    def _add(a: int, b: int) -> int:
        return a + b

    monkeypatch.setenv("USE_TASK_QUEUE", "false")
    monkeypatch.setenv("REDIS_URL", "")
    inline_res = enqueue_or_run(_add, 2, 3, job_name="inline_add")
    assert inline_res == {"mode": "inline", "job_name": "inline_add", "result": 5}

    class FakeQueueNoConn:
        def __init__(self) -> None:
            self.calls = []

        def enqueue(self, fn, *args, **kwargs):
            self.calls.append((fn, args, kwargs))
            return SimpleNamespace(id="job-123")

    fake_q = FakeQueueNoConn()
    queued_res = enqueue_or_run(_add, 4, 5, job_name="rq_add", queue=fake_q)
    assert queued_res == {"mode": "queued", "job_name": "rq_add", "job_id": "job-123"}
    assert len(fake_q.calls) == 1

    monkeypatch.delenv("RQ_WORKER", raising=False)
    assert _is_rq_mode([]) is False
    assert _is_rq_mode(["--rq"]) is True
    monkeypatch.setenv("RQ_WORKER", "true")
    assert _is_rq_mode([]) is True

    # Ensure the document sync task is pickleable for real RQ queues
    dumped = pickle.dumps(run_documents_rss_and_recheck_task)
    assert pickle.loads(dumped) is run_documents_rss_and_recheck_task


def test_process_alert_retries_success_backoff_and_permanent_failure(session: Session):
    with patch("app.alerts.service.validate_public_https_url", side_effect=lambda u: u):
        sub_ok = subscribe_watchlist(
            session,
            webhook_url="https://hooks.example.org/ok",
            keyword="power",
        )
        sub_fail = subscribe_watchlist(
            session,
            webhook_url="https://hooks.example.org/fail",
            keyword="rail",
        )
    session.commit()

    now = datetime(2026, 4, 15, 12, 0, tzinfo=timezone.utc)
    ev_ok = AlertEvent(
        subscription_id=sub_ok.id,
        event_kind="status_changed",
        dedupe_key="retry-ok-1",
        title="Power project update",
        body="Milestone reached",
        status="failed",
        retry_count=1,
        next_retry_at=now - timedelta(minutes=1),
    )
    ev_cap = AlertEvent(
        subscription_id=sub_fail.id,
        event_kind="status_changed",
        dedupe_key="retry-fail-cap",
        title="Rail project update",
        body="Retry exhausted",
        status="failed",
        retry_count=4,
        next_retry_at=now - timedelta(minutes=1),
    )
    ev_future = AlertEvent(
        subscription_id=sub_ok.id,
        event_kind="status_changed",
        dedupe_key="retry-future",
        title="Not due yet",
        body="Should be skipped",
        status="failed",
        retry_count=1,
        next_retry_at=now + timedelta(hours=2),
    )
    session.add_all([ev_ok, ev_cap, ev_future])
    session.commit()

    def _fake_post_json_public(url: str, payload: dict) -> None:
        if not url.endswith("/ok"):
            raise RuntimeError("HTTP 502")

    with patch("app.alerts.service.post_json_public", side_effect=_fake_post_json_public):
        stats = process_alert_retries(session, limit=20, max_retries=5, now=now)

    assert stats["processed"] == 2
    assert stats["sent"] == 1
    assert stats["permanently_failed"] == 1

    session.refresh(ev_ok)
    session.refresh(ev_cap)
    session.refresh(ev_future)
    assert ev_ok.status == "sent"
    assert ev_ok.next_retry_at is None
    assert ev_cap.status == "permanently_failed"
    assert ev_cap.retry_count == 5
    assert ev_future.status == "failed"


def test_scheduler_registers_all_ten_jobs():
    stop_scheduler()
    sched = start_scheduler()
    try:
        ids = {job.id for job in sched.get_jobs()}
    finally:
        stop_scheduler()
    expected = {
        "curation_cycle",
        "pro_daily_reports",
        "pro_weekly_reports",
        "pro_monthly_reports",
        "project_followup_monitor",
        "document_recheck",
        "worldbank_projects_sync",
        "worldbank_indicators_sync",
        "project_guardian_reconcile",
        "alert_retry_delivery",
    }
    assert expected.issubset(ids)
    assert len(ids) == 10


def test_embedding_client_and_incremental_indexer(session: Session):
    _seed_sample_entities(session)

    # Disabled no-op
    disabled = index_missing_embeddings(session, client=None)
    assert disabled["disabled"] == 1
    assert disabled["indexed"] == 0

    def _ollama_handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/embed"
        return httpx.Response(200, json={"embeddings": [[3.0, 4.0]]})

    ollama = EmbeddingClient(
        "http://ollama.local:11434/api/embed",
        model="nomic-embed-text",
        client=httpx.Client(transport=httpx.MockTransport(_ollama_handler)),
    )
    vec = ollama.embed("lagos rail")
    assert vec is not None
    assert math.isclose(vec[0], 0.6, rel_tol=1e-6)
    assert math.isclose(vec[1], 0.8, rel_tol=1e-6)

    def _openai_handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/embeddings"
        assert request.headers.get("Authorization") == "Bearer test-key"
        return httpx.Response(200, json={"data": [{"embedding": [0.0, 5.0]}]})

    openai_client = EmbeddingClient(
        "http://api.local/v1/embeddings",
        model="text-embedding-3-small",
        api_key="test-key",
        client=httpx.Client(transport=httpx.MockTransport(_openai_handler)),
    )
    ovec = openai_client.embed("policy circular")
    assert ovec is not None
    assert math.isclose(ovec[1], 1.0, rel_tol=1e-6)

    def _err_handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"error": "boom"})

    broken = EmbeddingClient(
        "http://broken.local",
        model="m",
        client=httpx.Client(transport=httpx.MockTransport(_err_handler)),
    )
    assert broken.embed("anything") is None

    first_run = index_missing_embeddings(session, client=ollama, limit_per_kind=10)
    assert first_run["indexed"] >= 5
    assert first_run["disabled"] == 0
    count_after_first = len(list(session.exec(select(TextEmbedding))))

    second_run = index_missing_embeddings(session, client=ollama, limit_per_kind=10)
    assert second_run["indexed"] == 0
    assert second_run["skipped_existing"] >= 5
    assert len(list(session.exec(select(TextEmbedding)))) == count_after_first


def test_wikidata_wbgetentities_and_sparql_halving(session: Session):
    assert SPARQL_MAX_PAGE == 25

    def _wb_handler(request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params)
        assert params.get("action") == "wbgetentities"
        ids = params.get("ids", "").split("|")
        entities = {}
        for qid in ids:
            if qid == "Q900001":
                entities[qid] = {
                    "id": qid,
                    "labels": {"en": {"value": "Ada Example"}},
                    "descriptions": {"en": {"value": "Nigerian politician"}},
                    "claims": {
                        "P106": [{"mainsnak": {"datavalue": {"value": {"id": "Q82955"}}}}],
                    },
                }
            else:
                entities[qid] = {"id": qid, "labels": {"en": {"value": "Nigeria"}}}
        return httpx.Response(200, json={"entities": entities})

    wb_client = httpx.Client(transport=httpx.MockTransport(_wb_handler))
    res = sync_wikidata_qids(session, ["Q900001", "Q900001"], client=wb_client)
    assert res["fetched"] == 1
    assert res["created"] == 1
    assert res["errors"] == []

    sparql_calls: list[int] = []

    def _sparql_handler(request: httpx.Request) -> httpx.Response:
        if "query.wikidata.org" in str(request.url):
            query = request.url.params.get("query", "")
            limit_val = int(query.split("LIMIT ")[1].split()[0])
            sparql_calls.append(limit_val)
            if limit_val > 12:
                return httpx.Response(429, text="rate limited")
            return httpx.Response(
                200,
                json={"results": {"bindings": [{"person": {"value": "http://www.wikidata.org/entity/Q900002"}}]}},
            )
        return httpx.Response(
            200,
            json={
                "entities": {
                    "Q900002": {
                        "id": "Q900002",
                        "labels": {"en": {"value": "Bola Sample"}},
                        "descriptions": {"en": {"value": "Nigerian senator"}},
                        "claims": {},
                    }
                }
            },
        )

    sp_client = httpx.Client(transport=httpx.MockTransport(_sparql_handler))
    batch_res = sync_wikidata_batch(session, limit=25, offset=0, client=sp_client)
    assert any(v >= 25 for v in sparql_calls)
    assert any(v <= 12 for v in sparql_calls)
    assert batch_res["qids"] >= 1
    assert batch_res["upserted"] >= 1


def test_pro_watchlists_exports_metrics_and_ops_files(client: TestClient, session: Session):
    _seed_sample_entities(session)

    # Create, view, and deactivate watchlist
    create_res = client.post(
        "/pro/watchlists",
        data={
            "email": "analyst@example.org",
            "digest_mode": "daily",
            "sector": "energy",
            "keyword": "Zdep",
        },
        follow_redirects=False,
    )
    assert create_res.status_code == 303
    sub = session.exec(select(AlertSubscription).where(AlertSubscription.email == "analyst@example.org")).first()
    assert sub is not None
    assert sub.active is True

    wl_page = client.get("/pro/watchlists")
    assert wl_page.status_code == 200
    assert "analyst@example.org" in wl_page.text

    deact_res = client.post(f"/pro/watchlists/{sub.id}/deactivate", follow_redirects=False)
    assert deact_res.status_code == 303
    session.refresh(sub)
    assert sub.active is False

    # 6 new exports
    for path, marker in [
        ("/export/projects.csv", "Zdep Lagos Rail Expansion"),
        ("/export/decisions.csv", "Zdep FEC Approval Directive"),
        ("/export/policies.csv", "Zdep CBN FX Circular"),
        ("/export/bills.csv", "Zdep Civic Transparency Bill"),
        ("/export/audits.csv", "Zdep Auditor General Query"),
    ]:
        resp = client.get(path)
        assert resp.status_code == 200
        assert "text/csv" in resp.headers.get("content-type", "")
        assert marker in resp.text

    ftm = client.get("/export/follow-the-money.json")
    assert ftm.status_code == 200
    ftm_json = json.loads(ftm.text)
    assert isinstance(ftm_json, dict)
    assert "stages" in ftm_json
    assert "citations" in ftm_json

    # Ops metrics
    metrics = client.get("/api/v1/metrics")
    assert metrics.status_code == 200
    m = metrics.json()
    assert m["counts"]["projects"] >= 1
    assert m["counts"]["decisions"] >= 1
    assert m["guardian_checks_count"] >= 17
    assert "runtime" in m

    # Infra files
    compose_txt = (REPO_ROOT / "docker-compose.prod.yml").read_text(encoding="utf-8")
    assert "alembic upgrade head && python -m app.seed" in compose_txt
    for script_name in ("backup_pg.sh", "restore_pg.sh"):
        script_txt = (REPO_ROOT / "scripts" / script_name).read_text(encoding="utf-8")
        assert "set -euo pipefail" in script_txt
