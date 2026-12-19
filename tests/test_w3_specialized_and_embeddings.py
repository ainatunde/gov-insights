"""Wave 3 tests: bills, judicial case safeguards, audits, World Bank indicators, diplomacy, embeddings, Pro brief #15, and Guardian #17."""
from __future__ import annotations

from datetime import date

from sqlmodel import Session, select

from app.analytics.intelligence import ask_gov_insights
from app.curation.worldbank import ingest_worldbank_indicators
from app.embeddings.store import cosine, is_unit, pack, semantic_search, unpack, upsert_embedding
from app.governance.specialized import (
    diplomatic_country_profiles,
    extract_specialized_from_documents_and_items,
    regional_indicators_comparison,
    upsert_audit_finding,
    upsert_diplomatic_engagement,
    upsert_judicial_case,
    upsert_legislative_bill,
)
from app.guardian.checks import run_all_checks
from app.models import (
    AuditFinding,
    DiplomaticEngagement,
    Institution,
    JudicialCase,
    LegislativeBill,
    Official,
    RegionalIndicator,
)
from app.people.merge import merge_officials
from app.reports.generator import REPORT_CATALOG, generate_report_pdf


def test_editorial_safeguards_for_cases_and_diplomacy(seeded_session: Session):
    # Allegation-only text WITHOUT judgment citation MUST NOT be flagged is_published_judgment=True
    alleg_case, _ = upsert_judicial_case(
        seeded_session,
        title="EFCC Probe of Alleged Contract Fraud",
        case_kind="administrative",
        parties_summary="FRN vs Defendant",
        disposition_status="hearing",
        is_published_judgment=True,
        summary="Defendant was arraigned on alleged procurement irregularities.",
        source_name="News Wire",
    )
    assert alleg_case.is_published_judgment is False

    # Actual Supreme Court judgment WITH citation keeps is_published_judgment=True
    sc = seeded_session.exec(select(Institution).where(Institution.slug == "supreme-court-of-nigeria")).first()
    judgment_case, _ = upsert_judicial_case(
        seeded_session,
        suit_number="SC/CV/343/2024",
        title="AG Federation vs AG Abia & 35 Others (LGA Autonomy Judgment)",
        case_kind="constitutional",
        court_institution_id=sc.id if sc else None,
        disposition_status="final_disposition",
        decided_on=date(2024, 7, 11),
        is_published_judgment=True,
        summary="Supreme Court delivered judgment affirming direct local government financial autonomy.",
        source_name="Supreme Court of Nigeria",
    )
    assert judgment_case.is_published_judgment is True

    # State visit MUST NOT be marked binding agreement
    visit, _ = upsert_diplomatic_engagement(
        seeded_session,
        title="Presidential State Visit to France",
        engagement_kind="state_visit",
        partner_country_code="FR",
        engaged_on=date(2025, 11, 28),
        is_binding_agreement=True,
        summary="Bilateral discussions on trade and energy cooperation.",
        source_name="State House Abuja",
    )
    assert visit.is_binding_agreement is False

    # Explicit bilateral agreement keeps is_binding_agreement=True
    treaty, _ = upsert_diplomatic_engagement(
        seeded_session,
        title="Nigeria-Germany Renewable Energy Bilateral Agreement",
        engagement_kind="bilateral_agreement",
        partner_country_code="DE",
        engaged_on=date(2026, 2, 15),
        is_binding_agreement=True,
        summary="Signed binding bilateral energy cooperation agreement.",
        source_name="Federal Ministry of Foreign Affairs",
    )
    assert treaty.is_binding_agreement is True

    seeded_session.commit()
    profiles = diplomatic_country_profiles(seeded_session)
    by_cc = {p["partner_country_code"]: p for p in profiles if p.get("partner_country_code")}
    assert by_cc["FR"]["non_binding_visits_count"] == 1
    assert by_cc["FR"]["binding_agreements_count"] == 0
    assert by_cc["DE"]["binding_agreements_count"] == 1


