"""Wave 1 tests: unified document intelligence, SHA-256 versioning, source health, API/UI, and Guardian Check #15."""
from __future__ import annotations

from datetime import date, timedelta

from fpdf import FPDF
from sqlmodel import Session, select

from app.documents.extractor import (
    MAX_PDF_BYTES,
    classify_document_kind,
    compute_content_sha256,
    extract_html_text,
    extract_pdf_text,
    summarize_text_diff,
)
from app.documents.service import (
    ingest_official_rss_documents,
    link_document_entity,
    recheck_due_documents,
    record_source_fetch_result,
    source_health_summary,
    upsert_public_document,
)
from app.guardian.checks import run_all_checks
from app.models import (
    DocumentEntityLink,
    DocumentVersion,
    Institution,
    PublicDocument,
    Source,
    utcnow,
)


def _sample_pdf_bytes(text: str) -> bytes:
    pdf = FPDF()
    pdf.add_page()
    pdf.set_font("Helvetica", size=12)
    pdf.multi_cell(0, 8, text)
    return bytes(pdf.output())


def test_document_extractors_and_classification():
    html = (
        "<html><head><style>body{color:red}</style><script>alert(1)</script></head>"
        "<body><h1>CBN Circular &amp; Guidelines</h1><p>Effective   January 2026.</p></body></html>"
    )
    cleaned = extract_html_text(html)
    assert "alert" not in cleaned
    assert "color:red" not in cleaned
    assert "CBN Circular & Guidelines" in cleaned

    pdf_bytes = _sample_pdf_bytes("Federal Ministry of Finance 2026 Appropriation Act Summary")
    pdf_text, pages = extract_pdf_text(pdf_bytes)
    assert pages == 1
    assert "Appropriation Act" in pdf_text

    try:
        extract_pdf_text(b"0" * (MAX_PDF_BYTES + 1))
        raise AssertionError("Expected ValueError for oversized PDF")
    except ValueError:
        pass

    assert classify_document_kind("Executive Order No. 14 on Energy") == "executive_order"
    assert classify_document_kind("CBN Revised FX Circular") == "circular"
    assert classify_document_kind("BPP Procurement Notice: Highway Works") == "procurement_notice"
    assert classify_document_kind("Supreme Court Judgment SC/123/2025") == "judgment"
    assert classify_document_kind("OAuGF Annual Audit Report 2024") == "audit_report"
    assert classify_document_kind("MOU Signed for Rail Modernization") == "agreement_mou"

    diff = summarize_text_diff("Budget NGN 100B\nLine 2", "Budget NGN 120B\nLine 2")
    assert "100B" in diff and "120B" in diff
    assert len(compute_content_sha256("hello")) == 64


def test_upsert_document_dedupes_identical_and_versions_changes(seeded_session: Session):
    cbn = seeded_session.exec(select(Institution).where(Institution.slug == "central-bank-of-nigeria")).first()
    assert cbn is not None

    doc, created, changed = upsert_public_document(
        seeded_session,
        url="https://cbn.gov.ng/circulars/2026-fx-01",
        title="CBN Foreign Exchange Market Circular 2026",
        raw_text="Initial FX guidelines effective immediately.",
        institution_id=cbn.id,
        published_on=date(2026, 1, 15),
    )
    assert created is True
    assert changed is False
    assert doc.canonical_uid is not None and doc.canonical_uid.startswith("GI-DOC-")
    assert doc.version_count == 1

    # Identical content must NOT create a new version
    doc2, created2, changed2 = upsert_public_document(
        seeded_session,
        url="https://cbn.gov.ng/circulars/2026-fx-01",
        title="CBN Foreign Exchange Market Circular 2026",
        raw_text="Initial FX guidelines effective immediately.",
        institution_id=cbn.id,
    )
    assert doc2.id == doc.id
    assert created2 is False
    assert changed2 is False
    assert doc2.version_count == 1

    # Modified content creates version 2 with diff_summary
    doc3, created3, changed3 = upsert_public_document(
        seeded_session,
        url="https://cbn.gov.ng/circulars/2026-fx-01",
        title="CBN Foreign Exchange Market Circular 2026",
        raw_text="Amended FX guidelines with updated reporting window.",
        institution_id=cbn.id,
    )
    assert created3 is False
    assert changed3 is True
    assert doc3.version_count == 2
    versions = list(
        seeded_session.exec(
            select(DocumentVersion)
            .where(DocumentVersion.document_id == doc.id)
            .order_by(DocumentVersion.version_number)
        )
    )
    assert len(versions) == 2
    assert versions[1].diff_summary and "Amended" in versions[1].diff_summary

    # Entity link idempotency
    lnk1 = link_document_entity(
        seeded_session,
        document_id=doc.id,
        entity_kind="institution",
        entity_id=cbn.id,
        role="primary_source",
    )
    lnk2 = link_document_entity(
        seeded_session,
        document_id=doc.id,
        entity_kind="institution",
        entity_id=cbn.id,
        role="primary_source",
    )
    assert lnk1.id == lnk2.id
    all_links = list(seeded_session.exec(select(DocumentEntityLink)))
    assert len(all_links) == 1


