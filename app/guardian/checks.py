"""Guardian integrity checks for gov-insights.

Checks:
1. `nigeria_lgas_complete`: all 6 zones, 37 states+FCT, and 774 LGAs are seeded.
2. `temporal_knowledge_graph_purity`: no uncorroborated Wikidata-only position is marked `current`.
3. `deceased_official_purity`: no official with `death_year` holds a `current` position.
4. `judicial_retirement_watch`: flags unconfirmed judicial tenures past statutory retirement age (70/65).
5. `relationship_evidence_coverage`: every `shown` OfficialRelation carries non-empty `evidence`.
6. `source_registry_health`: reports active sources and any recent fetch errors.
7. `seat_coverage_snapshot`: summarizes canonical `OfficeSeat` verification vs unknown/awaiting occupancy.
8. `enrichment_queue_health`: reports pending and failed `EnrichmentTask` queue items.
9. `scheduled_reports_freshness`: verifies scheduled Pro report edition count and recency (<=8 days).
10. `public_finance_and_electoral_integrity`: verifies non-empty `source_name` across finance/electoral tables and valid `completion_pct` range (0..100) on projects.
11. `projects_duplicate_and_attribution_integrity`: verifies canonical UIDs, potential near-duplicates, and non-binding MOU partner roles.
12. `projects_lifecycle_and_evidence_integrity`: verifies valid project statuses, completion evidence, and unresolved conflicting status events.
13. `projects_financial_double_count_guard`: guards against double-counted subprojects/superseded/converted projects and unverified MOU expenditure.
14. `projects_monitoring_and_mou_expiry`: tracks expired MOUs, overdue monitoring schedules, and prolonged info gaps (silence != failure).
15. `document_and_source_health`: tracks official/multilateral source consecutive failures, broken PublicDocuments, and SHA-256 fingerprint coverage.
16. `decisions_policies_and_money_integrity`: verifies canonical UIDs & citations on decisions/policies, valid implementation statuses, and linked procurement currency/FX sanity.
17. `specialized_civic_integrity`: enforces JudicialCase judgment safeguards, DiplomaticEngagement binding-agreement safeguards, and bill/audit provenance.
"""
from __future__ import annotations

import re
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any

from sqlmodel import Session, func, select

from app.models import (
    DECISION_IMPLEMENTATION_STATUSES,
    POLICY_STATUSES,
    PROJECT_STATUSES,
    AdminRegion,
    AuditFinding,
    BudgetAllocation,
    DiplomaticEngagement,
    ElectionResult,
    EnrichmentTask,
    GeneratedReport,
    GovernmentDecision,
    GovernmentProject,
    JudicialCase,
    LegislativeBill,
    OfficeSeat,
    Official,
    OfficialRelation,
    PolicyRegulation,
    Position,
    ProcurementAward,
    ProjectFinancialItem,
    ProjectOrganizationRole,
    ProjectRelation,
    ProjectStatusEvent,
    PublicDocument,
    Source,
    utcnow,
)
from app.people.normalize import normalize_name
from app.people.temporal import is_knowledge_graph, judicial_retirement_alerts
from app.projects.registry import _extract_subunit_markers, generate_canonical_uid

_SPACE_RE = re.compile(r"\s+")
_VALID_PROJECT_STATUSES = frozenset(PROJECT_STATUSES)
_COMPLETION_STATUSES = frozenset({"completed", "commissioned", "operational", "delivering_benefits"})
_INACTIVE_MONITORING_STATUSES = _COMPLETION_STATUSES | frozenset({"cancelled", "abandoned", "mou_expired"})
_MOU_COMMITMENT_KINDS = frozenset({"mou", "bilateral_agreement"})
_RESOLVED_VERIFICATION_STATUSES = frozenset({"independently_corroborated", "verified_documentary"})
_PROLONGED_INFO_GAP_DAYS = 180
_TITLE_PREFIX_LEN = 24


def _aware_utc(dt: datetime) -> datetime:
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _normalized_title_prefix(title: str) -> str:
    base = normalize_name(title).replace("-", " ").replace("_", " ")
    collapsed = _SPACE_RE.sub(" ", base).strip()
    return collapsed[:_TITLE_PREFIX_LEN].strip()


def _subunit_signature(title: str) -> frozenset[tuple[str, str]]:
    return frozenset(_extract_subunit_markers(title).items())