def test_worldbank_indicators_ingestion_and_comparison(seeded_session: Session):
    def fake_wb(url: str):
        if "NY.GDP.MKTP.CD" in url:
            return [
                {"page": 1, "pages": 1, "total": 2},
                [
                    {"indicator": {"id": "NY.GDP.MKTP.CD", "value": "GDP (current US$)"}, "date": "2024", "value": 252_000_000_000.0},
                    {"indicator": {"id": "NY.GDP.MKTP.CD", "value": "GDP (current US$)"}, "date": "2023", "value": None},
                ],
            ]
        return [{"page": 1, "pages": 1, "total": 0}, []]

    res1 = ingest_worldbank_indicators(
        seeded_session,
        indicator_codes=["NY.GDP.MKTP.CD"],
        per_page=5,
        fetcher=fake_wb,
    )
    assert res1["created"] == 1
    assert res1["skipped_null"] == 1

    res2 = ingest_worldbank_indicators(
        seeded_session,
        indicator_codes=["NY.GDP.MKTP.CD"],
        per_page=5,
        fetcher=fake_wb,
    )
    assert res2["created"] == 0
    assert res2["updated"] == 1

    rows = list(seeded_session.exec(select(RegionalIndicator)))
    assert len(rows) == 1
    comp = regional_indicators_comparison(seeded_session, region_slug="lagos")
    assert len(comp["national_indicators"]) == 1
    assert "coverage_gap_notice" in comp and comp["coverage_gap_notice"]


def test_embeddings_store_and_ask_semantic_augmentation(seeded_session: Session):
    v1 = [1.0, 0.0, 0.0, 0.0]
    v2 = [0.8, 0.6, 0.0, 0.0]
    assert is_unit(v1) and is_unit(v2)
    assert abs(cosine(v1, v2) - 0.8) < 1e-6
    assert cosine(v1, [1.0, 0.0]) == 0.0

    blob = pack(v1)
    assert unpack(blob) == v1

    e1 = upsert_embedding(
        seeded_session,
        text="Lagos-Calabar Coastal Highway PPP",
        vector=v1,
        model="test-embed-v1",
        kind="project",
        entity_id=101,
    )
    e1_dup = upsert_embedding(
        seeded_session,
        text="  lagos-calabar  coastal highway ppp ",
        vector=v1,
        model="test-embed-v1",
        kind="project",
        entity_id=101,
    )
    assert e1.id == e1_dup.id
    upsert_embedding(
        seeded_session,
        text="Abuja Power Metering Order",
        vector=[0.0, 0.0, 1.0, 0.0],
        model="test-embed-v1",
        kind="policy",
        entity_id=202,
    )
    seeded_session.commit()

    hits = semantic_search(
        seeded_session,
        [0.9, 0.1, 0.0, 0.0],
        model="test-embed-v1",
        top_k=2,
        min_score=0.5,
    )
    assert len(hits) == 1
    assert hits[0]["entity_id"] == 101

    res_plain = ask_gov_insights(seeded_session, "Coastal Highway")
    assert "semantic_matches" not in res_plain
    res_sem = ask_gov_insights(
        seeded_session,
        "Coastal Highway",
        query_vector=[0.9, 0.1, 0.0, 0.0],
        embedding_model="test-embed-v1",
    )
    assert len(res_sem["semantic_matches"]) == 1


