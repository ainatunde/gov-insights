"""Comprehensive PC-1 tests for the canonical project registry, financial ledger, lifecycle, and attribution."""
from __future__ import annotations

import json
from datetime import date

import pytest
from rapidfuzz import fuzz
from sqlmodel import Session, select

from app.models import (
    AdminRegion,
    Country,
    ElectionResult,
    GovernmentProject,
    Institution,
    Official,
    Position,
    ProcurementAward,
    ProjectOfficialAttribution,
    ProjectStatusEvent,
)
from app.people.merge import merge_officials
from app.projects.registry import (
    _fuzzy_title_key,
    aggregate_financials_deduplicated,
    attribute_official,
    attribute_organization,
    link_projects,
    project_financial_breakdown,
    record_financial_item,
    record_status_event,
    resolve_or_create_project,
)


def _ensure_country_and_region(session: Session, slug: str = "lagos", name: str = "Lagos") -> AdminRegion:
    country = session.get(Country, "NG")
    if country is None:
        country = Country(code="NG", name="Nigeria")
        session.add(country)
        session.flush()
    region = session.exec(select(AdminRegion).where(AdminRegion.slug == slug)).first()
    if region is None:
        region = AdminRegion(slug=slug, name=name, kind="state", country_code="NG")
        session.add(region)
        session.flush()
    return region


def test_canonical_uid_and_phase_guarded_dedup(session: Session) -> None:
    region = _ensure_country_and_region(session)
    assert region.id is not None

    # 1. Canonical UID prefixes across commitment kinds
    prj_1, created_prj_1 = resolve_or_create_project(
        session,
        title="Lagos-Calabar Coastal Highway",
        aliases=["Coastal Highway Project"],
        commitment_kind="infrastructure",
        sector="transport",
        region_id=region.id,
        fiscal_year=2024,
        source_name="Federal Ministry of Works",
    )
    mou_1, created_mou_1 = resolve_or_create_project(
        session,
        title="Nigeria-Morocco Renewable Hydrogen Corridor MOU",
        commitment_kind="mou",
        sector="energy_power",
        region_id=region.id,
        fiscal_year=2024,
        source_name="State House",
    )
    inv_1, created_inv_1 = resolve_or_create_project(
        session,
        title="Lekki Deepwater Port Industrial FDI Expansion",
        commitment_kind="fdi_commitment",
        sector="industrial",
        region_id=region.id,
        fiscal_year=2024,
        source_name="NIPC",
    )
    assert created_prj_1 is True
    assert created_mou_1 is True
    assert created_inv_1 is True
    assert prj_1.canonical_uid == "GI-PRJ-2024-0001"
    assert mou_1.canonical_uid == "GI-MOU-2024-0001"
    assert inv_1.canonical_uid == "GI-INV-2024-0001"

    # 2. Exact alias match resolves to existing record without creating a duplicate
    alias_hit, created_alias_hit = resolve_or_create_project(
        session,
        title="Coastal Highway Project",
        aliases=["Lagos Calabar Superhighway"],
        commitment_kind="infrastructure",
        sector="transport",
        region_id=region.id,
        fiscal_year=2024,
        source_name="Channels TV",
    )
    assert created_alias_hit is False
    assert alias_hit.id == prj_1.id
    assert alias_hit.canonical_uid == "GI-PRJ-2024-0001"
    assert "Lagos Calabar Superhighway" in json.loads(alias_hit.aliases_json)

    # 3. Near-duplicate in same region + sector (>= 88 token_sort_ratio) resolves to existing project
    base_title = "Abuja-Kaduna-Zaria-Kano Dual Carriageway Rehabilitation"
    near_dup_title = "Abuja Kaduna Zaria Kano Dual Carriageway Rehabilitation Project"
    assert fuzz.token_sort_ratio(_fuzzy_title_key(base_title), _fuzzy_title_key(near_dup_title)) >= 88

    road_orig, created_road_orig = resolve_or_create_project(
        session,
        title=base_title,
        commitment_kind="infrastructure",
        sector="transport",
        region_id=region.id,
        fiscal_year=2025,
        source_name="BPP",
    )
    assert created_road_orig is True
    assert road_orig.canonical_uid == "GI-PRJ-2025-0001"

    road_dup, created_road_dup = resolve_or_create_project(
        session,
        title=near_dup_title,
        commitment_kind="infrastructure",
        sector="transport",
        region_id=region.id,
        fiscal_year=2025,
        source_name="Premium Times",
    )
    assert created_road_dup is False
    assert road_dup.id == road_orig.id

    # 4. Phase 1 vs Phase 2 remain DISTINCT projects even in same region + sector with high title overlap
    phase_1_title = "Lagos-Ibadan Expressway Rehabilitation Phase 1"
    phase_2_title = "Lagos-Ibadan Expressway Rehabilitation Phase 2"
    assert fuzz.token_sort_ratio(_fuzzy_title_key(phase_1_title), _fuzzy_title_key(phase_2_title)) >= 88

    phase_1, created_p1 = resolve_or_create_project(
        session,
        title=phase_1_title,
        commitment_kind="infrastructure",
        sector="transport",
        region_id=region.id,
        fiscal_year=2025,
        source_name="FMW",
    )
    phase_2, created_p2 = resolve_or_create_project(
        session,
        title=phase_2_title,
        commitment_kind="infrastructure",
        sector="transport",
        region_id=region.id,
        fiscal_year=2025,
        source_name="FMW",
    )
    assert created_p1 is True
    assert created_p2 is True
    assert phase_1.id != phase_2.id
    assert phase_1.canonical_uid == "GI-PRJ-2025-0002"
    assert phase_2.canonical_uid == "GI-PRJ-2025-0003"
    assert len(list(session.exec(select(GovernmentProject)))) == 6