def _unresolved_conflicting_events(session: Session) -> tuple[list[ProjectStatusEvent], set[int]]:
    conflict_proj_ids = {
        pid
        for pid in session.exec(
            select(ProjectStatusEvent.project_id).where(
                ProjectStatusEvent.verification_status == "conflicting"
            )
        )
        if pid is not None
    }
    if not conflict_proj_ids:
        return [], set()

    events = list(
        session.exec(
            select(ProjectStatusEvent)
            .where(ProjectStatusEvent.project_id.in_(sorted(conflict_proj_ids)))
            .order_by(ProjectStatusEvent.created_at, ProjectStatusEvent.id)
        )
    )
    by_project: dict[int, list[ProjectStatusEvent]] = defaultdict(list)
    for event in events:
        by_project[event.project_id].append(event)

    unresolved_events: list[ProjectStatusEvent] = []
    unresolved_project_ids: set[int] = set()
    for pid, proj_events in by_project.items():
        for idx, event in enumerate(proj_events):
            if event.verification_status != "conflicting":
                continue
            resolved_later = any(
                later.verification_status in _RESOLVED_VERIFICATION_STATUSES
                for later in proj_events[idx + 1 :]
            )
            if not resolved_later:
                unresolved_events.append(event)
                unresolved_project_ids.add(pid)
    return unresolved_events, unresolved_project_ids


def _double_count_project_ids(
    session: Session,
    projects: list[GovernmentProject],
) -> tuple[set[int], set[int]]:
    counts_true_ids = {p.id for p in projects if p.id is not None and p.counts_toward_totals}
    child_bad_ids = {
        p.id
        for p in projects
        if p.id is not None and p.parent_project_id is not None and p.counts_toward_totals
    }

    rel_bad_ids: set[int] = set()
    relations = list(
        session.exec(
            select(ProjectRelation).where(
                ProjectRelation.relation_kind.in_(["supersedes", "converted_to_project"])
            )
        )
    )
    for rel in relations:
        if rel.relation_kind == "supersedes" and rel.target_project_id in counts_true_ids:
            rel_bad_ids.add(rel.target_project_id)
        elif rel.relation_kind == "converted_to_project" and rel.source_project_id in counts_true_ids:
            rel_bad_ids.add(rel.source_project_id)

    return child_bad_ids, rel_bad_ids


def _count_near_duplicate_projects(
    projects: list[GovernmentProject],
    relations: list[ProjectRelation],
) -> int:
    # Connected projects (via parent_project_id or ProjectRelation) are explicitly linked, not duplicates.
    adj: dict[int, set[int]] = defaultdict(set)
    for proj in projects:
        if proj.id is not None and proj.parent_project_id is not None:
            adj[proj.id].add(proj.parent_project_id)
            adj[proj.parent_project_id].add(proj.id)
    for rel in relations:
        adj[rel.source_project_id].add(rel.target_project_id)
        adj[rel.target_project_id].add(rel.source_project_id)

    buckets: dict[tuple[str, int | None, str, frozenset[tuple[str, str]]], list[int]] = defaultdict(list)
    for proj in projects:
        if proj.id is None:
            continue
        prefix = _normalized_title_prefix(proj.title)
        if not prefix:
            continue
        norm_sector = (proj.sector or "").strip().lower()
        key = (prefix, proj.region_id, norm_sector, _subunit_signature(proj.title))
        buckets[key].append(proj.id)

    near_duplicates = 0
    for ids in buckets.values():
        if len(ids) < 2:
            continue
        bucket_set = set(ids)
        visited: set[int] = set()
        components = 0
        for start in ids:
            if start in visited:
                continue
            components += 1
            stack = [start]
            visited.add(start)
            while stack:
                curr = stack.pop()
                for nxt in adj.get(curr, ()):
                    if nxt in bucket_set and nxt not in visited:
                        visited.add(nxt)
                        stack.append(nxt)
        near_duplicates += max(0, components - 1)
    return near_duplicates