def test_w3_ui_api_merge_pro_brief_15_and_guardian_17(client, seeded_session: Session):
    src_off = Official(
        slug="sen-dup-src",
        name="Sen Source Tester",
        normalized_name="sen source tester",
        publication_status="verified",
        active=True,
    )
    tgt_off = Official(
        slug="sen-dup-tgt",
        name="Sen Target Tester",
        normalized_name="sen target tester",
        publication_status="verified",
        active=True,
    )
    seeded_session.add(src_off)
    seeded_session.add(tgt_off)
    seeded_session.flush()

    bill, _ = upsert_legislative_bill(
        seeded_session,
        bill_number="SB. 102",
        title="Nigeria Digital Economy & Data Governance Bill 2026",
        chamber="senate",
        sponsor_official_id=src_off.id,
        stage="second_reading",
        last_action_on=date(2026, 4, 15),
        source_name="National Assembly of Nigeria",
    )
    audit, _ = upsert_audit_finding(
        seeded_session,
        title="OAuGF Query on Unretired 2024 Capital Advances",
        oversight_body="oaugf",
        fiscal_year=2024,
        amount_ngn=4_500_000_000.0,
        finding_kind="reported_finding",
        followup_status="awaiting_followup",
        report_date=date(2026, 2, 20),
        source_name="Office of the Auditor-General for the Federation",
    )
    upsert_judicial_case(
        seeded_session,
        suit_number="SC/99/2026",
        title="Public Interest Electoral Review SC/99/2026",
        case_kind="electoral",
        presiding_judge_id=src_off.id,
        disposition_status="judgment_delivered",
        is_published_judgment=True,
        decided_on=date(2026, 3, 5),
        source_name="Supreme Court of Nigeria",
    )
    upsert_diplomatic_engagement(
        seeded_session,
        title="Nigeria-UK Trade & Investment Summit",
        engagement_kind="summit",
        partner_country_code="GB",
        lead_official_id=src_off.id,
        engaged_on=date(2026, 1, 20),
        source_name="Federal Ministry of Foreign Affairs",
    )
    seeded_session.commit()

    # Merge official transfers all 3 Wave 3 FKs cleanly
    merge_res = merge_officials(seeded_session, src_off.id, tgt_off.id)
    assert merge_res["legislative_bills"] == 1
    assert merge_res["judicial_cases"] == 1
    assert merge_res["diplomatic_engagements"] == 1
    assert seeded_session.get(LegislativeBill, bill.id).sponsor_official_id == tgt_off.id
    assert seeded_session.exec(select(JudicialCase)).first().presiding_judge_id == tgt_off.id
    assert seeded_session.exec(select(DiplomaticEngagement)).first().lead_official_id == tgt_off.id
    assert seeded_session.get(AuditFinding, audit.id) is not None

    # Exercise extraction pipeline helper cleanly on empty docs
    extract_stats = extract_specialized_from_documents_and_items(seeded_session, limit=10)
    assert "scanned" in extract_stats

    # Web routes render light-theme cleanly
    for path in ("/legislature", "/diplomacy", "/judiciary", "/regions/lagos", f"/officials/{tgt_off.slug}"):
        resp = client.get(path)
        assert resp.status_code == 200, f"{path} returned {resp.status_code}"
        assert "bg-slate-950" not in resp.text and "dark:" not in resp.text

    # API endpoints
    assert client.get("/api/v1/bills").json()["total"] == 1
    assert client.get("/api/v1/cases?published_only=true").json()["total"] == 1
    assert client.get("/api/v1/audits").json()["total"] == 1
    assert client.get("/api/v1/diplomacy").json()["total"] == 1
    assert client.get("/api/v1/indicators?region_slug=lagos").status_code == 200

    # Pro brief #15 PDF
    assert "legislative-oversight-report" in REPORT_CATALOG
    assert len(REPORT_CATALOG) == 15
    pdf_bytes, gen = generate_report_pdf(seeded_session, "legislative-oversight-report", persist=True)
    assert pdf_bytes.startswith(b"%PDF")
    assert gen.bytes_size > 500

    # Guardian Check #17
    guardian = run_all_checks(seeded_session)
    assert len(guardian["checks"]) == 17
    by_id = {c["id"]: c for c in guardian["checks"]}
    assert by_id["specialized_civic_integrity"]["status"] == "pass"