def test_project_relations_and_anti_double_counting(session: Session) -> None:
    region = _ensure_country_and_region(session)

    parent, _ = resolve_or_create_project(
        session,
        title="National Rail Modernization Masterplan",
        sector="transport",
        region_id=region.id,
        fiscal_year=2025,
        source_name="Federal Ministry of Transportation",
    )
    child, _ = resolve_or_create_project(
        session,
        title="Kano-Maradi Rail Spur Segment",
        sector="transport",
        region_id=region.id,
        fiscal_year=2025,
        source_name="Federal Ministry of Transportation",
    )
    legacy_proj, _ = resolve_or_create_project(
        session,
        title="2018 Legacy Port Concession Framework",
        sector="transport",
        region_id=region.id,
        fiscal_year=2018,
        source_name="NPA",
    )
    replacement_proj, _ = resolve_or_create_project(
        session,
        title="2025 Updated Port Concession Framework",
        sector="transport",
        region_id=region.id,
        fiscal_year=2025,
        source_name="NPA",
    )
    source_mou, _ = resolve_or_create_project(
        session,
        title="Ajaokuta-Kaduna Gas Pipeline Preliminary MOU",
        commitment_kind="mou",
        sector="energy_power",
        region_id=region.id,
        fiscal_year=2022,
        source_name="NNPCL",
    )
    converted_proj, _ = resolve_or_create_project(
        session,
        title="Ajaokuta-Kaduna Gas Pipeline EPC Project",
        commitment_kind="infrastructure",
        sector="energy_power",
        region_id=region.id,
        fiscal_year=2025,
        source_name="NNPCL",
    )

    assert parent.id is not None and child.id is not None
    assert legacy_proj.id is not None and replacement_proj.id is not None
    assert source_mou.id is not None and converted_proj.id is not None

    # Link relations & assert anti-double-counting flags
    rel_parent = link_projects(session, parent.id, child.id, "parent_of")
    rel_supersedes = link_projects(session, replacement_proj.id, legacy_proj.id, "supersedes")
    rel_converted = link_projects(session, source_mou.id, converted_proj.id, "converted_to_project")
    session.refresh(child)
    session.refresh(legacy_proj)
    session.refresh(source_mou)

    assert rel_parent.relation_kind == "parent_of"
    assert child.parent_project_id == parent.id
    assert child.counts_toward_totals is False

    assert rel_supersedes.relation_kind == "supersedes"
    assert legacy_proj.counts_toward_totals is False

    assert rel_converted.relation_kind == "converted_to_project"
    assert source_mou.counts_toward_totals is False

    assert parent.counts_toward_totals is True
    assert replacement_proj.counts_toward_totals is True
    assert converted_proj.counts_toward_totals is True

    # Record financial items on parent, child, legacy, replacement, MOU, and converted project
    record_financial_item(
        session,
        parent.id,
        stage_kind="estimated_cost",
        amount_original=500_000_000_000.0,
        currency="NGN",
        source_name="Budget Office",
    )
    record_financial_item(
        session,
        child.id,
        stage_kind="estimated_cost",
        amount_original=180_000_000_000.0,
        currency="NGN",
        source_name="Budget Office",
    )
    record_financial_item(
        session,
        legacy_proj.id,
        stage_kind="estimated_cost",
        amount_original=90_000_000_000.0,
        currency="NGN",
        source_name="NPA",
    )
    record_financial_item(
        session,
        replacement_proj.id,
        stage_kind="estimated_cost",
        amount_original=120_000_000_000.0,
        currency="NGN",
        source_name="NPA",
    )
    record_financial_item(
        session,
        source_mou.id,
        stage_kind="announced_investment",
        amount_original=1_000_000_000.0,
        currency="USD",
        fx_rate_to_ngn=1500.0,
        source_name="NNPCL",
    )
    record_financial_item(
        session,
        converted_proj.id,
        stage_kind="contract_award",
        amount_original=350_000_000_000.0,
        currency="NGN",
        source_name="BPP",
    )

    agg = aggregate_financials_deduplicated(
        session,
        [parent, child, legacy_proj, replacement_proj, source_mou, converted_proj],
    )
    assert agg["included_projects"] == 3
    assert agg["excluded_projects"] == 3
    # Only parent (500B) + replacement_proj (120B), excluding child (180B) & legacy (90B)
    assert agg["by_stage"]["estimated_cost"] == pytest.approx(620_000_000_000.0)
    # Converted MOU's announced_investment must not be counted
    assert agg["by_stage"]["announced_investment"] == pytest.approx(0.0)
    assert agg["by_stage"]["contract_award"] == pytest.approx(350_000_000_000.0)


