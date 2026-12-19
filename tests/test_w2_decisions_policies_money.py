"""Wave 2 integration tests: decisions, policies, World Bank projects, Follow the Money, Pro brief #14, and Guardian #16."""
from __future__ import annotations

from datetime import date

from sqlmodel import Session, select

from app.analytics.finance import contractor_profile_summary, follow_the_money_chain
from app.analytics.intelligence import ask_gov_insights, weekly_governance_changes
from app.curation.public_finance import ingest_budgets_csv, ingest_procurement_csv
from app.curation.worldbank import ingest_worldbank_nigeria_projects
from app.documents.service import upsert_public_document
from app.governance.decisions import (
    extract_decisions_from_documents_and_items,
    record_decision_followup,
    upsert_government_decision,
)
from app.governance.policies import (
    extract_policies_from_documents_and_items,
    regulatory_change_monitor,
    upsert_policy_regulation,
)
from app.guardian.checks import run_all_checks
from app.models import (
    GovernmentDecision,
    GovernmentProject,
    Institution,
    PolicyRegulation,
    ProcurementAward,
    ProjectFinancialItem,
    ProjectOrganizationRole,
)
from app.reports.generator import REPORT_CATALOG, generate_report_pdf


def test_decisions_policies_extraction_and_followup_invariant(seeded_session: Session):
    doc_dec, _, _ = upsert_public_document(
        seeded_session,
        url="https://statehouse.gov.ng/news/fec-approves-lagos-rail",
        title="Federal Executive Council Approved Rail Modernization Package",
        raw_text="The Federal Executive Council approved funds for rail modernization across Lagos and Ogun.",
        published_on=date(2026, 3, 10),
    )
    doc_pol, _, _ = upsert_public_document(
        seeded_session,
        url="https://nerc.gov.ng/orders/disco-tariff-order-2026",
        title="NERC Issues Regulatory Order on DisCo Metering Guidelines",
        raw_text="Nigerian Electricity Regulatory Commission circular updating metering timelines for DisCos and consumers.",
        published_on=date(2026, 3, 12),
    )
    seeded_session.commit()

    dec_stats = extract_decisions_from_documents_and_items(seeded_session, limit=50)
    assert dec_stats["created"] >= 1
    dec_stats_2 = extract_decisions_from_documents_and_items(seeded_session, limit=50)
    assert dec_stats_2["created"] == 0

    pol_stats = extract_policies_from_documents_and_items(seeded_session, limit=50)
    assert pol_stats["created"] >= 1
    pol_stats_2 = extract_policies_from_documents_and_items(seeded_session, limit=50)
    assert pol_stats_2["created"] == 0

    dec = seeded_session.exec(
        select(GovernmentDecision).where(GovernmentDecision.document_id == doc_dec.id)
    ).first()
    assert dec is not None
    assert dec.canonical_uid is not None and dec.canonical_uid.startswith("GI-DEC-")
    assert dec.implementation_status == "announced"

    # Follow-up with no new_status must NOT mutate implementation_status (silence != non-implementation)
    updated_dec = record_decision_followup(
        seeded_session,
        dec.id,
        note="Checked State House archive; no further circular published.",
        source_name="State House Archive",
    )
    assert updated_dec.implementation_status == "announced"

    pol = seeded_session.exec(
        select(PolicyRegulation).where(PolicyRegulation.document_id == doc_pol.id)
    ).first()
    assert pol is not None
    assert pol.canonical_uid is not None and pol.canonical_uid.startswith("GI-POL-")

    mon = regulatory_change_monitor(seeded_session)
    assert mon["total"] >= 1


def test_worldbank_nigeria_projects_ingestion_is_idempotent(seeded_session: Session):
    wb_payload = {
        "total": 1,
        "projects": {
            "P180640": {
                "id": "P180640",
                "project_name": "Rural Access and Agricultural Marketing Project - Scale Up",
                "status": "Active",
                "totalamt": "500,000,000",
                "curr_total_commitment": "500",
                "boardapprovaldate": "2024-12-13T00:00:00Z",
                "closingdate": "12/31/2030 12:00:00 AM",
                "impagency": "Federal Ministry of Agriculture and Rural Development",
                "sector1": {"Name": "Agriculture", "Percent": 100},
                "url": "https://projects.worldbank.org/en/projects-operations/project-detail/P180640",
            }
        },
    }

    res1 = ingest_worldbank_nigeria_projects(
        seeded_session,
        rows=5,
        fetcher=lambda _url: wb_payload,
        fx_rate_usd_to_ngn=1500.0,
    )
    assert res1["fetched"] == 1
    assert res1["created"] == 1
    assert res1["financial_items_created"] == 1

    # Re-run must be idempotent without duplicating financial items or org roles
    res2 = ingest_worldbank_nigeria_projects(
        seeded_session,
        rows=5,
        fetcher=lambda _url: wb_payload,
        fx_rate_usd_to_ngn=1500.0,
    )
    assert res2["created"] == 0
    assert res2["financial_items_created"] == 0

    proj = seeded_session.exec(
        select(GovernmentProject).where(GovernmentProject.title.ilike("%Rural Access%"))
    ).first()
    assert proj is not None
    assert proj.status == "under_implementation"

    fin_items = list(
        seeded_session.exec(select(ProjectFinancialItem).where(ProjectFinancialItem.project_id == proj.id))
    )
    assert len(fin_items) == 1
    assert fin_items[0].stage_kind == "financing_secured"
    assert fin_items[0].currency == "USD"
    assert fin_items[0].amount_original == 500_000_000.0
    assert fin_items[0].verification_status == "verified_documentary"

    roles = list(
        seeded_session.exec(select(ProjectOrganizationRole).where(ProjectOrganizationRole.project_id == proj.id))
    )
    assert any(r.role == "funding_institution" and r.is_binding_contract for r in roles)
    assert any(r.role == "implementing_authority" for r in roles)


