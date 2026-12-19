"""Tests for Wave 2 Slice B: CSV linkage, follow-the-money analytics, contractor profiles, and decision merges."""
from __future__ import annotations

from datetime import date

import pytest
from sqlmodel import Session, select

from app.analytics.finance import contractor_profile_summary, follow_the_money_chain
from app.curation.public_finance import ingest_budgets_csv, ingest_procurement_csv
from app.models import (
    AdminRegion,
    BudgetAllocation,
    Country,
    GovernmentDecision,
    GovernmentProject,
    Institution,
    Official,
    ProcurementAward,
    ProjectFinancialItem,
    ProjectOrganizationRole,
    utcnow,
)
from app.people.merge import merge_officials


def _ensure_country(session: Session) -> None:
    if session.get(Country, "NG") is None:
        session.add(Country(code="NG", name="Nigeria"))
        session.flush()


def test_ingest_budgets_and_procurement_csv_linkage_and_fx(session: Session) -> None:
    _ensure_country(session)
    state = AdminRegion(slug="lagos", name="Lagos", kind="state", country_code="NG")
    session.add(state)
    session.flush()

    proj = GovernmentProject(
        slug="coastal-highway-phase-1",
        title="Coastal Highway Phase 1",
        sector="transport",
        region_id=state.id,
        fiscal_year=2025,
        budgeted_ngn=5_000_000_000.0,
        status="in_progress",
        source_name="Tracka",
    )
    existing_company = Institution(
        slug="julius-berger-nigeria-plc",
        name="Julius Berger Nigeria Plc",
        normalized_name="julius berger nigeria plc",
        kind="company",
        registration_number="RC-6852",
        country_code="NG",
    )
    session.add_all([proj, existing_company])
    session.commit()

    budgets_csv = (
        "fiscal_year,stage,institution,state,sector,budget_code,project_slug,title,allocated_ngn,released_ngn,expended_ngn,source_name,source_url\n"
        "2025,proposed,Federal Ministry of Works,Lagos,transport,FMW-2025-01,coastal-highway-phase-1,Coastal Highway Proposed,NGN 4B,0,0,Budget Office,https://budget.gov.ng/p\n"
        "2025,,Federal Ministry of Works,Lagos,transport,FMW-2025-01,coastal-highway-phase-1,Coastal Highway Approved,NGN 5B,NGN 2B,NGN 1.5B,Budget Office,https://budget.gov.ng/a\n"
        "2025,revised,Federal Ministry of Works,Lagos,transport,FMW-2025-01,coastal-highway-phase-1,Coastal Highway Revised,NGN 5.5B,NGN 2.5B,NGN 2B,Budget Office,https://budget.gov.ng/r\n"
        "2025,bad_stage,Federal Ministry of Works,Lagos,transport,FMW-2025-99,coastal-highway-phase-1,Invalid Stage Row,NGN 100M,0,0,Budget Office,https://budget.gov.ng/bad\n"
    )
    b_stats = ingest_budgets_csv(session, budgets_csv)
    assert b_stats["created"] == 3
    assert b_stats["skipped"] == 1
    assert len(b_stats["errors"]) == 1

    allocs = list(
        session.exec(
            select(BudgetAllocation).where(BudgetAllocation.budget_code == "FMW-2025-01")
        )
    )
    assert {a.stage for a in allocs} == {"proposed", "approved", "revised"}
    assert all(a.project_id == proj.id for a in allocs)
    revised_alloc = next(a for a in allocs if a.stage == "revised")

    # Re-ingest is idempotent
    b_stats_2 = ingest_budgets_csv(session, budgets_csv)
    assert b_stats_2["created"] == 0
    assert b_stats_2["updated"] == 3

    procurement_csv = (
        "reference_code,title,institution,state,contractor_name,contractor_rc_number,project_slug,budget_code,currency,fx_rate_to_ngn,amount_ngn,amount,award_date,source_name,source_url\n"
        "PROC-001,Coastal Road Lot A,Federal Ministry of Works,Lagos,JB Nigeria Ltd,RC-6852,coastal-highway-phase-1,FMW-2025-01,NGN,,NGN 2B,,2025-03-10,BPP,https://bpp.gov.ng/1\n"
        "PROC-002,Coastal Bridge Consulting,Federal Ministry of Works,Lagos,Global Infra Partners,RC-998877,coastal-highway-phase-1,FMW-2025-01,USD,1500,,1000000,2025-04-01,BPP,https://bpp.gov.ng/2\n"
    )
    p_stats = ingest_procurement_csv(session, procurement_csv)
    assert p_stats["created"] == 2

    award_1 = session.exec(
        select(ProcurementAward).where(ProcurementAward.reference_code == "PROC-001")
    ).one()
    # Matched existing company by RC-6852 despite slightly different name
    assert award_1.contractor_institution_id == existing_company.id
    assert award_1.project_id == proj.id
    assert award_1.budget_allocation_id == revised_alloc.id
    assert award_1.currency == "NGN"
    assert award_1.amount_ngn == pytest.approx(2_000_000_000.0)

    award_2 = session.exec(
        select(ProcurementAward).where(ProcurementAward.reference_code == "PROC-002")
    ).one()
    assert award_2.contractor_institution_id is not None
    created_company = session.get(Institution, award_2.contractor_institution_id)
    assert created_company is not None
    assert created_company.kind == "company"
    assert created_company.registration_number == "RC-998877"
    assert award_2.currency == "USD"
    assert award_2.fx_rate_to_ngn == pytest.approx(1500.0)
    assert award_2.amount_ngn == pytest.approx(1_500_000_000.0)