def test_multicurrency_financial_ledger_and_stage_separation(session: Session) -> None:
    proj, _ = resolve_or_create_project(
        session,
        title="Mambilla Hydropower Investment Programme",
        commitment_kind="energy_power",
        sector="energy_power",
        fiscal_year=2025,
        source_name="Ministry of Power",
    )
    assert proj.id is not None

    # Initial USD $2B announced_investment at FX 1500 -> NGN 3,000,000,000,000
    initial_ann = record_financial_item(
        session,
        proj.id,
        stage_kind="announced_investment",
        amount_original=2_000_000_000.0,
        currency="USD",
        fx_rate_to_ngn=1500.0,
        valuation_date=date(2025, 1, 15),
        fiscal_year=2025,
        source_name="Ministry of Power",
    )
    assert initial_ann.amount_ngn_equivalent == pytest.approx(3_000_000_000_000.0)
    assert initial_ann.is_current is True
    assert initial_ann.superseded_by_id is None

    # Revised USD $2.4B announced_investment supersedes initial item
    revised_ann = record_financial_item(
        session,
        proj.id,
        stage_kind="announced_investment",
        amount_original=2_400_000_000.0,
        currency="USD",
        fx_rate_to_ngn=1500.0,
        valuation_date=date(2025, 3, 1),
        fiscal_year=2025,
        source_name="Ministry of Finance",
    )
    session.refresh(initial_ann)
    assert initial_ann.is_current is False
    assert initial_ann.superseded_by_id == revised_ann.id
    assert revised_ann.is_current is True
    assert revised_ann.amount_ngn_equivalent == pytest.approx(3_600_000_000_000.0)

    # Financing secured ($500M) and confirmed expenditure (NGN 45B) are strictly separate stages
    secured = record_financial_item(
        session,
        proj.id,
        stage_kind="financing_secured",
        amount_original=500_000_000.0,
        currency="USD",
        fx_rate_to_ngn=1500.0,
        valuation_date=date(2025, 4, 1),
        fiscal_year=2025,
        source_name="AfDB",
    )
    expenditure = record_financial_item(
        session,
        proj.id,
        stage_kind="confirmed_expenditure",
        amount_original=45_000_000_000.0,
        currency="NGN",
        valuation_date=date(2025, 5, 1),
        fiscal_year=2025,
        verification_status="verified_documentary",
        source_name="Office of the Auditor-General",
    )

    breakdown = project_financial_breakdown(session, proj.id)
    current = breakdown["current_by_stage"]
    assert current["announced_investment"] is not None
    assert current["announced_investment"]["id"] == revised_ann.id
    assert current["announced_investment"]["amount_ngn_equivalent"] == pytest.approx(3_600_000_000_000.0)

    assert current["financing_secured"] is not None
    assert current["financing_secured"]["id"] == secured.id
    assert current["financing_secured"]["amount_original"] == pytest.approx(500_000_000.0)
    assert current["financing_secured"]["amount_ngn_equivalent"] == pytest.approx(750_000_000_000.0)

    assert current["confirmed_expenditure"] is not None
    assert current["confirmed_expenditure"]["id"] == expenditure.id
    assert current["confirmed_expenditure"]["amount_ngn_equivalent"] == pytest.approx(45_000_000_000.0)

    # Unrecorded stages remain None and 4 total ledger revisions are preserved
    assert current["contract_award"] is None
    assert len(breakdown["revisions"]) == 4
    assert breakdown["currency_totals_ngn"]["USD"] == pytest.approx(4_350_000_000_000.0)
    assert breakdown["currency_totals_ngn"]["NGN"] == pytest.approx(45_000_000_000.0)