def test_official_rss_ingestion_recheck_and_source_health(seeded_session: Session):
    statehouse_rss = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel>
      <title>State House Abuja</title>
      <item>
        <title>President Signs Executive Order on Power Sector Metering</title>
        <link>https://statehouse.gov.ng/news/executive-order-metering</link>
        <description>Official press release from State House Abuja on metering directive.</description>
        <pubDate>Tue, 01 Dec 2026 10:00:00 +0000</pubDate>
      </item>
    </channel></rss>"""

    nerc_rss = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel>
      <title>NERC Nigeria</title>
      <item>
        <title>NERC Issues Regulatory Order on DisCo Service Standards</title>
        <link>https://nerc.gov.ng/orders/disco-standards-2026</link>
        <description>Nigerian Electricity Regulatory Commission order update.</description>
        <pubDate>Wed, 02 Dec 2026 12:00:00 +0000</pubDate>
      </item>
    </channel></rss>"""

    def fake_rss_fetcher(url: str) -> str:
        if "statehouse.gov.ng" in url:
            return statehouse_rss
        if "nerc.gov.ng" in url:
            return nerc_rss
        raise RuntimeError("Simulated portal timeout")

    summary = ingest_official_rss_documents(seeded_session, fetcher=fake_rss_fetcher, limit_per_source=10)
    assert summary["sources_checked"] == 3
    assert summary["sources_ok"] == 2
    assert summary["sources_failed"] == 1
    assert summary["created"] == 2

    # Idempotent second run
    summary2 = ingest_official_rss_documents(seeded_session, fetcher=fake_rss_fetcher, limit_per_source=10)
    assert summary2["created"] == 0
    assert summary2["unchanged"] == 2

    # Make one doc due for recheck -> updated HTML, and one doc -> 404 broken
    docs = list(seeded_session.exec(select(PublicDocument).order_by(PublicDocument.id)))
    past = utcnow() - timedelta(hours=2)
    for d in docs:
        d.next_check_at = past
        seeded_session.add(d)
    seeded_session.commit()

    def fake_recheck_fetcher(url: str) -> tuple[int, str, bytes]:
        if "executive-order-metering" in url:
            return (200, "text/html", b"<html><body><p>Updated text with implementation schedule.</p></body></html>")
        return (404, "text/html", b"Not found")

    recheck = recheck_due_documents(seeded_session, limit=10, fetcher=fake_recheck_fetcher)
    assert recheck["checked"] == 2
    assert recheck["changed"] == 1
    assert recheck["broken"] == 1

    # Record 3 consecutive failures on bpp-rss -> Guardian warns
    bpp_src = seeded_session.exec(select(Source).where(Source.slug == "bpp-rss")).first()
    assert bpp_src is not None
    record_source_fetch_result(seeded_session, bpp_src, ok=False, http_status=503, error="timeout")
    seeded_session.commit()

    health = source_health_summary(seeded_session)
    assert health["total_documents"] == 2
    assert health["broken_documents"] == 1
    assert health["failing_sources"] >= 1

    guardian = run_all_checks(seeded_session)
    by_id = {c["id"]: c for c in guardian["checks"]}
    assert "document_and_source_health" in by_id
    assert by_id["document_and_source_health"]["status"] == "warn"


def test_documents_web_and_api_routes(client, seeded_session: Session):
    doc, _, _ = upsert_public_document(
        seeded_session,
        url="https://bpp.gov.ng/notices/2026-rail-tender",
        title="BPP Procurement Notice: Abuja Rail Phase 2",
        raw_text="Open competitive bidding notice for Abuja Rail Phase 2.",
        doc_kind="procurement_notice",
        published_on=date(2026, 2, 10),
    )
    seeded_session.commit()

    resp_list = client.get("/documents")
    assert resp_list.status_code == 200
    assert "Abuja Rail Phase 2" in resp_list.text
    assert "bg-slate-950" not in resp_list.text and "dark:" not in resp_list.text

    resp_detail = client.get(f"/documents/{doc.slug}")
    assert resp_detail.status_code == 200
    assert doc.canonical_uid in resp_detail.text
    assert doc.content_sha256[:12] in resp_detail.text

    resp_api_list = client.get("/api/v1/documents?doc_kind=procurement_notice")
    assert resp_api_list.status_code == 200
    payload = resp_api_list.json()
    assert payload["total"] == 1
    assert payload["items"][0]["slug"] == doc.slug

    resp_api_detail = client.get(f"/api/v1/documents/{doc.slug}")
    assert resp_api_detail.status_code == 200
    assert resp_api_detail.json()["document"]["canonical_uid"] == doc.canonical_uid
    assert len(resp_api_detail.json()["versions"]) == 1

    resp_health = client.get("/api/v1/sources/health")
    assert resp_health.status_code == 200
    assert resp_health.json()["total_documents"] == 1
    assert len(resp_health.json()["sources"]) >= 17
