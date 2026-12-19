"""Project & commitment intelligence insights (public-safe, verified-only, deduplicated)."""
from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from typing import Any

from sqlmodel import Session, select

from app.models import (
    AdminRegion,
    GovernmentProject,
    Institution,
    ProjectFinancialItem,
    ProjectOfficialAttribution,
    ProjectOrganizationRole,
    utcnow,
)
from app.projects.registry import aggregate_financials_deduplicated

AWAITING_IMPLEMENTATION_STATUSES: tuple[str, ...] = (
    "proposed",
    "announced",
    "mou_signed",
    "feasibility",
    "awaiting_regulatory",
    "awaiting_financing",
)
_AWAITING_STATUS_SET = frozenset(AWAITING_IMPLEMENTATION_STATUSES)

_ACTIVE_IMPLEMENTATION_STATUSES = frozenset(
    {
        "financing_secured",
        "contract_awarded",
        "mobilisation",
        "under_implementation",
        "partially_completed",
        "delayed",
        "suspended",
        "procurement",
        "in_progress",
        "stalled",
    }
)
_COMPLETED_OR_OPERATIONAL_STATUSES = frozenset(
    {
        "completed",
        "commissioned",
        "operational",
        "delivering_benefits",
    }
)
_TERMINAL_STATUSES = _COMPLETED_OR_OPERATIONAL_STATUSES | frozenset(
    {
        "cancelled",
        "abandoned",
        "mou_expired",
    }
)

_COST_REVISION_STAGES = frozenset({"estimated_cost", "revised_cost", "contract_award"})
_INTERNATIONAL_PARTNER_KINDS = frozenset(
    {"dfi", "foreign_government", "sovereign_fund", "international_body"}
)
_COMPANY_INSTITUTION_KINDS = frozenset({"company", "consortium"})

_PROLONGED_INFO_GAP_NOTE = (
    "Absence of recent publicly available evidence does not imply project failure or abandonment."
)


def _aware_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _iso_date(val: date | None) -> str | None:
    return val.isoformat() if val is not None else None


def _iso_dt(val: datetime | None) -> str | None:
    aware = _aware_utc(val)
    return aware.isoformat() if aware is not None else None


def _resolve_zone_name(region_id: int | None, regions: dict[int, AdminRegion]) -> str | None:
    curr_id = region_id
    for _ in range(4):
        if curr_id is None:
            return None
        reg = regions.get(curr_id)
        if reg is None:
            return None
        if reg.kind == "zone":
            return reg.name
        curr_id = reg.parent_id
    return None


def _project_summary(
    proj: GovernmentProject,
    regions: dict[int, AdminRegion],
) -> dict[str, Any]:
    reg = regions.get(proj.region_id) if proj.region_id is not None else None
    return {
        "id": proj.id,
        "canonical_uid": proj.canonical_uid,
        "slug": proj.slug,
        "title": proj.title,
        "commitment_kind": proj.commitment_kind,
        "sector": proj.sector,
        "status": proj.status,
        "region_id": proj.region_id,
        "region_name": reg.name if reg else None,
        "administration_label": proj.administration_label,
        "counts_toward_totals": bool(proj.counts_toward_totals),
        "source_name": proj.source_name,
        "source_url": proj.source_url,
    }


def _effective_deadline(proj: GovernmentProject) -> date | None:
    return proj.revised_completion_on or proj.original_completion_on or proj.expected_completion_on


def _is_mou_project(proj: GovernmentProject) -> bool:
    return proj.commitment_kind == "mou" or proj.status in ("mou_signed", "mou_expired")