def run_all_checks(session: Session) -> dict[str, Any]:
    checks: list[dict[str, Any]] = []

    # 1. 774 LGAs completeness
    lga_count = session.exec(select(func.count(AdminRegion.id)).where(AdminRegion.kind == "lga")).one()
    state_count = session.exec(select(func.count(AdminRegion.id)).where(AdminRegion.kind == "state")).one()
    checks.append(
        {
            "id": "nigeria_lgas_complete",
            "status": "pass" if (lga_count == 774 and state_count == 37) else "warn",
            "detail": f"{state_count}/37 states+FCT, {lga_count}/774 LGAs seeded",
        }
    )

    # 2. Knowledge graph positions marked current without corroboration
    bad_kg = 0
    for pos in session.exec(select(Position).where(Position.temporal_status == "current")):
        if is_knowledge_graph(pos.source_name) and pos.temporal_basis != "corroborated":
            bad_kg += 1
    checks.append(
        {
            "id": "temporal_knowledge_graph_purity",
            "status": "pass" if bad_kg == 0 else "fail",
            "detail": f"{bad_kg} uncorroborated Wikidata positions marked current",
        }
    )

    # 3. Deceased officials holding current positions
    dead_ids = {o.id for o in session.exec(select(Official).where(Official.death_year.is_not(None))) if o.id is not None}
    dead_current = 0
    if dead_ids:
        dead_current = session.exec(
            select(func.count(Position.id)).where(
                Position.official_id.in_(list(dead_ids)),
                Position.temporal_status == "current",
            )
        ).one()
    checks.append(
        {
            "id": "deceased_official_purity",
            "status": "pass" if dead_current == 0 else "fail",
            "detail": f"{dead_current} current positions on deceased officials",
        }
    )

    # 4. Judicial statutory retirement watch
    retirements = judicial_retirement_alerts(session)
    checks.append(
        {
            "id": "judicial_retirement_watch",
            "status": "pass" if not retirements else "warn",
            "detail": f"{len(retirements)} judge(s) at or above statutory retirement age need verification",
        }
    )

    # 5. Relationship evidence coverage
    missing_ev = session.exec(
        select(func.count(OfficialRelation.id)).where(
            OfficialRelation.status == "shown",
            OfficialRelation.evidence.in_(["", "{}", "[]"]),
        )
    ).one()
    checks.append(
        {
            "id": "relationship_evidence_coverage",
            "status": "pass" if missing_ev == 0 else "warn",
            "detail": f"{missing_ev} shown relationship(s) missing evidence payload",
        }
    )

    # 6. Source health
    errored = session.exec(
        select(func.count(Source.id)).where(Source.active == True, Source.last_error.is_not(None))  # noqa: E712
    ).one()
    active_sources = session.exec(select(func.count(Source.id)).where(Source.active == True)).one()  # noqa: E712
    checks.append(
        {
            "id": "source_registry_health",
            "status": "pass" if errored == 0 else "warn",
            "detail": f"{active_sources} active sources, {errored} with recent errors",
        }
    )

    # 7. Canonical seat coverage snapshot
    total_seats = session.exec(select(func.count(OfficeSeat.id))).one()
    verified_or_acting = session.exec(
        select(func.count(OfficeSeat.id)).where(
            OfficeSeat.occupancy_status.in_(["occupied_verified", "occupied_acting"])
        )
    ).one()
    unknown_or_awaiting = session.exec(
        select(func.count(OfficeSeat.id)).where(
            OfficeSeat.occupancy_status.in_(["incumbent_unknown", "awaiting_verification"])
        )
    ).one()
    checks.append(
        {
            "id": "seat_coverage_snapshot",
            "status": "pass" if (total_seats > 0 and verified_or_acting > 0) else "warn",
            "detail": (
                f"{total_seats} canonical seat(s): {verified_or_acting} verified/acting, "
                f"{unknown_or_awaiting} unknown/awaiting verification"
            ),
        }
    )

    # 8. Enrichment queue health
    pending_tasks = session.exec(
        select(func.count(EnrichmentTask.id)).where(EnrichmentTask.status == "pending")
    ).one()
    failed_tasks = session.exec(
        select(func.count(EnrichmentTask.id)).where(EnrichmentTask.status == "failed")
    ).one()
    checks.append(
        {
            "id": "enrichment_queue_health",
            "status": "warn" if failed_tasks > 0 else "pass",
            "detail": f"{pending_tasks} pending, {failed_tasks} failed enrichment task(s)",
        }
    )

    # 9. Scheduled Pro reports freshness
    report_count = session.exec(select(func.count(GeneratedReport.id))).one()
    if report_count == 0:
        checks.append(
            {
                "id": "scheduled_reports_freshness",
                "status": "warn",
                "detail": "0 scheduled Pro report editions generated yet",
            }
        )
    else:
        latest_created_at = session.exec(select(func.max(GeneratedReport.created_at))).one()
        if latest_created_at is None:
            checks.append(
                {
                    "id": "scheduled_reports_freshness",
                    "status": "warn",
                    "detail": f"{report_count} report(s); latest creation timestamp unavailable",
                }
            )
        else:
            if latest_created_at.tzinfo is None:
                latest_created_at = latest_created_at.replace(tzinfo=timezone.utc)
            age_days = max(0, (utcnow() - latest_created_at).days)
            if age_days > 8:
                checks.append(
                    {
                        "id": "scheduled_reports_freshness",
                        "status": "warn",
                        "detail": f"{report_count} report(s); latest edition is {age_days}d old (>8d)",
                    }
                )
            else:
                checks.append(
                    {
                        "id": "scheduled_reports_freshness",
                        "status": "pass",
                        "detail": f"{report_count} report edition(s); latest generated {age_days}d ago",
                    }
                )

    # 10. Public finance and electoral data integrity
    budget_sources = list(session.exec(select(BudgetAllocation.source_name)))
    procurement_sources = list(session.exec(select(ProcurementAward.source_name)))
    project_rows = list(
        session.exec(select(GovernmentProject.source_name, GovernmentProject.completion_pct))
    )
    election_sources = list(session.exec(select(ElectionResult.source_name)))

    total_finance_electoral = (
        len(budget_sources)
        + len(procurement_sources)
        + len(project_rows)
        + len(election_sources)
    )
    unsourced_count = (
        sum(1 for src in budget_sources if not (src or "").strip())
        + sum(1 for src in procurement_sources if not (src or "").strip())
        + sum(1 for src, _ in project_rows if not (src or "").strip())
        + sum(1 for src in election_sources if not (src or "").strip())
    )
    out_of_range_projects = sum(
        1 for _, pct in project_rows if pct < 0 or pct > 100
    )
    finance_integrity_ok = unsourced_count == 0 and out_of_range_projects == 0
    checks.append(
        {
            "id": "public_finance_and_electoral_integrity",
            "status": "pass" if finance_integrity_ok else "warn",
            "detail": (
                f"{total_finance_electoral} finance/electoral record(s) "
                f"(budgets={len(budget_sources)}, procurement={len(procurement_sources)}, "
                f"projects={len(project_rows)}, elections={len(election_sources)}); "
                f"{unsourced_count} missing source_name, "
                f"{out_of_range_projects} project(s) with completion_pct outside 0-100"
            ),
        }
    )

    all_projects = list(session.exec(select(GovernmentProject)))
    all_relations = list(session.exec(select(ProjectRelation)))

    # 11. Projects duplicate & attribution integrity
    missing_uid_count = sum(1 for p in all_projects if not (p.canonical_uid or "").strip())
    near_duplicate_count = _count_near_duplicate_projects(all_projects, all_relations)
    bad_mou_partner_count = session.exec(
        select(func.count(ProjectOrganizationRole.id)).where(
            ProjectOrganizationRole.role == "mou_partner",
            ProjectOrganizationRole.is_binding_contract == True,  # noqa: E712
        )
    ).one()
    dup_attr_issues = missing_uid_count + near_duplicate_count + bad_mou_partner_count
    checks.append(
        {
            "id": "projects_duplicate_and_attribution_integrity",
            "status": "warn" if dup_attr_issues > 0 else "pass",
            "detail": (
                f"{len(all_projects)} project(s): {missing_uid_count} missing canonical_uid, "
                f"{near_duplicate_count} potential near-duplicate(s), "
                f"{bad_mou_partner_count} mou_partner role(s) with is_binding_contract=True"
            ),
        }
    )

    # 12. Projects lifecycle & evidence integrity
    invalid_status_count = sum(
        1 for p in all_projects if (p.status or "") not in _VALID_PROJECT_STATUSES
    )
    completion_event_project_ids = {
        pid
        for pid in session.exec(
            select(ProjectStatusEvent.project_id).where(
                ProjectStatusEvent.to_status.in_(list(_COMPLETION_STATUSES))
            )
        )
        if pid is not None
    }
    completed_without_evidence_count = sum(
        1
        for p in all_projects
        if p.status in _COMPLETION_STATUSES and p.id not in completion_event_project_ids
    )
    unresolved_conflicting_events, _ = _unresolved_conflicting_events(session)
    unresolved_conflicting_count = len(unresolved_conflicting_events)
    lifecycle_issues = (
        invalid_status_count + completed_without_evidence_count + unresolved_conflicting_count
    )
    checks.append(
        {
            "id": "projects_lifecycle_and_evidence_integrity",
            "status": "warn" if lifecycle_issues > 0 else "pass",
            "detail": (
                f"{invalid_status_count} invalid status(es), "
                f"{completed_without_evidence_count} completed/operational project(s) without supporting event, "
                f"{unresolved_conflicting_count} unresolved conflicting status event(s)"
            ),
        }
    )

    # 13. Projects financial double-count guard
    child_bad_ids, rel_bad_ids = _double_count_project_ids(session, all_projects)
    mou_project_ids = sorted(
        p.id
        for p in all_projects
        if p.id is not None and (p.commitment_kind or "").strip().lower() in _MOU_COMMITMENT_KINDS
    )
    unverified_mou_expenditure_projects = 0
    if mou_project_ids:
        unverified_mou_expenditure_projects = len(
            {
                pid
                for pid in session.exec(
                    select(ProjectFinancialItem.project_id).where(
                        ProjectFinancialItem.project_id.in_(mou_project_ids),
                        ProjectFinancialItem.stage_kind == "confirmed_expenditure",
                        ProjectFinancialItem.verification_status == "unverified",
                        ProjectFinancialItem.is_current == True,  # noqa: E712
                    )
                )
                if pid is not None
            }
        )
    double_count_issues = (
        len(child_bad_ids) + len(rel_bad_ids) + unverified_mou_expenditure_projects
    )
    checks.append(
        {
            "id": "projects_financial_double_count_guard",
            "status": "warn" if double_count_issues > 0 else "pass",
            "detail": (
                f"{len(child_bad_ids)} child subproject(s) counting toward totals, "
                f"{len(rel_bad_ids)} superseded/converted project(s) counting toward totals, "
                f"{unverified_mou_expenditure_projects} MOU/bilateral record(s) with unverified confirmed_expenditure"
            ),
        }
    )

    # 14. Projects monitoring & MOU expiry
    now_dt = utcnow()
    today_date = now_dt.date()
    expired_mou_count = sum(
        1
        for p in all_projects
        if p.status == "mou_signed"
        and p.mou_expires_on is not None
        and p.mou_expires_on < today_date
    )
    active_projects = [
        p
        for p in all_projects
        if (p.status or "").strip().lower() not in _INACTIVE_MONITORING_STATUSES
    ]
    overdue_monitoring_count = sum(
        1
        for p in active_projects
        if p.next_monitor_at is not None and _aware_utc(p.next_monitor_at) < now_dt
    )
    prolonged_info_gap_count = sum(
        1
        for p in active_projects
        if p.last_verified_at is not None
        and (now_dt - _aware_utc(p.last_verified_at)).days > _PROLONGED_INFO_GAP_DAYS
    )
    monitoring_warn = expired_mou_count > 0 or overdue_monitoring_count > 0
    checks.append(
        {
            "id": "projects_monitoring_and_mou_expiry",
            "status": "warn" if monitoring_warn else "pass",
            "detail": (
                f"{expired_mou_count} expired MOU(s) still mou_signed, "
                f"{overdue_monitoring_count} active project(s) overdue for monitoring, "
                f"{prolonged_info_gap_count} active project(s) with >{_PROLONGED_INFO_GAP_DAYS}d info gap "
                "(silence != failure)"
            ),
        }
    )

    # 15. Document and source health
    all_sources = list(session.exec(select(Source)))
    failing_sources = sum(1 for s in all_sources if (s.consecutive_failures or 0) >= 3)
    degraded_sources = sum(1 for s in all_sources if 1 <= (s.consecutive_failures or 0) <= 2)
    all_docs = list(session.exec(select(PublicDocument)))
    broken_docs = sum(1 for d in all_docs if d.status == "broken")
    missing_sha_docs = sum(1 for d in all_docs if not (d.content_sha256 or "").strip())
    doc_health_warn = failing_sources > 0 or broken_docs > 0 or missing_sha_docs > 0
    checks.append(
        {
            "id": "document_and_source_health",
            "status": "warn" if doc_health_warn else "pass",
            "detail": (
                f"{len(all_docs)} document(s), {broken_docs} broken, {missing_sha_docs} missing SHA-256; "
                f"{len(all_sources)} source(s) ({degraded_sources} degraded, {failing_sources} failing >=3x)"
            ),
        }
    )

    # 16. Decisions, policies & Follow-the-Money integrity
    all_decisions = list(session.exec(select(GovernmentDecision)))
    all_policies = list(session.exec(select(PolicyRegulation)))
    valid_dec_statuses = frozenset(DECISION_IMPLEMENTATION_STATUSES)
    valid_pol_statuses = frozenset(POLICY_STATUSES)
    dec_issues = sum(
        1
        for d in all_decisions
        if not (d.canonical_uid or "").strip()
        or not (d.source_name or "").strip()
        or d.implementation_status not in valid_dec_statuses
    )
    pol_issues = sum(
        1
        for p in all_policies
        if not (p.canonical_uid or "").strip()
        or not (p.source_name or "").strip()
        or p.status not in valid_pol_statuses
    )
    all_awards = list(session.exec(select(ProcurementAward)))
    award_fx_issues = sum(
        1
        for a in all_awards
        if (a.currency or "NGN").upper() != "NGN" and (a.fx_rate_to_ngn is None or a.fx_rate_to_ngn <= 0)
    )
    w2_total_issues = dec_issues + pol_issues + award_fx_issues
    checks.append(
        {
            "id": "decisions_policies_and_money_integrity",
            "status": "warn" if w2_total_issues > 0 else "pass",
            "detail": (
                f"{len(all_decisions)} decision(s) ({dec_issues} issue(s)), "
                f"{len(all_policies)} policy/policies ({pol_issues} issue(s)), "
                f"{award_fx_issues} non-NGN award(s) missing valid FX rate"
            ),
        }
    )

    # 17. Specialized civic verticals integrity
    _allegation_re = re.compile(
        r"\b(?:alleged|arraigned|charged|indicted|efcc\s+probe|suspect)\b",
        re.IGNORECASE,
    )
    _judgment_cite_re = re.compile(
        r"\b(?:judgment|sc/|ca/|fhc/|nicn/|appeal\s+dismissed|upheld|struck\s+out)\b",
        re.IGNORECASE,
    )
    _non_binding_dip_kinds = frozenset({"state_visit", "ministerial_meeting", "summit", "trade_delegation"})
    all_bills = list(session.exec(select(LegislativeBill)))
    all_cases = list(session.exec(select(JudicialCase)))
    all_audits = list(session.exec(select(AuditFinding)))
    all_diplomacy = list(session.exec(select(DiplomaticEngagement)))
    bad_cases = sum(
        1
        for c in all_cases
        if c.is_published_judgment
        and _allegation_re.search(f"{c.title} {c.summary or ''}")
        and not _judgment_cite_re.search(f"{c.suit_number or ''} {c.title} {c.summary or ''}")
    )
    bad_dip = sum(
        1
        for d in all_diplomacy
        if d.is_binding_agreement and d.engagement_kind in _non_binding_dip_kinds
    )
    bad_bill_prov = sum(
        1 for b in all_bills if not (b.canonical_uid or "").strip() or not (b.source_name or "").strip()
    )
    bad_audit_prov = sum(
        1 for a in all_audits if not (a.canonical_uid or "").strip() or not (a.source_name or "").strip()
    )
    w3_issues = bad_cases + bad_dip + bad_bill_prov + bad_audit_prov
    checks.append(
        {
            "id": "specialized_civic_integrity",
            "status": "warn" if w3_issues > 0 else "pass",
            "detail": (
                f"{len(all_bills)} bill(s) ({bad_bill_prov} missing prov), "
                f"{len(all_cases)} case(s) ({bad_cases} allegation flagged judgment), "
                f"{len(all_audits)} audit(s) ({bad_audit_prov} missing prov), "
                f"{len(all_diplomacy)} diplomatic ({bad_dip} visit marked binding)"
            ),
        }
    )

    overall = "fail" if any(c["status"] == "fail" for c in checks) else (
        "warn" if any(c["status"] == "warn" for c in checks) else "pass"
    )
    return {"overall": overall, "checks": checks}