def test_follow_the_money_chain_and_contractor_profile(session: Session) -> None:
    _ensure_country(session)
    state = AdminRegion(slug="rivers", name="Rivers", kind="state", country_code="NG")
    session.add(state)
    session.flush()

    mda = Institution(
        slug="ministry-of-power",
        name="Federal Ministry of Power",
        normalized_name="federal ministry of power",
        kind="ministry",
        region_id=state.id,
        country_code="NG",
    )
    contractor = Institution(
        slug="acme-power-ltd",
        name="Acme Power Ltd",
        normalized_name="acme power ltd",
        kind="company",
        registration_number="RC-554433",
        country_code="NG",
    )
    session.add_all([mda, contractor])
    session.flush()

    parent_proj = GovernmentProject(
        slug="national-grid-upgrade",
        title="National Grid Upgrade",
        sector="power",
        institution_id=mda.id,
        region_id=state.id,
        fiscal_year=2025,
        status="in_progress",
        counts_toward_totals=True,
        source_name="FMP",
        source_url="https://power.gov.ng/grid",
    )
    child_proj = GovernmentProject(
        slug="national-grid-substation-lot",
        title="National Grid Substation Lot",
        sector="power",
        institution_id=mda.id,
        region_id=state.id,
        fiscal_year=2025,
        status="completed",
        counts_toward_totals=False,
        source_name="FMP",
    )
    orphan_proj = GovernmentProject(
        slug="unlinked-solar-study",
        title="Unlinked Solar Study",
        sector="power",
        institution_id=mda.id,
        region_id=state.id,
        fiscal_year=2025,
        status="announced",
        counts_toward_totals=True,
        source_name="FMP",
    )
    session.add_all([parent_proj, child_proj, orphan_proj])
    session.flush()
    child_proj.parent_project_id = parent_proj.id
    session.add(child_proj)

    session.add_all(
        [
            ProjectFinancialItem(
                project_id=parent_proj.id,
                stage_kind="financing_secured",
                amount_original=3_000_000_000.0,
                currency="NGN",
                amount_ngn_equivalent=3_000_000_000.0,
                is_current=True,
                source_name="FMP",
            ),
            ProjectFinancialItem(
                project_id=parent_proj.id,
                stage_kind="released_disbursed",
                amount_original=1_200_000_000.0,
                currency="NGN",
                amount_ngn_equivalent=1_200_000_000.0,
                is_current=True,
                source_name="FMP",
            ),
            ProjectFinancialItem(
                project_id=parent_proj.id,
                stage_kind="confirmed_expenditure",
                amount_original=900_000_000.0,
                currency="NGN",
                amount_ngn_equivalent=900_000_000.0,
                is_current=True,
                source_name="FMP",
            ),
            # Child item must NOT be double-counted when counts_toward_totals=False
            ProjectFinancialItem(
                project_id=child_proj.id,
                stage_kind="financing_secured",
                amount_original=500_000_000.0,
                currency="NGN",
                amount_ngn_equivalent=500_000_000.0,
                is_current=True,
                source_name="FMP",
            ),
        ]
    )

    b_prop = BudgetAllocation(
        fiscal_year=2025,
        stage="proposed",
        institution_id=mda.id,
        region_id=state.id,
        project_id=parent_proj.id,
        budget_code="PWR-01",
        title="Grid Proposed",
        allocated_ngn=3_500_000_000.0,
        source_name="Budget Office",
    )
    b_app = BudgetAllocation(
        fiscal_year=2025,
        stage="approved",
        institution_id=mda.id,
        region_id=state.id,
        project_id=parent_proj.id,
        budget_code="PWR-01",
        title="Grid Approved",
        allocated_ngn=3_000_000_000.0,
        released_ngn=1_500_000_000.0,
        expended_ngn=1_000_000_000.0,
        source_name="Budget Office",
    )
    b_orphan = BudgetAllocation(
        fiscal_year=2025,
        stage="revised",
        institution_id=mda.id,
        region_id=state.id,
        budget_code="PWR-ORPHAN",
        title="Unlinked Overhead",
        allocated_ngn=200_000_000.0,
        source_name="Budget Office",
    )
    session.add_all([b_prop, b_app, b_orphan])
    session.flush()

    # 3 awards matching Acme Power Ltd via 3 different mechanisms (id, rc, normalized_name)
    a_linked = ProcurementAward(
        reference_code="PWR-A1",
        title="Transformer Supply",
        institution_id=mda.id,
        contractor_institution_id=contractor.id,
        budget_allocation_id=b_app.id,
        project_id=parent_proj.id,
        region_id=state.id,
        contractor_name="Acme Power Ltd",
        amount_ngn=1_000_000_000.0,
        award_date=date(2025, 2, 1),
        source_name="BPP",
    )
    a_by_rc = ProcurementAward(
        reference_code="PWR-A2",
        title="Substation Switchgear",
        institution_id=mda.id,
        project_id=child_proj.id,
        region_id=state.id,
        contractor_name="Acme Power Nigeria Limited",
        contractor_rc_number="RC-554433",
        amount_ngn=400_000_000.0,
        award_date=date(2025, 3, 1),
        source_name="BPP",
    )
    a_unlinked_by_name = ProcurementAward(
        reference_code="PWR-A3",
        title="Emergency Cable Spares",
        institution_id=mda.id,
        region_id=state.id,
        contractor_name="ACME POWER LTD",
        amount_ngn=100_000_000.0,
        award_date=date(2025, 4, 1),
        source_name="BPP",
    )
    session.add_all([a_linked, a_by_rc, a_unlinked_by_name])
    session.flush()

    session.add_all(
        [
            ProjectOrganizationRole(
                project_id=parent_proj.id,
                institution_id=contractor.id,
                role="epc_contractor",
                is_binding_contract=True,
                source_name="FMP",
            ),
            ProjectOrganizationRole(
                project_id=orphan_proj.id,
                institution_id=contractor.id,
                role="mou_partner",
                is_binding_contract=False,
                source_name="FMP",
            ),
        ]
    )
    session.commit()

    chain = follow_the_money_chain(session, fiscal_year=2025, region_slug="rivers")
    assert chain["stages"]["budgets"]["proposed"] == pytest.approx(3_500_000_000.0)
    assert chain["stages"]["budgets"]["approved"] == pytest.approx(3_000_000_000.0)
    assert chain["stages"]["budgets"]["revised"] == pytest.approx(200_000_000.0)
    assert chain["stages"]["budgets"]["released_ngn"] == pytest.approx(1_500_000_000.0)
    assert chain["stages"]["budgets"]["expended_ngn"] == pytest.approx(1_000_000_000.0)

    assert chain["stages"]["procurement"]["total_awarded_ngn"] == pytest.approx(1_500_000_000.0)
    assert chain["stages"]["procurement"]["linked_count"] == 2
    assert chain["stages"]["procurement"]["unlinked_count"] == 1

    # Child project financing_secured (500M) must NOT be added to parent's 3B
    assert chain["stages"]["projects"]["financing_secured"] == pytest.approx(3_000_000_000.0)
    assert chain["stages"]["projects"]["released_disbursed"] == pytest.approx(1_200_000_000.0)
    assert chain["stages"]["projects"]["confirmed_expenditure"] == pytest.approx(900_000_000.0)

    assert chain["orphan_counts"]["unlinked_budgets"] == 1
    assert chain["orphan_counts"]["unlinked_awards"] == 1
    assert chain["orphan_counts"]["projects_without_awards"] == 1
    assert any(c["project_slug"] == "national-grid-upgrade" for c in chain["linked_chains"])
    assert len(chain["citations"]) >= 1
    assert len(chain["limitations"]) >= 1

    profile = contractor_profile_summary(session, contractor.id)
    assert profile["awards_count"] == 3
    assert profile["total_awarded_ngn"] == pytest.approx(1_500_000_000.0)
    assert len(profile["awards"]) == 3
    assert profile["awards"][0]["client_mda_name"] == "Federal Ministry of Power"
    assert len(profile["client_mdas"]) == 1
    assert profile["client_mdas"][0]["awards_count"] == 3
    assert profile["binding_contracts_count"] == 1
    assert profile["non_binding_mou_count"] == 1
    assert profile["delivery_breakdown"]["in_progress"] == 1
    assert profile["delivery_breakdown"]["completed"] == 1
    assert profile["delivery_breakdown"]["announced"] == 1


def test_merge_officials_transfers_government_decisions(session: Session) -> None:
    _ensure_country(session)
    src = Official(slug="src-official", name="Src Official", normalized_name="src official")
    tgt = Official(slug="tgt-official", name="Tgt Official", normalized_name="tgt official")
    session.add_all([src, tgt])
    session.flush()

    now = utcnow()
    dec = GovernmentDecision(
        slug="fec-approval-grid-2025",
        title="FEC Approval for National Grid",
        official_id=src.id,
        source_name="State House",
        created_at=now,
        updated_at=now,
    )
    session.add(dec)
    session.commit()

    summary = merge_officials(session, src.id, tgt.id)
    assert summary["government_decisions"] == 1
    session.refresh(dec)
    assert dec.official_id == tgt.id