def projects_intelligence_insights(
    session: Session,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Compute verified-only, deduplicated project and commitment intelligence insights."""
    ref_now = _aware_utc(now) or utcnow()
    today = ref_now.date()
    expiry_horizon = today + timedelta(days=90)
    gap_cutoff_dt = ref_now - timedelta(days=180)
    gap_cutoff_date = gap_cutoff_dt.date()

    # Public safety: query ONLY publication_status == "verified" projects.
    verified_projects = list(
        session.exec(
            select(GovernmentProject)
            .where(GovernmentProject.publication_status == "verified")
            .order_by(GovernmentProject.id.asc())
        )
    )
    verified_by_id: dict[int, GovernmentProject] = {
        p.id: p for p in verified_projects if p.id is not None
    }
    verified_ids = list(verified_by_id)

    regions: dict[int, AdminRegion] = {
        r.id: r for r in session.exec(select(AdminRegion)) if r.id is not None
    }
    institutions: dict[int, Institution] = {
        i.id: i for i in session.exec(select(Institution)) if i.id is not None
    }

    counted_for_totals = sum(1 for p in verified_projects if p.counts_toward_totals)
    excluded_children_or_superseded = len(verified_projects) - counted_for_totals

    # Deduplicated NGN-equivalent totals by FINANCIAL_STAGE_KINDS
    fin_agg = aggregate_financials_deduplicated(session, verified_projects)
    by_stage = fin_agg["by_stage"]
    announced_ngn = float(by_stage.get("announced_investment", 0.0) or 0.0)
    secured_ngn = float(by_stage.get("financing_secured", 0.0) or 0.0)
    secured_to_announced_ratio_pct = (
        round((secured_ngn / announced_ngn) * 100.0, 2) if announced_ngn > 0 else None
    )
    announced_vs_secured_financing = {
        "by_stage": by_stage,
        "included_projects": fin_agg["included_projects"],
        "excluded_projects": fin_agg["excluded_projects"],
        "unconverted_items_count": fin_agg["unconverted_items_count"],
        "announced_ngn": announced_ngn,
        "secured_ngn": secured_ngn,
        "secured_to_announced_ratio_pct": secured_to_announced_ratio_pct,
    }

    # Status cohorts and timeline checks
    awaiting_all: list[dict[str, Any]] = []
    active_implementation_count = 0
    completed_or_operational_count = 0
    mous_count = 0
    fdi_count = 0
    mous_approaching_expiry: list[dict[str, Any]] = []
    expired_mous: list[dict[str, Any]] = []
    overdue_deadlines: list[dict[str, Any]] = []
    revised_deadlines: list[dict[str, Any]] = []
    commissioned_not_operational: list[dict[str, Any]] = []
    prolonged_info_gaps: list[dict[str, Any]] = []
    projects_by_region: dict[int, list[GovernmentProject]] = defaultdict(list)

    for proj in verified_projects:
        if proj.region_id is not None and proj.region_id in regions:
            projects_by_region[proj.region_id].append(proj)

        if _is_mou_project(proj):
            mous_count += 1
        if proj.commitment_kind == "fdi_commitment":
            fdi_count += 1

        if proj.status in _AWAITING_STATUS_SET:
            row = _project_summary(proj, regions)
            row.update(
                {
                    "announced_on": _iso_date(proj.announced_on),
                    "signed_on": _iso_date(proj.signed_on),
                    "mou_expires_on": _iso_date(proj.mou_expires_on),
                    "expected_completion_on": _iso_date(proj.expected_completion_on),
                }
            )
            awaiting_all.append(row)
        elif proj.status in _ACTIVE_IMPLEMENTATION_STATUSES:
            active_implementation_count += 1
        elif proj.status in _COMPLETED_OR_OPERATIONAL_STATUSES:
            completed_or_operational_count += 1

        if proj.status == "commissioned":
            commissioned_not_operational.append(_project_summary(proj, regions))

        if (
            proj.status == "mou_signed"
            and proj.mou_expires_on is not None
            and today <= proj.mou_expires_on <= expiry_horizon
        ):
            row = _project_summary(proj, regions)
            row.update(
                {
                    "mou_expires_on": _iso_date(proj.mou_expires_on),
                    "days_remaining": (proj.mou_expires_on - today).days,
                    "signed_on": _iso_date(proj.signed_on),
                }
            )
            mous_approaching_expiry.append(row)

        if (
            proj.status == "mou_signed"
            and proj.mou_expires_on is not None
            and proj.mou_expires_on < today
        ) or proj.status == "mou_expired":
            row = _project_summary(proj, regions)
            row.update(
                {
                    "mou_expires_on": _iso_date(proj.mou_expires_on),
                    "days_overdue": (
                        (today - proj.mou_expires_on).days
                        if proj.mou_expires_on is not None and proj.mou_expires_on < today
                        else None
                    ),
                    "signed_on": _iso_date(proj.signed_on),
                }
            )
            expired_mous.append(row)

        if proj.status not in _TERMINAL_STATUSES:
            deadline = _effective_deadline(proj)
            if deadline is not None and deadline < today:
                row = _project_summary(proj, regions)
                row.update(
                    {
                        "effective_completion_on": _iso_date(deadline),
                        "original_completion_on": _iso_date(proj.original_completion_on),
                        "revised_completion_on": _iso_date(proj.revised_completion_on),
                        "expected_completion_on": _iso_date(proj.expected_completion_on),
                        "days_overdue": (today - deadline).days,
                    }
                )
                overdue_deadlines.append(row)

            last_verified = _aware_utc(proj.last_verified_at)
            has_gap = (
                (last_verified is not None and last_verified < gap_cutoff_dt)
                or (
                    last_verified is None
                    and proj.announced_on is not None
                    and proj.announced_on < gap_cutoff_date
                )
            )
            if has_gap:
                row = _project_summary(proj, regions)
                row.update(
                    {
                        "last_verified_at": _iso_dt(last_verified),
                        "announced_on": _iso_date(proj.announced_on),
                        "days_since_last_verified": (
                            (ref_now - last_verified).days if last_verified is not None else None
                        ),
                        "days_since_announced": (
                            (today - proj.announced_on).days if proj.announced_on is not None else None
                        ),
                        "note": _PROLONGED_INFO_GAP_NOTE,
                    }
                )
                prolonged_info_gaps.append(row)

        if (
            proj.original_completion_on is not None
            and proj.revised_completion_on is not None
            and proj.revised_completion_on != proj.original_completion_on
        ):
            row = _project_summary(proj, regions)
            row.update(
                {
                    "original_completion_on": _iso_date(proj.original_completion_on),
                    "revised_completion_on": _iso_date(proj.revised_completion_on),
                    "slippage_days": (proj.revised_completion_on - proj.original_completion_on).days,
                }
            )
            revised_deadlines.append(row)

    awaiting_all.sort(
        key=lambda r: (r["announced_on"] or "", r["id"] or 0),
        reverse=True,
    )
    awaiting_implementation = awaiting_all[:15]
    mous_approaching_expiry.sort(key=lambda r: (r["mou_expires_on"] or "", r["id"] or 0))
    expired_mous.sort(key=lambda r: (r["mou_expires_on"] or "9999-12-31", r["id"] or 0))
    overdue_deadlines.sort(key=lambda r: (-r["days_overdue"], r["id"] or 0))
    revised_deadlines.sort(key=lambda r: (-abs(r["slippage_days"]), r["id"] or 0))
    prolonged_info_gaps.sort(
        key=lambda r: (
            -(r["days_since_last_verified"] or r["days_since_announced"] or 0),
            r["id"] or 0,
        )
    )

    # Cost revisions: >= 2 ProjectFinancialItem rows across estimated_cost / revised_cost / contract_award
    cost_revisions: list[dict[str, Any]] = []
    if verified_ids:
        cost_items = list(
            session.exec(
                select(ProjectFinancialItem)
                .where(
                    ProjectFinancialItem.project_id.in_(verified_ids),
                    ProjectFinancialItem.stage_kind.in_(list(_COST_REVISION_STAGES)),
                )
                .order_by(ProjectFinancialItem.created_at.asc(), ProjectFinancialItem.id.asc())
            )
        )
        items_by_proj: dict[int, list[ProjectFinancialItem]] = defaultdict(list)
        for item in cost_items:
            items_by_proj[item.project_id].append(item)

        for pid, items in items_by_proj.items():
            if len(items) < 2:
                continue
            proj = verified_by_id[pid]
            initial_ngn = items[0].amount_ngn_equivalent
            latest_ngn = items[-1].amount_ngn_equivalent
            delta_ngn = (
                round(latest_ngn - initial_ngn, 2)
                if initial_ngn is not None and latest_ngn is not None
                else None
            )
            delta_pct = (
                round((delta_ngn / initial_ngn) * 100.0, 2)
                if delta_ngn is not None and initial_ngn is not None and initial_ngn > 0
                else None
            )
            row = _project_summary(proj, regions)
            row.update(
                {
                    "revision_count": len(items),
                    "stage_kinds": sorted({it.stage_kind for it in items}),
                    "initial_amount_ngn": initial_ngn,
                    "latest_amount_ngn": latest_ngn,
                    "delta_ngn": delta_ngn,
                    "delta_pct": delta_pct,
                    "revisions": [
                        {
                            "id": it.id,
                            "stage_kind": it.stage_kind,
                            "amount_original": it.amount_original,
                            "currency": it.currency,
                            "amount_ngn_equivalent": it.amount_ngn_equivalent,
                            "valuation_date": _iso_date(it.valuation_date),
                            "is_current": it.is_current,
                            "source_name": it.source_name,
                            "source_url": it.source_url,
                        }
                        for it in items
                    ],
                }
            )
            cost_revisions.append(row)
        cost_revisions.sort(key=lambda r: (-r["revision_count"], r["id"] or 0))

    # Multi-administration projects: >= 2 distinct administration_label values OR inherited_by role
    multi_administration_projects: list[dict[str, Any]] = []
    if verified_ids:
        attributions = list(
            session.exec(
                select(ProjectOfficialAttribution).where(
                    ProjectOfficialAttribution.project_id.in_(verified_ids)
                )
            )
        )
        attrs_by_proj: dict[int, list[ProjectOfficialAttribution]] = defaultdict(list)
        for attr in attributions:
            attrs_by_proj[attr.project_id].append(attr)

        for pid, attrs in attrs_by_proj.items():
            distinct_admins = sorted(
                {
                    (a.administration_label or "").strip()
                    for a in attrs
                    if (a.administration_label or "").strip()
                }
            )
            has_inherited = any(a.role == "inherited_by" for a in attrs)
            if len(distinct_admins) >= 2 or has_inherited:
                proj = verified_by_id[pid]
                row = _project_summary(proj, regions)
                row.update(
                    {
                        "administrations": distinct_admins,
                        "has_inherited_role": has_inherited,
                        "attributions_count": len(attrs),
                    }
                )
                multi_administration_projects.append(row)
        multi_administration_projects.sort(
            key=lambda r: (-len(r["administrations"]), -r["attributions_count"], r["id"] or 0)
        )

    # Geographic concentration
    geographic_concentration: list[dict[str, Any]] = []
    for region_id, reg_projects in projects_by_region.items():
        reg = regions[region_id]
        reg_agg = aggregate_financials_deduplicated(session, reg_projects)
        reg_by_stage = reg_agg["by_stage"]
        geographic_concentration.append(
            {
                "region_id": region_id,
                "region_name": reg.name,
                "region_slug": reg.slug,
                "zone_name": _resolve_zone_name(region_id, regions),
                "projects_count": len(reg_projects),
                "announced_ngn": float(reg_by_stage.get("announced_investment", 0.0) or 0.0),
                "secured_ngn": float(reg_by_stage.get("financing_secured", 0.0) or 0.0),
            }
        )
    geographic_concentration.sort(
        key=lambda r: (-r["projects_count"], -r["announced_ngn"], r["region_name"].lower())
    )

    # International partnerships & multi-project companies
    international_partnerships: list[dict[str, Any]] = []
    multi_project_companies: list[dict[str, Any]] = []
    if verified_ids:
        org_roles = list(
            session.exec(
                select(ProjectOrganizationRole)
                .where(ProjectOrganizationRole.project_id.in_(verified_ids))
                .order_by(ProjectOrganizationRole.id.asc())
            )
        )
        company_links: dict[int, list[ProjectOrganizationRole]] = defaultdict(list)

        for link in org_roles:
            inst = institutions.get(link.institution_id)
            proj = verified_by_id.get(link.project_id)
            if inst is None or proj is None:
                continue

            if inst.kind in _INTERNATIONAL_PARTNER_KINDS:
                international_partnerships.append(
                    {
                        "project_id": proj.id,
                        "project_canonical_uid": proj.canonical_uid,
                        "project_slug": proj.slug,
                        "project_title": proj.title,
                        "project_status": proj.status,
                        "institution_id": inst.id,
                        "institution_name": inst.name,
                        "institution_slug": inst.slug,
                        "institution_kind": inst.kind,
                        "domicile_country_code": inst.domicile_country_code,
                        "role": link.role,
                        "is_binding_contract": bool(link.is_binding_contract),
                        "share_pct": link.share_pct,
                        "source_name": link.source_name,
                        "source_url": link.source_url,
                    }
                )

            if inst.kind in _COMPANY_INSTITUTION_KINDS:
                company_links[inst.id].append(link)

        for inst_id, links in company_links.items():
            distinct_proj_ids = {lk.project_id for lk in links}
            if len(distinct_proj_ids) < 2:
                continue
            inst = institutions[inst_id]
            binding_contracts: list[dict[str, Any]] = []
            mou_partnerships: list[dict[str, Any]] = []
            other_roles: list[dict[str, Any]] = []

            for lk in links:
                proj = verified_by_id[lk.project_id]
                entry = {
                    "project_id": proj.id,
                    "canonical_uid": proj.canonical_uid,
                    "project_slug": proj.slug,
                    "project_title": proj.title,
                    "project_status": proj.status,
                    "role": lk.role,
                    "is_binding_contract": bool(lk.is_binding_contract),
                    "share_pct": lk.share_pct,
                    "source_name": lk.source_name,
                    "source_url": lk.source_url,
                }
                if lk.is_binding_contract:
                    binding_contracts.append(entry)
                elif lk.role == "mou_partner" or _is_mou_project(proj):
                    mou_partnerships.append(entry)
                else:
                    other_roles.append(entry)

            multi_project_companies.append(
                {
                    "institution_id": inst.id,
                    "institution_name": inst.name,
                    "institution_slug": inst.slug,
                    "institution_kind": inst.kind,
                    "registration_number": inst.registration_number,
                    "projects_count": len(distinct_proj_ids),
                    "binding_contracts_count": len(binding_contracts),
                    "mou_partnerships_count": len(mou_partnerships),
                    "other_roles_count": len(other_roles),
                    "binding_contracts": binding_contracts,
                    "mou_partnerships": mou_partnerships,
                    "other_roles": other_roles,
                }
            )
        multi_project_companies.sort(
            key=lambda r: (
                -r["projects_count"],
                -r["binding_contracts_count"],
                r["institution_name"].lower(),
            )
        )

    totals = {
        "total_verified": len(verified_projects),
        "counted_for_totals": counted_for_totals,
        "excluded_children_or_superseded": excluded_children_or_superseded,
        "awaiting_implementation_count": len(awaiting_all),
        "active_implementation_count": active_implementation_count,
        "completed_or_operational_count": completed_or_operational_count,
        "mous_count": mous_count,
        "fdi_count": fdi_count,
        "overdue_deadlines_count": len(overdue_deadlines),
        "revised_deadlines_count": len(revised_deadlines),
        "multi_admin_count": len(multi_administration_projects),
        "prolonged_info_gaps_count": len(prolonged_info_gaps),
    }

    confirmed_facts = _build_confirmed_facts(
        totals=totals,
        announced_vs_secured=announced_vs_secured_financing,
        mous_approaching_expiry_count=len(mous_approaching_expiry),
        expired_mous_count=len(expired_mous),
        cost_revisions_count=len(cost_revisions),
        international_partnerships_count=len(international_partnerships),
        multi_project_companies_count=len(multi_project_companies),
        commissioned_not_operational_count=len(commissioned_not_operational),
    )

    analytical_observations = _build_analytical_observations(
        totals=totals,
        announced_vs_secured=announced_vs_secured_financing,
        geographic_concentration=geographic_concentration,
        multi_project_companies=multi_project_companies,
        cost_revisions_count=len(cost_revisions),
        commissioned_not_operational_count=len(commissioned_not_operational),
    )

    methodology_and_limitations = [
        "Verified-only scope: Only GovernmentProject records with publication_status='verified' are included; pending_review, probable, rejected, and merged records are excluded.",
        f"Silence does not equal failure: {_PROLONGED_INFO_GAP_NOTE}",
        "MOU announced does not equal financing secured: Signed MOUs, announced investments, and financing pledges represent preliminary or non-binding commitments until binding contracts, financial close, or disbursements are documented.",
        "Zero double-counting via counts_toward_totals: Child sub-lots, superseded projects, and converted MOUs flagged counts_toward_totals=False are excluded from deduplicated NGN-equivalent stage totals and regional financial sums.",
        "Multi-currency conservatism: Foreign-currency items without a verified FX rate to NGN are omitted from NGN-equivalent aggregates (tracked via unconverted_items_count) rather than estimated.",
    ]

    return {
        "as_of": ref_now.isoformat(),
        "totals": totals,
        "announced_vs_secured_financing": announced_vs_secured_financing,
        "awaiting_implementation": awaiting_implementation,
        "mous_approaching_expiry": mous_approaching_expiry,
        "expired_mous": expired_mous,
        "overdue_deadlines": overdue_deadlines,
        "revised_deadlines": revised_deadlines,
        "cost_revisions": cost_revisions,
        "multi_administration_projects": multi_administration_projects,
        "geographic_concentration": geographic_concentration,
        "international_partnerships": international_partnerships,
        "multi_project_companies": multi_project_companies,
        "commissioned_not_operational": commissioned_not_operational,
        "prolonged_info_gaps": prolonged_info_gaps,
        "confirmed_facts": confirmed_facts,
        "analytical_observations": analytical_observations,
        "methodology_and_limitations": methodology_and_limitations,
    }


def _build_confirmed_facts(
    *,
    totals: dict[str, int],
    announced_vs_secured: dict[str, Any],
    mous_approaching_expiry_count: int,
    expired_mous_count: int,
    cost_revisions_count: int,
    international_partnerships_count: int,
    multi_project_companies_count: int,
    commissioned_not_operational_count: int,
) -> list[str]:
    facts = [
        (
            f"Tracked {totals['total_verified']} verified project/commitment record(s) "
            f"({totals['counted_for_totals']} counted toward deduplicated financial totals; "
            f"{totals['excluded_children_or_superseded']} excluded as child lots or superseded records)."
        ),
        (
            f"Lifecycle breakdown: {totals['awaiting_implementation_count']} awaiting implementation, "
            f"{totals['active_implementation_count']} in active implementation, and "
            f"{totals['completed_or_operational_count']} completed or operational."
        ),
        (
            f"Recorded {totals['mous_count']} MOU record(s) and {totals['fdi_count']} FDI commitment(s) "
            f"within the verified portfolio."
        ),
        (
            f"Deduplicated announced investment totals NGN {announced_vs_secured['announced_ngn']:,.2f} "
            f"against NGN {announced_vs_secured['secured_ngn']:,.2f} in documented secured financing."
        ),
    ]
    if totals["overdue_deadlines_count"] > 0:
        facts.append(
            f"{totals['overdue_deadlines_count']} non-terminal verified project(s) have passed their recorded completion deadline."
        )
    if totals["revised_deadlines_count"] > 0:
        facts.append(
            f"{totals['revised_deadlines_count']} verified project(s) have a revised completion date differing from the original target."
        )
    if mous_approaching_expiry_count > 0 or expired_mous_count > 0:
        facts.append(
            f"MOU expiry tracking shows {mous_approaching_expiry_count} MOU(s) expiring within 90 days "
            f"and {expired_mous_count} expired MOU(s)."
        )
    if cost_revisions_count > 0:
        facts.append(
            f"{cost_revisions_count} verified project(s) have two or more recorded cost/award financial revisions."
        )
    if totals["multi_admin_count"] > 0:
        facts.append(
            f"{totals['multi_admin_count']} verified project(s) span multiple administrations or carry an inherited_by attribution."
        )
    if international_partnerships_count > 0:
        facts.append(
            f"Documented {international_partnerships_count} role link(s) involving DFIs, foreign governments, sovereign funds, or international bodies."
        )
    if multi_project_companies_count > 0:
        facts.append(
            f"{multi_project_companies_count} company/consortium institution(s) appear across two or more verified projects."
        )
    if commissioned_not_operational_count > 0:
        facts.append(
            f"{commissioned_not_operational_count} verified project(s) are recorded as commissioned but not yet operational."
        )
    if totals["prolonged_info_gaps_count"] > 0:
        facts.append(
            f"{totals['prolonged_info_gaps_count']} active verified project(s) have no documented verification update in the past 180 days."
        )
    return facts


def _build_analytical_observations(
    *,
    totals: dict[str, int],
    announced_vs_secured: dict[str, Any],
    geographic_concentration: list[dict[str, Any]],
    multi_project_companies: list[dict[str, Any]],
    cost_revisions_count: int,
    commissioned_not_operational_count: int,
) -> list[str]:
    observations: list[str] = []
    total_verified = totals["total_verified"]

    ratio = announced_vs_secured.get("secured_to_announced_ratio_pct")
    if ratio is not None:
        observations.append(
            f"Documented secured financing stands at {ratio:.2f}% of deduplicated announced investment volume, "
            "highlighting the gap between headline announcements and verified financial close."
        )

    if total_verified > 0 and totals["awaiting_implementation_count"] > 0:
        awaiting_pct = (totals["awaiting_implementation_count"] / total_verified) * 100.0
        observations.append(
            f"{awaiting_pct:.1f}% of verified commitments remain in pre-implementation stages "
            "(proposed, announced, MOU signed, feasibility, or awaiting regulatory/financing clearance)."
        )

    if geographic_concentration:
        top_region = geographic_concentration[0]
        if total_verified > 0:
            share_pct = (top_region["projects_count"] / total_verified) * 100.0
            observations.append(
                f"Regionally tagged verified records are led by {top_region['region_name']} "
                f"with {top_region['projects_count']} project(s) ({share_pct:.1f}% of verified records)."
            )

    if multi_project_companies:
        total_binding = sum(c["binding_contracts_count"] for c in multi_project_companies)
        total_mous = sum(c["mou_partnerships_count"] for c in multi_project_companies)
        observations.append(
            f"Across repeat corporate/consortium participants, records distinguish {total_binding} "
            f"binding contract role(s) from {total_mous} non-binding MOU partnership link(s)."
        )

    if totals["revised_deadlines_count"] > 0 or cost_revisions_count > 0:
        observations.append(
            f"Schedule or cost re-baselining appears in {totals['revised_deadlines_count']} deadline revision(s) "
            f"and {cost_revisions_count} multi-entry cost/award ledger history record(s)."
        )

    if commissioned_not_operational_count > 0:
        observations.append(
            f"{commissioned_not_operational_count} project(s) have reached formal commissioning without "
            "documented post-commissioning operational status."
        )

    if total_verified > 0 and totals["prolonged_info_gaps_count"] > 0:
        gap_pct = (totals["prolonged_info_gaps_count"] / total_verified) * 100.0
        observations.append(
            f"{gap_pct:.1f}% of verified projects exhibit a 180+ day public evidence gap; "
            "this reflects reporting cadence rather than confirmed inactivity or abandonment."
        )

    return observations