def reconcile_project_guardian_issues(
    session: Session,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Safely reconcile deterministic project Guardian issues without altering conflicting statuses."""
    now_dt = _aware_utc(now) if now is not None else utcnow()
    today_date = now_dt.date()

    # 1. Backfill missing canonical_uid deterministically
    uids_backfilled = 0
    missing_uid_projects = list(
        session.exec(select(GovernmentProject).order_by(GovernmentProject.id))
    )
    for proj in missing_uid_projects:
        if (proj.canonical_uid or "").strip():
            continue
        year = (
            proj.fiscal_year
            or (proj.signed_on.year if proj.signed_on else None)
            or (proj.announced_on.year if proj.announced_on else None)
            or now_dt.year
        )
        proj.canonical_uid = generate_canonical_uid(
            session,
            commitment_kind=proj.commitment_kind,
            year=year,
        )
        session.add(proj)
        session.flush()
        uids_backfilled += 1

    # 2. Force is_binding_contract = False on mou_partner organization roles
    mou_partner_fixed = 0
    bad_mou_roles = list(
        session.exec(
            select(ProjectOrganizationRole).where(
                ProjectOrganizationRole.role == "mou_partner",
                ProjectOrganizationRole.is_binding_contract == True,  # noqa: E712
            )
        )
    )
    for role_row in bad_mou_roles:
        role_row.is_binding_contract = False
        session.add(role_row)
        mou_partner_fixed += 1

    # 3. Clear counts_toward_totals on child subprojects, supersedes targets, and converted_to_project sources
    all_projects = list(session.exec(select(GovernmentProject)))
    child_bad_ids, rel_bad_ids = _double_count_project_ids(session, all_projects)
    double_count_ids = child_bad_ids | rel_bad_ids
    double_counts_fixed = 0
    for proj in all_projects:
        if proj.id in double_count_ids and proj.counts_toward_totals:
            proj.counts_toward_totals = False
            session.add(proj)
            double_counts_fixed += 1

    # 4. Identify conflicting/ambiguous statuses to leave untouched
    _, unresolved_conflict_proj_ids = _unresolved_conflicting_events(session)
    invalid_status_proj_ids = {
        p.id
        for p in all_projects
        if p.id is not None and (p.status or "") not in _VALID_PROJECT_STATUSES
    }
    unconfirmed_proj_ids = {
        p.id
        for p in all_projects
        if p.id is not None and (p.status or "").strip().lower() == "status_unconfirmed"
    }
    escalated_project_ids = (
        unresolved_conflict_proj_ids | invalid_status_proj_ids | unconfirmed_proj_ids
    )

    # 5. Transition expired MOUs with zero converted_to_project relations to mou_expired
    converted_source_ids = {
        rel.source_project_id
        for rel in session.exec(
            select(ProjectRelation).where(
                ProjectRelation.relation_kind == "converted_to_project"
            )
        )
    }
    mous_expired = 0
    for proj in all_projects:
        if proj.id is None:
            continue
        if (
            proj.status == "mou_signed"
            and proj.mou_expires_on is not None
            and proj.mou_expires_on < today_date
            and proj.id not in converted_source_ids
            and proj.id not in escalated_project_ids
        ):
            prev_status = proj.status
            proj.status = "mou_expired"
            proj.last_verified_at = now_dt
            session.add(proj)
            session.add(
                ProjectStatusEvent(
                    project_id=proj.id,
                    event_kind="status_change",
                    from_status=prev_status,
                    to_status="mou_expired",
                    title="MOU expired without conversion to project",
                    summary=(
                        f"Automatically transitioned from mou_signed to mou_expired because "
                        f"mou_expires_on ({proj.mou_expires_on.isoformat()}) elapsed before "
                        f"{today_date.isoformat()} with no converted_to_project relation."
                    ),
                    event_date=today_date,
                    published_at=now_dt,
                    source_name="Guardian Automated Reconciliation",
                    verification_status="verified_documentary",
                    confidence=1.0,
                    created_at=now_dt,
                )
            )
            mous_expired += 1

    session.commit()
    return {
        "uids_backfilled": uids_backfilled,
        "mou_partner_fixed": mou_partner_fixed,
        "double_counts_fixed": double_counts_fixed,
        "mous_expired": mous_expired,
        "escalated_conflicts": len(escalated_project_ids),
    }