def test_21_state_lifecycle_and_syndication_non_corroboration(session: Session) -> None:
    # 1. Cancelled -> completed/operational blocked unless force=True
    cancelled_proj, _ = resolve_or_create_project(
        session,
        title="Cancelled Rail Electrification Spur",
        sector="transport",
        status="cancelled",
        source_name="Ministry of Transportation",
    )
    assert cancelled_proj.id is not None

    with pytest.raises(ValueError, match="Invalid project status transition"):
        record_status_event(
            session,
            cancelled_proj.id,
            to_status="completed",
            title="Claimed sudden completion",
            source_name="Press Release",
        )
    with pytest.raises(ValueError, match="Invalid project status transition"):
        record_status_event(
            session,
            cancelled_proj.id,
            to_status="operational",
            title="Claimed sudden operation",
            source_name="Press Release",
        )

    forced_ev = record_status_event(
        session,
        cancelled_proj.id,
        to_status="operational",
        title="Administrative audit confirmed active operation",
        source_name="Bureau of Public Procurement",
        force=True,
    )
    assert forced_ev.to_status == "operational"
    session.refresh(cancelled_proj)
    assert cancelled_proj.status == "operational"

    # 2. mou_expired -> completed/operational also blocked unless force=True
    expired_mou, _ = resolve_or_create_project(
        session,
        title="Expired Solar Assembly MOU",
        commitment_kind="mou",
        sector="energy_power",
        status="mou_expired",
        source_name="Ministry of Power",
    )
    assert expired_mou.id is not None

    with pytest.raises(ValueError, match="Invalid project status transition"):
        record_status_event(
            session,
            expired_mou.id,
            to_status="completed",
            title="Cannot jump directly to completed",
            source_name="Press Statement",
        )

    # 3. Syndicated wire reports sharing wire:nan do NOT grant independently_corroborated
    wire_proj, _ = resolve_or_create_project(
        session,
        title="Port Harcourt Refinery Rehabilitation",
        sector="energy_power",
        status="under_implementation",
        source_name="NNPCL",
    )
    assert wire_proj.id is not None

    ev_nan_1 = record_status_event(
        session,
        wire_proj.id,
        to_status="commissioned",
        title="NAN wire report on commissioning",
        source_name="News Agency of Nigeria",
        source_url="https://nannews.ng/2025/refinery-commissioned",
        excerpt="The Federal Government today commissioned the rehabilitated refinery facility in Port Harcourt.",
        verification_status="official_claim",
    )
    assert ev_nan_1.reporting_origin_key == "wire:nan"

    ev_nan_2 = record_status_event(
        session,
        wire_proj.id,
        to_status="commissioned",
        title="Syndicated NAN reprint claiming corroboration",
        source_name="NAN",
        source_url="https://guardian.ng/news/nan-refinery-commissioned",
        excerpt="An independent check at the Port Harcourt complex confirmed turbine startup.",
        verification_status="independently_corroborated",
    )
    assert ev_nan_2.reporting_origin_key == "wire:nan"
    assert ev_nan_2.verification_status == "official_claim"

    # 4. Two distinct outlets republishing an identical press-release excerpt do NOT grant independently_corroborated
    shared_press_release = (
        "The Honourable Minister formally commissioned the newly completed regional power substation "
        "serving over four hundred thousand households across the industrial corridor today."
    )
    press_proj, _ = resolve_or_create_project(
        session,
        title="Kano Industrial Power Substation",
        sector="energy_power",
        status="under_implementation",
        source_name="Ministry of Power",
    )
    assert press_proj.id is not None

    record_status_event(
        session,
        press_proj.id,
        to_status="commissioned",
        title="Daily Trust carries official press release",
        source_name="Daily Trust",
        source_url="https://dailytrust.com/kano-substation-commissioned",
        excerpt=shared_press_release,
        verification_status="official_claim",
    )
    reprint_ev = record_status_event(
        session,
        press_proj.id,
        to_status="commissioned",
        title="Vanguard reprints identical press release",
        source_name="Vanguard",
        source_url="https://www.vanguardngr.com/2025/kano-substation-commissioned",
        excerpt=shared_press_release,
        verification_status="independently_corroborated",
    )
    assert reprint_ev.reporting_origin_key == "domain:vanguardngr.com"
    assert reprint_ev.verification_status == "unverified"

    # 5. Genuinely independent origins (premiumtimesng.com vs channelstv.com) with distinct excerpts DO corroborate
    indep_proj, _ = resolve_or_create_project(
        session,
        title="Second Niger Bridge Toll Plaza & Access Link",
        sector="transport",
        status="completed",
        source_name="Federal Ministry of Works",
    )
    assert indep_proj.id is not None

    ev_pt = record_status_event(
        session,
        indep_proj.id,
        to_status="operational",
        title="Premium Times field verification of traffic flow",
        source_name="Premium Times",
        source_url="https://www.premiumtimesng.com/news/second-niger-bridge-open",
        excerpt=(
            "Reporters visiting Asaba and Onitsha observed uninterrupted commercial and passenger vehicle "
            "crossings along all six lanes of the newly opened bridge corridor."
        ),
        verification_status="official_claim",
    )
    ev_channels = record_status_event(
        session,
        indep_proj.id,
        to_status="operational",
        title="Channels TV live broadcast from bridge access link",
        source_name="Channels Television",
        source_url="https://www.channelstv.com/2025/second-niger-bridge-operational",
        excerpt=(
            "Channels TV correspondent reports full 24-hour vehicular operations with automated tolling booths "
            "and highway patrol units active on both approaches."
        ),
        verification_status="independently_corroborated",
    )
    assert ev_pt.reporting_origin_key == "domain:premiumtimesng.com"
    assert ev_channels.reporting_origin_key == "domain:channelstv.com"
    assert ev_channels.verification_status == "independently_corroborated"
    persisted = session.exec(
        select(ProjectStatusEvent).where(ProjectStatusEvent.id == ev_channels.id)
    ).one()
    assert persisted.verification_status == "independently_corroborated"