def test_follow_the_money_ui_api_pro_brief_and_guardian_16(client, seeded_session: Session):
    proj = GovernmentProject(
        slug="abuja-water-expansion-2026",
        canonical_uid="GI-PRJ-2026-9001",
        title="Abuja Water Supply Expansion Phase 3",
        sector="water",
        fiscal_year=2026,
        status="under_implementation",
        source_name="Federal Ministry of Water Resources",
    )
    seeded_session.add(proj)
    seeded_session.flush()

    ingest_budgets_csv(
        seeded_session,
        "fiscal_year,stage,institution,state,sector,budget_code,title,allocated_ngn,released_ngn,expended_ngn,project_slug\n"
        "2026,approved,Federal Ministry of Works,FCT,water,WR-2026-01,Water Expansion Allocation,50000000000,30000000000,20000000000,abuja-water-expansion-2026\n",
    )
    ingest_procurement_csv(
        seeded_session,
        "reference_code,title,institution,state,contractor_name,contractor_rc_number,amount_ngn,award_date,project_slug,budget_code,currency\n"
        "BPP-2026-W01,Abuja Water Trunk Main Contract,Federal Ministry of Works,FCT,Zenith Civil Engineering Ltd,RC-998877,25000000000,2026-04-01,abuja-water-expansion-2026,WR-2026-01,NGN\n",
    )

    dec, _ = upsert_government_decision(
        seeded_session,
        title="FEC Approval for Abuja Water Supply Expansion",
        decision_kind="fec_approval",
        project_id=proj.id,
        decision_date=date(2026, 3, 20),
        source_name="State House Abuja",
    )
    pol, _ = upsert_policy_regulation(
        seeded_session,
        title="CBN Liquidity Ratio Circular 2026",
        policy_kind="monetary_circular",
        reference_code="BSD/DIR/2026/01",
        status="effective",
        announced_on=date(2026, 3, 22),
        effective_on=date(2026, 4, 1),
        what_changed="Adjusted cash reserve ratio reporting cadence.",
        why_it_matters="Impacts commercial bank liquidity planning.",
        who_is_affected="Deposit money banks in Nigeria.",
        source_name="Central Bank of Nigeria",
    )
    seeded_session.commit()

    chain = follow_the_money_chain(seeded_session, fiscal_year=2026)
    assert chain["stages"]["budgets"]["approved"] == 50_000_000_000.0
    assert chain["stages"]["procurement"]["total_awarded_ngn"] == 25_000_000_000.0
    assert len(chain["linked_chains"]) >= 1

    award = seeded_session.exec(
        select(ProcurementAward).where(ProcurementAward.reference_code == "BPP-2026-W01")
    ).first()
    assert award is not None and award.contractor_institution_id is not None
    contractor = seeded_session.get(Institution, award.contractor_institution_id)
    assert contractor is not None

    csum = contractor_profile_summary(seeded_session, contractor.id)
    assert csum["awards_count"] == 1
    assert csum["total_awarded_ngn"] == 25_000_000_000.0

    # Web routes render light-theme cleanly
    for path in (
        "/decisions",
        f"/decisions/{dec.slug}",
        "/policies",
        f"/policies/{pol.slug}",
        "/finance",
        f"/institutions/{contractor.slug}",
    ):
        resp = client.get(path)
        assert resp.status_code == 200, f"{path} returned {resp.status_code}"
        assert "bg-slate-950" not in resp.text and "dark:" not in resp.text

    # API routes
    assert client.get("/api/v1/decisions").json()["total"] >= 1
    assert client.get(f"/api/v1/decisions/{dec.slug}").status_code == 200
    assert client.get("/api/v1/policies").json()["total"] >= 1
    assert client.get(f"/api/v1/policies/{pol.slug}").status_code == 200
    ftm_api = client.get("/api/v1/finance/follow-the-money?fiscal_year=2026")
    assert ftm_api.status_code == 200
    assert ftm_api.json()["stages"]["budgets"]["approved"] == 50_000_000_000.0

    # Intelligence & Ask integration
    changes = weekly_governance_changes(seeded_session)
    assert len(changes.get("recent_decisions", [])) >= 1 or len(changes.get("recent_policies", [])) >= 1
    ask_res = ask_gov_insights(seeded_session, "CBN Liquidity Ratio")
    assert any("Liquidity Ratio" in str(f) for f in ask_res.get("facts", []))

    # Pro brief #14 PDF generation
    assert "decisions-governance-monitor" in REPORT_CATALOG
    assert len(REPORT_CATALOG) == 14
    pdf_bytes, gen = generate_report_pdf(seeded_session, "decisions-governance-monitor", persist=True)
    assert pdf_bytes.startswith(b"%PDF")
    assert gen.bytes_size > 500

    # Guardian Check #16
    guardian = run_all_checks(seeded_session)
    by_id = {c["id"]: c for c in guardian["checks"]}
    assert "decisions_policies_and_money_integrity" in by_id
    assert by_id["decisions_policies_and_money_integrity"]["status"] == "pass"