def test_permanent_official_org_attribution_and_merge(session: Session) -> None:
    region = _ensure_country_and_region(session)

    ministry = Institution(
        slug="federal-ministry-of-works",
        name="Federal Ministry of Works",
        normalized_name="federal ministry of works",
        kind="ministry",
        country_code="NG",
    )
    mou_company = Institution(
        slug="meridian-rail-mou-holdings",
        name="Meridian Rail MOU Holdings",
        normalized_name="meridian rail mou holdings",
        kind="company",
        country_code="NG",
    )
    contractor_co = Institution(
        slug="julius-berger-nigeria",
        name="Julius Berger Nigeria",
        normalized_name="julius berger nigeria",
        kind="company",
        country_code="NG",
    )
    session.add_all([ministry, mou_company, contractor_co])
    session.flush()
    assert ministry.id is not None and mou_company.id is not None and contractor_co.id is not None

    official_src = Official(
        slug="babatunde-fashola-src",
        name="B. R. Fashola",
        normalized_name="b r fashola",
    )
    official_tgt = Official(
        slug="babatunde-fashola-tgt",
        name="Babatunde Raji Fashola",
        normalized_name="babatunde raji fashola",
    )
    session.add_all([official_src, official_tgt])
    session.flush()
    assert official_src.id is not None and official_tgt.id is not None

    # Official held "Minister of Works" from 2019 to 2023, then departed for a private role
    former_minister_pos = Position(
        official_id=official_src.id,
        institution_id=ministry.id,
        title="Minister of Works",
        branch="executive",
        mandate_kind="appointed",
        started_on=date(2019, 8, 21),
        ended_on=date(2023, 5, 29),
        temporal_status="former",
        source_name="Official Gazette",
    )
    post_office_pos = Position(
        official_id=official_src.id,
        institution_id=contractor_co.id,
        title="Senior Fellow",
        branch="private",
        mandate_kind="career",
        started_on=date(2023, 8, 1),
        temporal_status="current",
        source_name="Public Bio",
    )
    session.add_all([former_minister_pos, post_office_pos])
    session.flush()

    proj_1, _ = resolve_or_create_project(
        session,
        title="Lokoja-Benin Highway Dualisation",
        sector="transport",
        region_id=region.id,
        overseeing_official_id=official_src.id,
        source_name="Federal Ministry of Works",
    )
    proj_2, _ = resolve_or_create_project(
        session,
        title="Bodo-Bonny Road and Bridges Project",
        sector="transport",
        region_id=region.id,
        source_name="Federal Ministry of Works",
    )
    assert proj_1.id is not None and proj_2.id is not None

    # 1. Attribute official at 2021 event_date -> snapshots "Minister of Works" despite 2023 departure
    attr_src_p1 = attribute_official(
        session,
        proj_1.id,
        official_src.id,
        role="supervised_by",
        event_date=date(2021, 6, 15),
        administration_label="Buhari II (2019-2023)",
        responsibility_scope="historical_participation",
        source_name="Federal Ministry of Works",
    )
    assert attr_src_p1.office_title_at_time == "Minister of Works"
    assert attr_src_p1.institution_id_at_time == ministry.id

    # 2. Organization attribution: mou_partner forces is_binding_contract=False; contractor defaults to True
    mou_role = attribute_organization(
        session,
        proj_1.id,
        mou_company.id,
        role="mou_partner",
        is_binding_contract=True,  # Must be forced to False for mou_partner
        source_name="Press Release",
    )
    contractor_role = attribute_organization(
        session,
        proj_1.id,
        contractor_co.id,
        role="contractor",
        source_name="BPP Award",
    )
    assert mou_role.is_binding_contract is False
    assert contractor_role.is_binding_contract is True

    # 3. Prepare colliding and non-colliding records before merge_officials(src -> tgt)
    # Colliding attribution on (proj_1, "supervised_by")
    attribute_official(
        session,
        proj_1.id,
        official_tgt.id,
        role="supervised_by",
        event_date=date(2021, 6, 15),
        source_name="Federal Ministry of Works",
    )
    # Non-colliding attribution on (proj_2, "initiated_by")
    attr_src_p2 = attribute_official(
        session,
        proj_2.id,
        official_src.id,
        role="initiated_by",
        event_date=date(2021, 10, 1),
        source_name="Federal Ministry of Works",
    )

    award = ProcurementAward(
        reference_code="FMW-2021-009",
        title="Lokoja-Benin Section II Contract",
        institution_id=ministry.id,
        region_id=region.id,
        approving_official_id=official_src.id,
        contractor_name="Julius Berger Nigeria",
        amount_ngn=85_000_000_000.0,
        award_date=date(2021, 7, 1),
        source_name="BPP",
    )
    election = ElectionResult(
        election_year=2011,
        election_date=date(2011, 4, 26),
        election_kind="gubernatorial",
        constituency="Lagos State",
        region_id=region.id,
        official_id=official_src.id,
        candidate_name="Babatunde Fashola",
        party_slug="acn",
        votes=1_509_113,
        is_winner=True,
        source_name="INEC",
    )
    session.add_all([award, election])
    session.commit()

    merge_summary = merge_officials(session, official_src.id, official_tgt.id)
    assert merge_summary["government_projects"] == 1
    assert merge_summary["procurement_awards"] == 1
    assert merge_summary["election_results"] == 1
    assert merge_summary["project_attributions"] == 1
    assert merge_summary["project_attributions_deduped"] == 1

    session.refresh(proj_1)
    session.refresh(award)
    session.refresh(election)
    session.refresh(attr_src_p2)
    session.refresh(official_src)

    assert proj_1.overseeing_official_id == official_tgt.id
    assert award.approving_official_id == official_tgt.id
    assert election.official_id == official_tgt.id
    assert attr_src_p2.official_id == official_tgt.id
    assert official_src.publication_status == "merged"
    assert official_src.merged_into_id == official_tgt.id
    assert official_src.active is False

    # Confirm no duplicate (project_id, official_id, role) rows exist for target on proj_1
    tgt_p1_attrs = list(
        session.exec(
            select(ProjectOfficialAttribution).where(
                ProjectOfficialAttribution.project_id == proj_1.id,
                ProjectOfficialAttribution.official_id == official_tgt.id,
                ProjectOfficialAttribution.role == "supervised_by",
            )
        )
    )
    assert len(tgt_p1_attrs) == 1
