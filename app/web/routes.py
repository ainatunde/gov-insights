"""Public & admin server-rendered web routes for Gov Insights."""
from __future__ import annotations

import json
import math
import xml.etree.ElementTree as ET
from datetime import date, datetime, timezone
from email.utils import format_datetime
from pathlib import Path
from urllib.parse import quote_plus

from fastapi import APIRouter, Depends, Form, Header, HTTPException, Query, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from sqlalchemy import func
from sqlmodel import Session, select

from app.alerts.service import (
    process_alert_retries,
    subscribe_official,
    subscribe_watchlist,
    unsubscribe_by_token,
)
from app.analytics.coverage import national_coverage_report
from app.analytics.finance import (
    contractor_profile_summary,
    follow_the_money_chain,
    public_finance_summary,
    region_intelligence_profile,
)
from app.analytics.intelligence import ask_gov_insights, weekly_governance_changes
from app.analytics.velocity import trending_officials
from app.auth.entitlements import (
    PRO_COOKIE_NAME,
    create_subscriber_key,
    features_for,
    hash_subscriber_key,
    resolve_plan_tier,
)
from app.auth.service import ADMIN_COOKIE_NAME, require_admin, verify_admin_key
from app.config import get_settings
from app.corrections.service import review_correction, submit_correction
from app.curation.bulk_import import import_officials_csv
from app.curation.enrichment_queue import discover_enrichment_gaps, process_enrichment_queue
from app.curation.official_sources import ingest_inec_officials_csv
from app.curation.pipeline import run_all_curation
from app.curation.public_finance import (
    ingest_budgets_csv,
    ingest_election_results_csv,
    ingest_procurement_csv,
    ingest_projects_csv,
)
from app.curation.wikidata_officials import sync_wikidata_batch
from app.curation.worldbank import ingest_worldbank_indicators, ingest_worldbank_nigeria_projects
from app.database import get_session
from app.documents.service import source_health_summary
from app.embeddings.client import get_embedding_client
from app.embeddings.jobs import index_missing_embeddings
from app.governance.decisions import upsert_government_decision
from app.governance.policies import regulatory_change_monitor, upsert_policy_regulation
from app.governance.specialized import (
    diplomatic_country_profiles,
    regional_indicators_comparison,
    upsert_audit_finding,
    upsert_judicial_case,
    upsert_legislative_bill,
)
from app.tasks import enqueue_or_run, run_documents_rss_and_recheck_task
from app.guardian.checks import reconcile_project_guardian_issues, run_all_checks
from app.media.store import file_for
from app.models import (
    AUDIT_FOLLOWUP_STATUSES,
    AUDIT_OVERSIGHT_BODIES,
    BILL_CHAMBERS,
    BILL_STAGES,
    DECISION_IMPLEMENTATION_STATUSES,
    DECISION_KINDS,
    DIPLOMATIC_ENGAGEMENT_KINDS,
    DOCUMENT_KINDS,
    DOCUMENT_STATUSES,
    ORG_TYPES,
    POLICY_KINDS,
    POLICY_STATUSES,
    ActivityEvent,
    AdminRegion,
    AlertEvent,
    AlertSubscription,
    AuditFinding,
    BudgetAllocation,
    Correction,
    CuratedItem,
    CuratedItemOfficial,
    DiplomaticEngagement,
    DocumentEntityLink,
    DocumentVersion,
    EducationRecord,
    GeneratedReport,
    GkgArticle,
    GkgArticleOfficial,
    GovernmentDecision,
    GovernmentProject,
    Institution,
    JudicialCase,
    LegislativeBill,
    OfficeMove,
    Official,
    OfficialRelation,
    OperationalRun,
    PartyMembership,
    PolicyRegulation,
    Position,
    ProcurementAward,
    ProjectMonitoringRun,
    ProjectOfficialAttribution,
    ProjectOrganizationRole,
    ProjectRelation,
    ProjectStatusEvent,
    ProInquiry,
    PROJECT_COMMITMENT_KINDS,
    PROJECT_STATUSES,
    PublicDocument,
    Source,
    SubscriberKey,
    utcnow,
)
from app.people.merge import MergeError, merge_officials
from app.people.moves import MoveError, approve_move, reject_move
from app.people.normalize import normalize_name, official_slug, strip_honorifics
from app.people.succession import predecessors_and_successors, reconcile_seat_statuses, seat_coverage_summary, seat_timeline, vacant_seats
from app.people.temporal import current_clause, judicial_retirement_alerts, reconcile as reconcile_temporal
from app.projects.insights import projects_intelligence_insights
from app.projects.monitor import discover_project_monitoring_tasks, run_project_followup_batch
from app.projects.registry import project_financial_breakdown
from app.relationships.graph import ego_network, find_paths, shared_connections
from app.relationships.inference import reconcile_relationships, relation_key
from app.reports.generator import (
    REPORT_CATALOG,
    generate_report_pdf,
    generate_scheduled_reports,
    required_feature_for_report,
)
from app.web.export import (
    export_audits_csv,
    export_bills_csv,
    export_decisions_csv,
    export_follow_the_money_json,
    export_judiciary_csv,
    export_lgas_csv,
    export_officials_csv,
    export_policies_csv,
    export_projects_csv,
)
from app.web.ratelimit import rate_limit
from app.web.sharedcache import bump_generation

TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

router = APIRouter(tags=["web"])

PAGE_SIZE = 24

BRANCH_CHOICES = [
    ("", "All branches"),
    ("executive", "Executive"),
    ("legislative", "National / State Assembly"),
    ("judicial", "Judiciary (Courts)"),
    ("local_government", "Local Governments (774 LGAs)"),
    ("agency", "Federal & State Agencies"),
    ("party", "Political Parties"),
]

INSTITUTION_KIND_CHOICES = [
    ("", "All kinds"),
    ("ministry", "Ministries & Executive"),
    ("legislature", "Legislatures"),
    ("judiciary", "Courts & Judiciary"),
    ("state_government", "State Governments"),
    ("local_government", "Local Government Councils"),
    ("agency", "Agencies & Commissions"),
    ("company", "Companies & Contractors"),
    ("dfi", "Development Finance Institutions"),
    ("foreign_government", "Foreign Governments"),
    ("sovereign_fund", "Sovereign Wealth Funds"),
    ("consortium", "Consortia & Joint Ventures"),
    ("international_body", "International Organisations"),
    ("ngo", "NGOs & Civil Society"),
    ("political_party", "Political Parties"),
    ("law_school", "Nigerian Law School"),
    ("university", "Universities"),
    ("school", "Secondary Schools"),
    ("military_academy", "Military & Policy Academies"),
]


def _xml_text(value: str | None) -> str:
    return (value or "").replace("\x00", "")


@router.get("/media/img/{filename}")
def serve_stored_image(filename: str):
    path = file_for(filename)
    if not path:
        return Response(status_code=404)
    return Response(
        content=path.read_bytes(),
        media_type="image/webp",
        headers={"Cache-Control": "public, max-age=31536000, immutable"},
    )


@router.get("/export/officials.csv")
def download_officials_csv(session: Session = Depends(get_session)):
    return Response(
        content=export_officials_csv(session),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="gov-insights-officials.csv"'},
    )


@router.get("/export/judiciary.csv")
def download_judiciary_csv(session: Session = Depends(get_session)):
    return Response(
        content=export_judiciary_csv(session),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="gov-insights-judiciary.csv"'},
    )


@router.get("/export/local-governments.csv")
def download_lgas_csv(session: Session = Depends(get_session)):
    return Response(
        content=export_lgas_csv(session),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="gov-insights-nigeria-774-lgas.csv"'},
    )


@router.get("/export/projects.csv")
def download_projects_csv(session: Session = Depends(get_session)):
    return Response(
        content=export_projects_csv(session),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="gov-insights-projects.csv"'},
    )


@router.get("/export/decisions.csv")
def download_decisions_csv(session: Session = Depends(get_session)):
    return Response(
        content=export_decisions_csv(session),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="gov-insights-decisions.csv"'},
    )


@router.get("/export/policies.csv")
def download_policies_csv(session: Session = Depends(get_session)):
    return Response(
        content=export_policies_csv(session),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="gov-insights-policies.csv"'},
    )


@router.get("/export/bills.csv")
def download_bills_csv(session: Session = Depends(get_session)):
    return Response(
        content=export_bills_csv(session),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="gov-insights-bills.csv"'},
    )


@router.get("/export/audits.csv")
def download_audits_csv(session: Session = Depends(get_session)):
    return Response(
        content=export_audits_csv(session),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="gov-insights-audits.csv"'},
    )


@router.get("/export/follow-the-money.json")
def download_follow_the_money_json(session: Session = Depends(get_session)):
    return Response(
        content=export_follow_the_money_json(session),
        media_type="application/json; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="gov-insights-follow-the-money.json"'},
    )


@router.get("/search", response_class=HTMLResponse)
def web_search(
    request: Request,
    q: str = Query(default=""),
    tab: str = Query(default="all"),
    session: Session = Depends(get_session),
):
    clean_q = q.strip()
    valid_tabs = (
        "all",
        "officials",
        "institutions",
        "projects",
        "decisions",
        "policies",
        "documents",
        "bills",
        "cases",
        "audits",
        "diplomacy",
        "regions",
    )
    selected_tab = tab.strip() if tab.strip() in valid_tabs else "all"
    empty_results: dict[str, list] = {k: [] for k in valid_tabs if k != "all"}
    if not clean_q:
        counts = {k: 0 for k in empty_results}
        counts["total"] = 0
        return templates.TemplateResponse(
            request,
            "search.html",
            {
                "title": "Unified Search — Gov Insights",
                "active_nav": "",
                "q": "",
                "selected_tab": selected_tab,
                "results": empty_results,
                "counts": counts,
            },
        )

    like = f"%{clean_q}%"
    results = {
        "officials": list(
            session.exec(
                select(Official)
                .where(Official.active == True, Official.publication_status == "verified", Official.name.ilike(like))  # noqa: E712
                .limit(20)
            )
        ),
        "institutions": list(session.exec(select(Institution).where(Institution.name.ilike(like)).limit(20))),
        "projects": list(
            session.exec(
                select(GovernmentProject)
                .where(
                    GovernmentProject.publication_status == "verified",
                    (GovernmentProject.title.ilike(like) | GovernmentProject.aliases_json.ilike(like)),
                )
                .limit(20)
            )
        ),
        "decisions": list(
            session.exec(
                select(GovernmentDecision)
                .where(
                    GovernmentDecision.publication_status == "verified",
                    (GovernmentDecision.title.ilike(like) | GovernmentDecision.summary.ilike(like)),
                )
                .limit(20)
            )
        ),
        "policies": list(
            session.exec(
                select(PolicyRegulation)
                .where(
                    PolicyRegulation.publication_status == "verified",
                    (
                        PolicyRegulation.title.ilike(like)
                        | PolicyRegulation.what_changed.ilike(like)
                        | PolicyRegulation.reference_code.ilike(like)
                    ),
                )
                .limit(20)
            )
        ),
        "documents": list(
            session.exec(
                select(PublicDocument)
                .where(
                    PublicDocument.publication_status == "verified",
                    (PublicDocument.title.ilike(like) | PublicDocument.summary.ilike(like)),
                )
                .limit(20)
            )
        ),
        "bills": list(
            session.exec(
                select(LegislativeBill)
                .where(
                    LegislativeBill.publication_status == "verified",
                    (LegislativeBill.title.ilike(like) | LegislativeBill.bill_number.ilike(like)),
                )
                .limit(20)
            )
        ),
        "cases": list(
            session.exec(
                select(JudicialCase)
                .where(
                    JudicialCase.publication_status == "verified",
                    (JudicialCase.title.ilike(like) | JudicialCase.suit_number.ilike(like)),
                )
                .limit(20)
            )
        ),
        "audits": list(
            session.exec(
                select(AuditFinding)
                .where(
                    AuditFinding.publication_status == "verified",
                    (AuditFinding.title.ilike(like) | AuditFinding.summary.ilike(like)),
                )
                .limit(20)
            )
        ),
        "diplomacy": list(
            session.exec(
                select(DiplomaticEngagement)
                .where(
                    DiplomaticEngagement.publication_status == "verified",
                    (
                        DiplomaticEngagement.title.ilike(like)
                        | DiplomaticEngagement.partner_country_code.ilike(like)
                    ),
                )
                .limit(20)
            )
        ),
        "regions": list(session.exec(select(AdminRegion).where(AdminRegion.name.ilike(like)).limit(20))),
    }
    counts = {k: len(v) for k, v in results.items()}
    counts["total"] = sum(counts.values())
    return templates.TemplateResponse(
        request,
        "search.html",
        {
            "title": f"Search: {clean_q} — Gov Insights",
            "active_nav": "",
            "q": clean_q,
            "selected_tab": selected_tab,
            "results": results,
            "counts": counts,
        },
    )


@router.get("/", response_class=HTMLResponse)
def home_page(request: Request, q: str = Query(default=""), session: Session = Depends(get_session)):
    stats = {
        "officials_count": session.exec(
            select(func.count(Official.id)).where(Official.publication_status == "verified")
        ).one(),
        "institutions_count": session.exec(select(func.count(Institution.id))).one(),
        "lga_count": session.exec(select(func.count(AdminRegion.id)).where(AdminRegion.kind == "lga")).one(),
        "courts_count": session.exec(select(func.count(Institution.id)).where(Institution.kind == "judiciary")).one(),
        "moves_count": session.exec(select(func.count(OfficeMove.id)).where(OfficeMove.status == "approved")).one(),
        "relations_count": session.exec(
            select(func.count(OfficialRelation.id)).where(OfficialRelation.status == "shown")
        ).one(),
        "news_count": session.exec(select(func.count(CuratedItem.id))).one(),
    }

    moves_rows = list(
        session.exec(select(OfficeMove).where(OfficeMove.status == "approved").order_by(OfficeMove.id.desc()).limit(8))
    )
    off_map = {o.id: o for o in session.exec(select(Official))}
    inst_map = {i.id: i for i in session.exec(select(Institution))}
    recent_moves = [
        {"move": m, "official": off_map.get(m.official_id), "institution": inst_map.get(m.to_institution_id)}
        for m in moves_rows
    ]

    recent_news = list(session.exec(select(CuratedItem).order_by(CuratedItem.id.desc()).limit(10)))
    recent_gdelt = list(session.exec(select(GkgArticle).order_by(GkgArticle.id.desc()).limit(6)))
    trending = trending_officials(session, days=7, limit=8)

    featured_raw = list(
        session.exec(
            select(Official)
            .where(Official.active == True, Official.publication_status == "verified")
            .order_by(Official.id.desc())
            .limit(8)
        )
    )
    cur_pos_by_off: dict[int, list[dict]] = {}
    if featured_raw:
        f_ids = [o.id for o in featured_raw if o.id is not None]
        for p in session.exec(select(Position).where(Position.official_id.in_(f_ids), current_clause())):
            cur_pos_by_off.setdefault(p.official_id, []).append(
                {"position": p, "institution": inst_map.get(p.institution_id)}
            )
    featured_officials = [{"official": o, "current_positions": cur_pos_by_off.get(o.id, [])} for o in featured_raw]

    all_verified_projects = list(
        session.exec(select(GovernmentProject).where(GovernmentProject.publication_status == "verified"))
    )
    ftm_totals = follow_the_money_chain(session)
    doc_health = source_health_summary(session)
    intel_pulse = {
        "projects_count": len(all_verified_projects),
        "secured_ngn": ftm_totals["stages"]["projects"]["financing_secured"],
        "decisions_count": session.exec(
            select(func.count(GovernmentDecision.id)).where(GovernmentDecision.publication_status == "verified")
        ).one(),
        "policies_count": session.exec(
            select(func.count(PolicyRegulation.id)).where(PolicyRegulation.publication_status == "verified")
        ).one(),
        "documents_count": doc_health["total_documents"],
        "healthy_sources": doc_health["healthy_sources"],
        "total_sources": doc_health["total_sources"],
        "bills_count": session.exec(
            select(func.count(LegislativeBill.id)).where(LegislativeBill.publication_status == "verified")
        ).one(),
        "audits_count": session.exec(
            select(func.count(AuditFinding.id)).where(AuditFinding.publication_status == "verified")
        ).one(),
        "latest_decisions": list(
            session.exec(
                select(GovernmentDecision)
                .where(GovernmentDecision.publication_status == "verified")
                .order_by(GovernmentDecision.decision_date.desc(), GovernmentDecision.id.desc())
                .limit(4)
            )
        ),
        "latest_policies": list(
            session.exec(
                select(PolicyRegulation)
                .where(PolicyRegulation.publication_status == "verified")
                .order_by(PolicyRegulation.announced_on.desc(), PolicyRegulation.id.desc())
                .limit(4)
            )
        ),
    }

    return templates.TemplateResponse(
        request,
        "home.html",
        {
            "title": "Gov Insights — Nigerian Officials, Judiciary & 774 LGAs",
            "og_title": "Gov Insights — Nigerian Political & Civic Intelligence",
            "og_description": "Track Nigerian politicians, judges, and 774 LGA officials — current offices, career timelines, and verified connections.",
            "active_nav": "home",
            "stats": stats,
            "intel_pulse": intel_pulse,
            "recent_moves": recent_moves,
            "recent_news": recent_news,
            "recent_gdelt": recent_gdelt,
            "trending": trending,
            "featured_officials": featured_officials,
            "q": q,
        },
    )


@router.get("/officials", response_class=HTMLResponse)
def officials_directory(
    request: Request,
    q: str = Query(default=""),
    branch: str = Query(default=""),
    status_filter: str = Query(default="all"),
    state_slug: str = Query(default=""),
    page: int = Query(default=1, ge=1),
    session: Session = Depends(get_session),
):
    stmt = select(Official).where(
        Official.active == True,
        Official.publication_status == "verified",
    )
    if q.strip():
        like = f"%{q.strip()}%"
        stmt = stmt.where(
            Official.name.ilike(like) | Official.hometown.ilike(like) | Official.summary.ilike(like)
        )
    if state_slug.strip():
        st = session.exec(select(AdminRegion).where(AdminRegion.slug == state_slug.strip())).first()
        if st:
            stmt = stmt.where(Official.state_region_id == st.id)

    rows = list(session.exec(stmt.order_by(Official.name)))
    all_positions = list(session.exec(select(Position)))
    inst_map = {i.id: i for i in session.exec(select(Institution))}
    region_map = {r.id: r for r in session.exec(select(AdminRegion))}

    current_by_off: dict[int, list[dict]] = {}
    branch_match: set[int] = set()
    for p in all_positions:
        if p.ended_on is None and p.temporal_status == "current":
            current_by_off.setdefault(p.official_id, []).append(
                {"position": p, "institution": inst_map.get(p.institution_id)}
            )
            if branch and p.branch == branch:
                branch_match.add(p.official_id)
        elif branch and p.branch == branch:
            branch_match.add(p.official_id)

    filtered = []
    for o in rows:
        if branch and o.id not in branch_match:
            continue
        has_current = bool(current_by_off.get(o.id))
        if status_filter == "current" and not has_current:
            continue
        if status_filter == "former" and has_current:
            continue
        st_reg = region_map.get(o.state_region_id) if o.state_region_id else None
        lga_reg = region_map.get(o.lga_region_id) if o.lga_region_id else None
        filtered.append(
            {
                "official": o,
                "current_positions": current_by_off.get(o.id, []),
                "state_name": st_reg.name if st_reg else None,
                "lga_name": lga_reg.name if lga_reg else None,
            }
        )

    total = len(filtered)
    total_pages = max(1, math.ceil(total / PAGE_SIZE))
    safe_page = min(page, total_pages)
    start = (safe_page - 1) * PAGE_SIZE
    paged = filtered[start : start + PAGE_SIZE]

    states = sorted([r for r in region_map.values() if r.kind == "state"], key=lambda r: r.name)
    return templates.TemplateResponse(
        request,
        "officials.html",
        {
            "title": "Officials Directory — Gov Insights",
            "active_nav": "officials",
            "officials": paged,
            "page": safe_page,
            "per_page": PAGE_SIZE,
            "total": total,
            "total_pages": total_pages,
            "q": q,
            "branch": branch,
            "status_filter": status_filter,
            "state_slug": state_slug,
            "states": states,
            "branches": BRANCH_CHOICES,
        },
    )


@router.get("/officials/{slug}", response_class=HTMLResponse)
def official_detail(
    request: Request,
    slug: str,
    hops: int = Query(default=1, ge=1, le=2),
    alert_saved: int = Query(default=0),
    correction_saved: int = Query(default=0),
    session: Session = Depends(get_session),
):
    official = session.exec(
        select(Official).where(
            Official.slug == slug,
            Official.active == True,
            Official.publication_status == "verified",
        )
    ).first()
    if not official or official.id is None:
        return templates.TemplateResponse(
            request,
            "error.html",
            {"title": "Not Found", "status_code": 404, "message": f"Official '{slug}' not found."},
            status_code=404,
        )

    state = session.get(AdminRegion, official.state_region_id) if official.state_region_id else None
    lga = session.get(AdminRegion, official.lga_region_id) if official.lga_region_id else None

    positions = list(session.exec(select(Position).where(Position.official_id == official.id)))
    edus = list(session.exec(select(EducationRecord).where(EducationRecord.official_id == official.id)))
    acts_raw = list(
        session.exec(select(ActivityEvent).where(ActivityEvent.official_id == official.id).order_by(ActivityEvent.id.desc()))
    )
    inst_ids = (
        {p.institution_id for p in positions}
        | {e.institution_id for e in edus}
        | {a.institution_id for a in acts_raw if a.institution_id}
    )
    inst_map = (
        {i.id: i for i in session.exec(select(Institution).where(Institution.id.in_(list(inst_ids))))}
        if inst_ids
        else {}
    )

    current_positions = []
    past_positions = []
    unknown_positions = []
    succession_by_pos: dict[int, dict] = {}
    for p in sorted(positions, key=lambda x: (x.started_on or utcnow().date()), reverse=True):
        entry = {"position": p, "institution": inst_map.get(p.institution_id)}
        if p.id is not None and p.seat_slug:
            succ = predecessors_and_successors(session, p)
            if succ:
                succession_by_pos[p.id] = succ
        if p.ended_on is None and p.temporal_status == "current":
            current_positions.append(entry)
        elif p.temporal_status == "unknown":
            unknown_positions.append(entry)
        else:
            past_positions.append(entry)

    educations = [{"edu": e, "institution": inst_map.get(e.institution_id)} for e in edus]
    party_history = list(
        session.exec(select(PartyMembership).where(PartyMembership.official_id == official.id).order_by(PartyMembership.id.desc()))
    )
    activities = [{"event": a, "institution": inst_map.get(a.institution_id) if a.institution_id else None} for a in acts_raw]
    network = ego_network(session, official.id, max_hops=hops)

    item_links = list(session.exec(select(CuratedItemOfficial).where(CuratedItemOfficial.official_id == official.id)))
    item_ids = [lnk.item_id for lnk in item_links]
    news_items = (
        list(session.exec(select(CuratedItem).where(CuratedItem.id.in_(item_ids)).order_by(CuratedItem.id.desc()).limit(15)))
        if item_ids
        else []
    )
    gkg_links = list(session.exec(select(GkgArticleOfficial).where(GkgArticleOfficial.official_id == official.id)))
    gkg_ids = [lnk.article_id for lnk in gkg_links]
    gdelt_articles = (
        list(session.exec(select(GkgArticle).where(GkgArticle.id.in_(gkg_ids)).order_by(GkgArticle.id.desc()).limit(10)))
        if gkg_ids
        else []
    )
    sentiment_summary = {
        "positive": sum(1 for n in news_items if n.sentiment_label == "positive"),
        "neutral": sum(1 for n in news_items if n.sentiment_label == "neutral"),
        "negative": sum(1 for n in news_items if n.sentiment_label == "negative"),
        "total": len(news_items),
    }

    og_desc = official.summary or f"Source-attributed profile, career history, and relationships for {official.name}."
    attr_rows = list(
        session.exec(
            select(ProjectOfficialAttribution)
            .where(ProjectOfficialAttribution.official_id == official.id)
            .order_by(ProjectOfficialAttribution.event_date.desc(), ProjectOfficialAttribution.id.desc())
        )
    )
    proj_ids = [a.project_id for a in attr_rows]
    proj_map = (
        {
            p.id: p
            for p in session.exec(
                select(GovernmentProject).where(
                    GovernmentProject.id.in_(proj_ids),
                    GovernmentProject.publication_status == "verified",
                )
            )
        }
        if proj_ids
        else {}
    )
    project_attributions = [
        {"attr": a, "project": proj_map[a.project_id]}
        for a in attr_rows
        if a.project_id in proj_map
    ]
    return templates.TemplateResponse(
        request,
        "official_detail.html",
        {
            "title": f"{official.name} — Gov Insights",
            "og_title": f"{official.name} — Gov Insights Nigeria",
            "og_description": og_desc[:200],
            "active_nav": "officials",
            "official": official,
            "state": state,
            "lga": lga,
            "sponsored_bills": list(
                session.exec(
                    select(LegislativeBill)
                    .where(
                        LegislativeBill.sponsor_official_id == official.id,
                        LegislativeBill.publication_status == "verified",
                    )
                    .order_by(LegislativeBill.last_action_on.desc(), LegislativeBill.id.desc())
                    .limit(20)
                )
            )
            if official.id is not None
            else [],
            "presided_cases": list(
                session.exec(
                    select(JudicialCase)
                    .where(
                        JudicialCase.presiding_judge_id == official.id,
                        JudicialCase.publication_status == "verified",
                    )
                    .order_by(JudicialCase.decided_on.desc(), JudicialCase.id.desc())
                    .limit(20)
                )
            )
            if official.id is not None
            else [],
            "issued_decisions": list(
                session.exec(
                    select(GovernmentDecision)
                    .where(
                        GovernmentDecision.official_id == official.id,
                        GovernmentDecision.publication_status == "verified",
                    )
                    .order_by(GovernmentDecision.decision_date.desc(), GovernmentDecision.id.desc())
                    .limit(20)
                )
            )
            if official.id is not None
            else [],
            "diplomatic_engagements": list(
                session.exec(
                    select(DiplomaticEngagement)
                    .where(
                        DiplomaticEngagement.lead_official_id == official.id,
                        DiplomaticEngagement.publication_status == "verified",
                    )
                    .order_by(DiplomaticEngagement.engaged_on.desc(), DiplomaticEngagement.id.desc())
                    .limit(20)
                )
            )
            if official.id is not None
            else [],
            "current_positions": current_positions,
            "past_positions": past_positions,
            "unknown_positions": unknown_positions,
            "succession_by_pos": succession_by_pos,
            "educations": educations,
            "party_history": party_history,
            "activities": activities,
            "project_attributions": project_attributions,
            "network": network,
            "max_hops": hops,
            "news_items": news_items,
            "gdelt_articles": gdelt_articles,
            "sentiment_summary": sentiment_summary,
            "alert_saved": bool(alert_saved),
            "correction_saved": bool(correction_saved),
        },
    )


@router.post("/officials/{slug}/follow")
def official_follow_post(
    slug: str,
    email: str = Form(default=""),
    keyword: str = Form(default=""),
    _: None = Depends(rate_limit("follow")),
    session: Session = Depends(get_session),
):
    official = session.exec(
        select(Official).where(
            Official.slug == slug,
            Official.active == True,
            Official.publication_status == "verified",
        )
    ).first()
    if not official or official.id is None:
        return RedirectResponse("/officials", status_code=303)
    if email.strip():
        subscribe_official(session, official_id=official.id, email=email, keyword=keyword)
    return RedirectResponse(f"/officials/{slug}?alert_saved=1", status_code=303)


@router.post("/officials/{slug}/correction")
def official_correction_post(
    slug: str,
    claim_summary: str = Form(...),
    correction_text: str = Form(...),
    evidence_url: str = Form(default=""),
    submitter_name: str = Form(default=""),
    submitter_email: str = Form(default=""),
    _: None = Depends(rate_limit("correction")),
    session: Session = Depends(get_session),
):
    official = session.exec(
        select(Official).where(
            Official.slug == slug,
            Official.active == True,
            Official.publication_status == "verified",
        )
    ).first()
    if not official or official.id is None:
        return RedirectResponse("/officials", status_code=303)
    submit_correction(
        session,
        official_id=official.id,
        claim_summary=claim_summary,
        correction_text=correction_text,
        evidence_url=evidence_url,
        submitter_name=submitter_name,
        submitter_email=submitter_email,
    )
    return RedirectResponse(f"/officials/{slug}?correction_saved=1", status_code=303)


@router.get("/judiciary", response_class=HTMLResponse)
def judiciary_directory(
    request: Request,
    court: str = Query(default=""),
    session: Session = Depends(get_session),
):
    courts_raw = list(session.exec(select(Institution).where(Institution.kind == "judiciary").order_by(Institution.name)))
    regions = {r.id: r for r in session.exec(select(AdminRegion))}
    officials = {o.id: o for o in session.exec(select(Official).where(Official.publication_status == "verified"))}
    court_ids = [c.id for c in courts_raw if c.id is not None]
    positions = list(session.exec(select(Position).where(Position.institution_id.in_(court_ids)))) if court_ids else []

    by_court: dict[int, list[Position]] = {}
    for p in positions:
        by_court.setdefault(p.institution_id, []).append(p)

    courts = []
    selected_court = None
    for c in courts_raw:
        if court and c.slug == court:
            selected_court = c
        plist = by_court.get(c.id, [])
        cur_judges = [
            {"official": officials[p.official_id], "position": p}
            for p in plist
            if p.ended_on is None and p.temporal_status == "current" and p.official_id in officials
        ]
        past_count = sum(1 for p in plist if p.ended_on is not None or p.temporal_status in ("former", "historical"))
        state_name = regions[c.region_id].name if c.region_id and c.region_id in regions else "Federal"
        courts.append(
            {
                "institution": c,
                "state_name": state_name,
                "current_judges": cur_judges,
                "past_count": past_count,
            }
        )

    if selected_court:
        courts = [c for c in courts if c["institution"].id == selected_court.id]

    law_edges = list(
        session.exec(
            select(OfficialRelation).where(
                OfficialRelation.relation == "same_law_school_cohort",
                OfficialRelation.status == "shown",
            ).limit(12)
        )
    )
    law_school_cohorts = [
        {
            "relation": e,
            "official_a": officials.get(e.official_a_id),
            "official_b": officials.get(e.official_b_id),
        }
        for e in law_edges
        if e.official_a_id in officials and e.official_b_id in officials
    ]

    return templates.TemplateResponse(
        request,
        "judiciary.html",
        {
            "title": "Nigerian Judiciary & Courts — Gov Insights",
            "active_nav": "judiciary",
            "courts": courts,
            "selected_court": selected_court,
            "retirement_alerts": judicial_retirement_alerts(session),
            "law_school_cohorts": law_school_cohorts,
            "judicial_cases": [
                {
                    "case": jc,
                    "court_name": (
                        session.get(Institution, jc.court_institution_id).name
                        if jc.court_institution_id is not None and session.get(Institution, jc.court_institution_id) is not None
                        else ""
                    ),
                }
                for jc in session.exec(
                    select(JudicialCase)
                    .where(JudicialCase.publication_status == "verified")
                    .order_by(JudicialCase.decided_on.desc(), JudicialCase.id.desc())
                    .limit(50)
                )
            ],
        },
    )


@router.get("/local-governments", response_class=HTMLResponse)
def local_governments_explorer(
    request: Request,
    zone: str = Query(default=""),
    state: str = Query(default=""),
    session: Session = Depends(get_session),
):
    all_regions = list(session.exec(select(AdminRegion).order_by(AdminRegion.name)))
    zones = [r for r in all_regions if r.kind == "zone"]
    states_all = [r for r in all_regions if r.kind == "state"]

    selected_zone = zone.strip()
    if selected_zone:
        zone_obj = next((z for z in zones if z.slug == selected_zone), None)
        states = [s for s in states_all if zone_obj and s.parent_id == zone_obj.id]
    else:
        states = states_all

    selected_state = next((s for s in states_all if s.slug == state.strip()), None) or (states[0] if states else None)
    total_lga_count = sum(1 for r in all_regions if r.kind == "lga")

    lgas = []
    if selected_state:
        lga_regions = [r for r in all_regions if r.kind == "lga" and r.parent_id == selected_state.id]
        lga_ids = [r.id for r in lga_regions if r.id is not None]
        councils = {
            i.region_id: i
            for i in session.exec(
                select(Institution).where(Institution.kind == "local_government", Institution.region_id.in_(lga_ids))
            )
        } if lga_ids else {}
        council_ids = [c.id for c in councils.values() if c.id is not None]
        officials = {o.id: o for o in session.exec(select(Official).where(Official.publication_status == "verified"))}
        cur_positions = list(
            session.exec(select(Position).where(Position.institution_id.in_(council_ids), current_clause()))
        ) if council_ids else []
        pos_by_inst: dict[int, list[dict]] = {}
        for p in cur_positions:
            if p.official_id in officials:
                pos_by_inst.setdefault(p.institution_id, []).append(
                    {"official": officials[p.official_id], "position": p}
                )
        natives_count_map: dict[int, int] = {}
        for o in officials.values():
            if o.lga_region_id:
                natives_count_map[o.lga_region_id] = natives_count_map.get(o.lga_region_id, 0) + 1

        for r in lga_regions:
            inst = councils.get(r.id)
            lgas.append(
                {
                    "region": r,
                    "institution": inst,
                    "current_leaders": pos_by_inst.get(inst.id, []) if inst else [],
                    "natives_count": natives_count_map.get(r.id, 0),
                }
            )

    lga_map_counts: dict[str, int] = {}
    all_states_for_map = list(session.exec(select(AdminRegion).where(AdminRegion.kind == "state")))
    all_lgas_for_map = list(session.exec(select(AdminRegion).where(AdminRegion.kind == "lga")))
    state_slug_by_id = {st.id: st.slug for st in all_states_for_map if st.id is not None}
    for lr in all_lgas_for_map:
        st_slug = state_slug_by_id.get(lr.parent_id) if lr.parent_id is not None else None
        if st_slug:
            lga_map_counts[st_slug] = lga_map_counts.get(st_slug, 0) + 1

    return templates.TemplateResponse(
        request,
        "local_governments.html",
        {
            "title": "Nigeria 774 Local Governments — Gov Insights",
            "active_nav": "lgas",
            "zones": zones,
            "states": states,
            "selected_zone": selected_zone,
            "selected_state": selected_state,
            "lgas": lgas,
            "total_lga_count": total_lga_count,
            "map_counts": lga_map_counts,
            "map_base_url": "/regions/",
            "map_title": "Nigeria 774 LGAs Distribution by State & FCT",
        },
    )


@router.get("/institutions", response_class=HTMLResponse)
def institutions_directory(
    request: Request,
    kind: str = Query(default=""),
    q: str = Query(default=""),
    page: int = Query(default=1, ge=1),
    session: Session = Depends(get_session),
):
    stmt = select(Institution).where(Institution.active == True)
    if kind.strip():
        stmt = stmt.where(Institution.kind == kind.strip())
    if q.strip():
        stmt = stmt.where(Institution.name.ilike(f"%{q.strip()}%"))
    all_items = list(session.exec(stmt.order_by(Institution.name)))
    total = len(all_items)
    total_pages = max(1, math.ceil(total / PAGE_SIZE))
    safe_page = min(page, total_pages)
    start = (safe_page - 1) * PAGE_SIZE
    items = all_items[start : start + PAGE_SIZE]
    return templates.TemplateResponse(
        request,
        "institutions.html",
        {
            "title": "Institutions, Courts & Schools — Gov Insights",
            "active_nav": "institutions",
            "institutions": items,
            "page": safe_page,
            "per_page": PAGE_SIZE,
            "total": total,
            "total_pages": total_pages,
            "kind": kind,
            "q": q,
            "kinds": INSTITUTION_KIND_CHOICES,
        },
    )


@router.get("/institutions/{slug}", response_class=HTMLResponse)
def institution_detail(request: Request, slug: str, session: Session = Depends(get_session)):
    inst = session.exec(select(Institution).where(Institution.slug == slug)).first()
    if not inst or inst.id is None:
        return templates.TemplateResponse(
            request,
            "error.html",
            {"title": "Not Found", "status_code": 404, "message": f"Institution '{slug}' not found."},
            status_code=404,
        )

    region = session.get(AdminRegion, inst.region_id) if inst.region_id else None
    officials = {o.id: o for o in session.exec(select(Official).where(Official.publication_status == "verified"))}
    positions = list(session.exec(select(Position).where(Position.institution_id == inst.id)))
    current_positions = [
        {"position": p, "official": officials[p.official_id]}
        for p in positions
        if p.ended_on is None and p.temporal_status == "current" and p.official_id in officials
    ]
    past_positions = [
        {"position": p, "official": officials[p.official_id]}
        for p in positions
        if (p.ended_on is not None or p.temporal_status in ("former", "historical")) and p.official_id in officials
    ]
    alumni = [
        {"edu": e, "official": officials[e.official_id]}
        for e in session.exec(select(EducationRecord).where(EducationRecord.institution_id == inst.id))
        if e.official_id in officials
    ]
    moves_raw = list(
        session.exec(
            select(OfficeMove)
            .where(OfficeMove.to_institution_id == inst.id, OfficeMove.status == "approved")
            .order_by(OfficeMove.id.desc())
            .limit(20)
        )
    )
    recent_moves = [{"move": m, "official": officials.get(m.official_id)} for m in moves_raw]

    org_role_rows = list(
        session.exec(select(ProjectOrganizationRole).where(ProjectOrganizationRole.institution_id == inst.id))
    )
    direct_projs = list(
        session.exec(
            select(GovernmentProject).where(
                GovernmentProject.institution_id == inst.id,
                GovernmentProject.publication_status == "verified",
            )
        )
    )
    role_proj_ids = [r.project_id for r in org_role_rows]
    role_proj_map = (
        {
            p.id: p
            for p in session.exec(
                select(GovernmentProject).where(
                    GovernmentProject.id.in_(role_proj_ids),
                    GovernmentProject.publication_status == "verified",
                )
            )
        }
        if role_proj_ids
        else {}
    )
    seen_pids: set[int] = set()
    org_projects: list[dict] = []
    for r in org_role_rows:
        proj = role_proj_map.get(r.project_id)
        if proj and proj.id is not None:
            seen_pids.add(proj.id)
            org_projects.append({"role": r.role, "is_binding_contract": r.is_binding_contract, "project": proj})
    for proj in direct_projs:
        if proj.id is not None and proj.id not in seen_pids:
            org_projects.append({"role": "implementing_authority", "is_binding_contract": False, "project": proj})

    org_awards = list(
        session.exec(
            select(ProcurementAward)
            .where(
                (ProcurementAward.institution_id == inst.id)
                | ProcurementAward.contractor_name.ilike(f"%{inst.name}%")
            )
            .order_by(ProcurementAward.amount_ngn.desc())
            .limit(20)
        )
    )
    org_financial_totals = {
        "total_projects": len(org_projects),
        "binding_contracts": sum(1 for row in org_projects if row["is_binding_contract"]),
        "mou_partnerships": sum(1 for row in org_projects if row["role"] == "mou_partner" or not row["is_binding_contract"]),
        "total_awards_ngn": round(sum(float(a.amount_ngn or 0.0) for a in org_awards), 2),
    }

    return templates.TemplateResponse(
        request,
        "institution_detail.html",
        {
            "title": f"{inst.name} — Gov Insights",
            "active_nav": "institutions",
            "institution": inst,
            "region": region,
            "current_positions": current_positions,
            "past_positions": past_positions,
            "alumni": alumni,
            "recent_moves": recent_moves,
            "org_projects": org_projects,
            "org_awards": org_awards,
            "org_financial_totals": org_financial_totals,
            "contractor_summary": contractor_profile_summary(session, inst.id) if inst.id is not None else None,
            "decisions_issued": list(
                session.exec(
                    select(GovernmentDecision)
                    .where(
                        GovernmentDecision.institution_id == inst.id,
                        GovernmentDecision.publication_status == "verified",
                    )
                    .order_by(GovernmentDecision.decision_date.desc(), GovernmentDecision.id.desc())
                    .limit(20)
                )
            )
            if inst.id is not None
            else [],
            "policies_issued": list(
                session.exec(
                    select(PolicyRegulation)
                    .where(
                        PolicyRegulation.regulator_institution_id == inst.id,
                        PolicyRegulation.publication_status == "verified",
                    )
                    .order_by(PolicyRegulation.announced_on.desc(), PolicyRegulation.id.desc())
                    .limit(20)
                )
            )
            if inst.id is not None
            else [],
        },
    )


@router.get("/moves", response_class=HTMLResponse)
def moves_feed(
    request: Request,
    move_kind: str = Query(default=""),
    status_filter: str = Query(default="approved"),
    session: Session = Depends(get_session),
):
    stmt = select(OfficeMove)
    if status_filter in ("approved", "pending", "rejected"):
        stmt = stmt.where(OfficeMove.status == status_filter)
    if move_kind.strip():
        stmt = stmt.where(OfficeMove.move_kind == move_kind.strip())
    rows = list(session.exec(stmt.order_by(OfficeMove.id.desc()).limit(60)))
    off_map = {o.id: o for o in session.exec(select(Official))}
    inst_map = {i.id: i for i in session.exec(select(Institution))}
    moves = [{"move": m, "official": off_map.get(m.official_id), "institution": inst_map.get(m.to_institution_id)} for m in rows]

    return templates.TemplateResponse(
        request,
        "moves.html",
        {
            "title": "Appointments, Elections & Office Moves — Gov Insights",
            "active_nav": "moves",
            "moves": moves,
            "move_kind": move_kind,
            "status_filter": status_filter,
            "rss_url": "/moves.xml",
        },
    )


@router.get("/moves.xml")
def moves_rss(session: Session = Depends(get_session)):
    rows = list(
        session.exec(select(OfficeMove).where(OfficeMove.status == "approved").order_by(OfficeMove.id.desc()).limit(30))
    )
    off_map = {o.id: o for o in session.exec(select(Official))}
    inst_map = {i.id: i for i in session.exec(select(Institution))}

    rss = ET.Element("rss", version="2.0")
    channel = ET.SubElement(rss, "channel")
    ET.SubElement(channel, "title").text = "Gov Insights — Nigerian Appointments & Office Moves"
    ET.SubElement(channel, "link").text = "/moves"
    ET.SubElement(channel, "description").text = "Verified appointments, confirmations, elections, and retirements."

    for m in rows:
        off = off_map.get(m.official_id)
        inst = inst_map.get(m.to_institution_id) if m.to_institution_id else None
        item = ET.SubElement(channel, "item")
        title = f"{off.name if off else 'Official'} — {m.to_title or m.move_kind}"
        if inst:
            title += f" at {inst.name}"
        ET.SubElement(item, "title").text = _xml_text(title)
        ET.SubElement(item, "link").text = _xml_text(m.source_url or f"/officials/{off.slug if off else ''}")
        ET.SubElement(item, "description").text = _xml_text(m.source_excerpt or m.source_name)
        dt = m.created_at if isinstance(m.created_at, datetime) else utcnow()
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        ET.SubElement(item, "pubDate").text = format_datetime(dt)

    return Response(content=ET.tostring(rss, encoding="utf-8", xml_declaration=True), media_type="application/rss+xml")


@router.get("/connections", response_class=HTMLResponse)
def connections_finder(
    request: Request,
    a: str = Query(default=""),
    b: str = Query(default=""),
    include_shared: int = Query(default=0),
    session: Session = Depends(get_session),
):
    officials = list(
        session.exec(
            select(Official)
            .where(Official.active == True, Official.publication_status == "verified")
            .order_by(Official.name)
        )
    )
    by_slug = {o.slug: o for o in officials}
    official_a = by_slug.get(a.strip()) if a.strip() else None
    official_b = by_slug.get(b.strip()) if b.strip() else None
    searched = bool(a.strip() and b.strip())
    paths = (
        find_paths(
            session,
            official_a.id,
            official_b.id,
            include_shared_attributes=bool(include_shared),
        )
        if (official_a and official_b and official_a.id and official_b.id)
        else []
    )
    shared = (
        shared_connections(session, official_a.id, official_b.id)
        if (official_a and official_b and official_a.id and official_b.id)
        else None
    )
    return templates.TemplateResponse(
        request,
        "connections.html",
        {
            "title": "Connection Finder — Gov Insights",
            "active_nav": "connections",
            "officials": officials,
            "official_a": official_a,
            "official_b": official_b,
            "include_shared": bool(include_shared),
            "paths": paths,
            "shared": shared,
            "searched": searched,
        },
    )


@router.get("/admin/login", response_class=HTMLResponse)
def admin_login_page(request: Request):
    return templates.TemplateResponse(
        request,
        "admin_login.html",
        {"title": "Admin Sign In — Gov Insights", "active_nav": "admin", "error": None},
    )


@router.post("/admin/login")
def admin_login_post(
    request: Request,
    api_key: str = Form(default=""),
    _: None = Depends(rate_limit("admin_login", max_requests=10, window_seconds=60)),
):
    if not verify_admin_key(api_key.strip()):
        return templates.TemplateResponse(
            request,
            "admin_login.html",
            {"title": "Admin Sign In — Gov Insights", "active_nav": "admin", "error": "Invalid admin API key."},
            status_code=401,
        )
    resp = RedirectResponse("/admin", status_code=303)
    resp.set_cookie(
        key=ADMIN_COOKIE_NAME,
        value=api_key.strip(),
        httponly=True,
        samesite="lax",
        secure=not get_settings().debug,
        path="/",
    )
    return resp


@router.post("/admin/logout")
def admin_logout():
    resp = RedirectResponse("/admin/login", status_code=303)
    resp.delete_cookie(ADMIN_COOKIE_NAME, path="/")
    return resp


def _build_admin_context(
    session: Session,
    *,
    msg: str = "",
    created_pro_key: str | None = None,
) -> dict:
    off_map = {o.id: o for o in session.exec(select(Official))}
    inst_map = {i.id: i for i in session.exec(select(Institution))}
    pending_moves = [
        {"move": m, "official": off_map.get(m.official_id), "institution": inst_map.get(m.to_institution_id)}
        for m in session.exec(select(OfficeMove).where(OfficeMove.status == "pending").order_by(OfficeMove.id.desc()))
    ]
    pending_corrections = [
        {"correction": c, "official": off_map.get(c.official_id) if c.official_id else None}
        for c in session.exec(select(Correction).where(Correction.status == "pending").order_by(Correction.id.desc()))
    ]
    sources = list(session.exec(select(Source).order_by(Source.name)))
    recent_runs = list(session.exec(select(OperationalRun).order_by(OperationalRun.id.desc()).limit(10)))
    officials_list = sorted(
        [o for o in off_map.values() if o.publication_status == "verified"],
        key=lambda o: o.name,
    )
    institutions_list = sorted(inst_map.values(), key=lambda i: i.name)
    states_list = sorted(
        list(session.exec(select(AdminRegion).where(AdminRegion.kind == "state"))),
        key=lambda r: r.name,
    )
    pro_keys = list(session.exec(select(SubscriberKey).order_by(SubscriberKey.id.desc()).limit(30)))
    pro_inquiries = list(session.exec(select(ProInquiry).order_by(ProInquiry.id.desc()).limit(30)))
    return {
        "title": "Admin Console — Gov Insights",
        "active_nav": "admin",
        "pending_moves": pending_moves,
        "pending_corrections": pending_corrections,
        "guardian_report": run_all_checks(session),
        "sources": sources,
        "retirement_alerts": judicial_retirement_alerts(session),
        "recent_runs": recent_runs,
        "officials_list": officials_list,
        "institutions_list": institutions_list[:200],
        "states_list": states_list,
        "pro_keys": pro_keys,
        "pro_inquiries": pro_inquiries,
        "org_types": ORG_TYPES,
        "action_message": msg or None,
        "created_pro_key": created_pro_key,
    }


@router.get("/admin", response_class=HTMLResponse)
def admin_console(
    request: Request,
    msg: str = Query(default=""),
    _: None = Depends(require_admin),
    session: Session = Depends(get_session),
):
    return templates.TemplateResponse(request, "admin.html", _build_admin_context(session, msg=msg))


@router.post("/admin/officials/add")
def admin_add_official(
    name: str = Form(...),
    title: str = Form(default=""),
    institution_slug: str = Form(default=""),
    branch: str = Form(default="executive"),
    state_slug: str = Form(default=""),
    party_slug: str = Form(default=""),
    birth_year: str = Form(default=""),
    source_name: str = Form(default="Operator Entry"),
    source_url: str = Form(default=""),
    _: None = Depends(require_admin),
    session: Session = Depends(get_session),
):
    clean_name, honorifics = strip_honorifics(name.strip())
    norm = normalize_name(name)
    if not clean_name or not norm:
        return RedirectResponse("/admin?msg=" + quote_plus("Official name is required"), status_code=303)

    existing = session.exec(select(Official).where(Official.normalized_name == norm)).first()
    state_reg = session.exec(select(AdminRegion).where(AdminRegion.slug == state_slug.strip())).first() if state_slug.strip() else None
    b_year = int(birth_year) if birth_year.strip().isdigit() else None

    if existing:
        off = existing
    else:
        base_slug = official_slug(name)
        slug = base_slug
        idx = 2
        while session.exec(select(Official).where(Official.slug == slug)).first():
            slug = f"{base_slug}-{idx}"
            idx += 1
        off = Official(
            slug=slug,
            name=clean_name,
            normalized_name=norm,
            honorifics=", ".join(honorifics) if honorifics else None,
            state_region_id=state_reg.id if state_reg else None,
            party_slug=party_slug.strip() or None,
            birth_year=b_year,
            publication_status="verified",
        )
        session.add(off)
        session.flush()

    if title.strip() and institution_slug.strip():
        inst = session.exec(select(Institution).where(Institution.slug == institution_slug.strip())).first()
        if inst and inst.id is not None and off.id is not None:
            session.add(
                Position(
                    official_id=off.id,
                    institution_id=inst.id,
                    title=title.strip(),
                    branch=branch or "executive",
                    temporal_status="current",
                    temporal_basis="owner",
                    source_name=source_name.strip() or "Operator Entry",
                    source_url=source_url.strip() or None,
                    last_confirmed_at=utcnow(),
                )
            )
    session.commit()
    bump_generation()
    return RedirectResponse("/admin?msg=" + quote_plus(f"Saved official {off.name}"), status_code=303)


@router.post("/admin/relations/add")
def admin_add_relation(
    official_a_slug: str = Form(...),
    official_b_slug: str = Form(...),
    relation: str = Form(default="grew_up_together"),
    context_label: str = Form(...),
    source_url: str = Form(default=""),
    reason: str = Form(default=""),
    _: None = Depends(require_admin),
    session: Session = Depends(get_session),
):
    off_a = session.exec(select(Official).where(Official.slug == official_a_slug.strip())).first()
    off_b = session.exec(select(Official).where(Official.slug == official_b_slug.strip())).first()
    if not off_a or not off_b or off_a.id == off_b.id or off_a.id is None or off_b.id is None:
        return RedirectResponse("/admin?msg=" + quote_plus("Select two distinct officials"), status_code=303)

    lo, hi = sorted((off_a.id, off_b.id))
    key = relation_key(lo, hi, relation.strip(), "source", None)
    existing = session.exec(select(OfficialRelation).where(OfficialRelation.relation_key == key)).first()
    ev = json.dumps([{"kind": "owner_verified", "note": reason.strip(), "source_url": source_url.strip()}])
    if existing:
        existing.evidence_tier = "documented"
        existing.context_label = context_label.strip()
        existing.source_url = source_url.strip() or None
        existing.evidence = ev
        existing.method = "owner"
        existing.confidence = 0.95
        existing.status = "shown"
        existing.reason = reason.strip() or None
        session.add(existing)
    else:
        session.add(
            OfficialRelation(
                relation_key=key,
                official_a_id=lo,
                official_b_id=hi,
                relation=relation.strip(),
                evidence_tier="documented",
                context_kind="source",
                context_label=context_label.strip(),
                temporal_status="historical",
                evidence=ev,
                source_url=source_url.strip() or None,
                method="owner",
                confidence=0.95,
                status="shown",
                reason=reason.strip() or None,
            )
        )
    session.commit()
    bump_generation()
    return RedirectResponse("/admin?msg=" + quote_plus(f"Saved relationship: {off_a.name} <-> {off_b.name}"), status_code=303)


@router.post("/admin/activities/add")
def admin_add_activity(
    official_slug_val: str = Form(..., alias="official_slug"),
    kind: str = Form(default="other"),
    status: str = Form(default="reported"),
    title: str = Form(...),
    event_date: str = Form(default=""),
    source_name: str = Form(...),
    source_url: str = Form(default=""),
    _: None = Depends(require_admin),
    session: Session = Depends(get_session),
):
    off = session.exec(select(Official).where(Official.slug == official_slug_val.strip())).first()
    if not off or off.id is None:
        return RedirectResponse("/admin?msg=" + quote_plus("Official not found"), status_code=303)
    parsed_date = None
    if event_date.strip():
        try:
            parsed_date = date.fromisoformat(event_date.strip())
        except ValueError:
            parsed_date = None
    session.add(
        ActivityEvent(
            official_id=off.id,
            kind=kind.strip() or "other",
            status=status.strip() or "reported",
            title=title.strip()[:300],
            event_date=parsed_date,
            source_name=source_name.strip(),
            source_url=source_url.strip() or None,
        )
    )
    session.commit()
    return RedirectResponse("/admin?msg=" + quote_plus(f"Added activity for {off.name}"), status_code=303)


@router.post("/admin/officials/merge")
def admin_merge_officials(
    source_slug: str = Form(...),
    target_slug: str = Form(...),
    _: None = Depends(require_admin),
    session: Session = Depends(get_session),
):
    src = session.exec(select(Official).where(Official.slug == source_slug.strip())).first()
    tgt = session.exec(select(Official).where(Official.slug == target_slug.strip())).first()
    if not src or not tgt or src.id is None or tgt.id is None:
        return RedirectResponse("/admin?msg=" + quote_plus("Source or target official not found"), status_code=303)
    try:
        summary = merge_officials(session, src.id, tgt.id)
        bump_generation()
        msg = f"Merged {src.name} into {tgt.name}: {json.dumps(summary)}"
    except MergeError as exc:
        msg = str(exc)
    return RedirectResponse("/admin?msg=" + quote_plus(msg), status_code=303)


@router.post("/admin/import/csv")
def admin_import_csv(
    csv_text: str = Form(...),
    default_source_name: str = Form(default="Official Roster"),
    default_source_url: str = Form(default=""),
    _: None = Depends(require_admin),
    session: Session = Depends(get_session),
):
    summary = import_officials_csv(
        session,
        csv_text,
        default_source_name=default_source_name,
        default_source_url=default_source_url,
    )
    reconcile_temporal(session)
    reconcile_relationships(session)
    bump_generation()
    return RedirectResponse("/admin?msg=" + quote_plus(f"CSV Import: {json.dumps(summary)}"), status_code=303)


@router.post("/admin/moves/{move_id}/approve")
def admin_approve_move(move_id: int, _: None = Depends(require_admin), session: Session = Depends(get_session)):
    try:
        approve_move(session, move_id)
        reconcile_temporal(session)
        reconcile_relationships(session)
        bump_generation()
        msg = f"Approved move #{move_id}"
    except MoveError as exc:
        msg = str(exc)
    return RedirectResponse("/admin?msg=" + quote_plus(msg), status_code=303)


@router.post("/admin/moves/{move_id}/reject")
def admin_reject_move(move_id: int, _: None = Depends(require_admin), session: Session = Depends(get_session)):
    try:
        reject_move(session, move_id)
        msg = f"Rejected move #{move_id}"
    except MoveError as exc:
        msg = str(exc)
    return RedirectResponse("/admin?msg=" + quote_plus(msg), status_code=303)


@router.post("/admin/corrections/{correction_id}/accept")
def admin_accept_correction(
    correction_id: int, _: None = Depends(require_admin), session: Session = Depends(get_session)
):
    review_correction(session, correction_id, status="accepted")
    return RedirectResponse(f"/admin?msg=Accepted+correction+%23{correction_id}", status_code=303)


@router.post("/admin/corrections/{correction_id}/reject")
def admin_reject_correction(
    correction_id: int, _: None = Depends(require_admin), session: Session = Depends(get_session)
):
    review_correction(session, correction_id, status="rejected")
    return RedirectResponse(f"/admin?msg=Rejected+correction+%23{correction_id}", status_code=303)


@router.post("/admin/jobs/reconcile-relations")
def admin_reconcile_relations(_: None = Depends(require_admin), session: Session = Depends(get_session)):
    reconcile_temporal(session)
    reconcile_seat_statuses(session)
    summary = reconcile_relationships(session)
    return RedirectResponse("/admin?msg=" + quote_plus(f"Reconciled relationships: {json.dumps(summary)}"), status_code=303)


@router.post("/admin/jobs/sync-wikidata")
def admin_sync_wikidata(
    limit: int = Form(default=30),
    _: None = Depends(require_admin),
    session: Session = Depends(get_session),
):
    try:
        summary = sync_wikidata_batch(session, limit=max(1, min(limit, 100)))
        reconcile_temporal(session)
        reconcile_relationships(session)
        msg = f"Wikidata sync: {json.dumps(summary)}"
    except Exception as exc:  # noqa: BLE001
        msg = f"Wikidata sync failed: {exc}"
    return RedirectResponse("/admin?msg=" + quote_plus(msg), status_code=303)


@router.post("/admin/jobs/run-curation")
def admin_run_curation(_: None = Depends(require_admin), session: Session = Depends(get_session)):
    try:
        summary = run_all_curation(session)
        bump_generation()
        msg = f"Curation cycle {summary.get('status', 'done')}"
    except Exception as exc:  # noqa: BLE001
        msg = f"Curation failed: {exc}"
    return RedirectResponse("/admin?msg=" + quote_plus(msg), status_code=303)


@router.post("/admin/jobs/generate-reports")
def admin_generate_reports(
    cadence: str = Form(default="weekly"),
    _: None = Depends(require_admin),
    session: Session = Depends(get_session),
):
    try:
        summary = generate_scheduled_reports(session, cadence=cadence)
        bump_generation()
        msg = f"Scheduled reports ({summary.get('cadence')}): generated {summary.get('generated', 0)}, reused {summary.get('reused', 0)}"
    except Exception as exc:  # noqa: BLE001
        msg = f"Report generation failed: {exc}"
    return RedirectResponse("/admin?msg=" + quote_plus(msg), status_code=303)


@router.get("/admin/coverage", response_class=HTMLResponse)
def admin_coverage_dashboard(
    request: Request,
    msg: str = Query(default=""),
    _: None = Depends(require_admin),
    session: Session = Depends(get_session),
):
    report = national_coverage_report(session)
    return templates.TemplateResponse(
        request,
        "admin_coverage.html",
        {
            "title": "National Coverage & Enrichment — Gov Insights",
            "active_nav": "admin",
            "report": report,
            "coverage": report,
            "action_message": msg or None,
        },
    )


@router.post("/admin/jobs/run-enrichment")
def admin_run_enrichment(
    limit: int = Form(default=20),
    _: None = Depends(require_admin),
    session: Session = Depends(get_session),
):
    try:
        disc = discover_enrichment_gaps(session, limit=100)
        proc = process_enrichment_queue(session, limit=max(1, min(limit, 100)))
        bump_generation()
        msg = f"Enrichment queue: discovered {disc.get('created', 0)}, processed {proc.get('processed', 0)}"
    except Exception as exc:  # noqa: BLE001
        msg = f"Enrichment failed: {exc}"
    return RedirectResponse("/admin/coverage?msg=" + quote_plus(msg), status_code=303)


@router.post("/admin/jobs/run-project-monitor")
def admin_run_project_monitor(
    limit: int = Form(default=15),
    _: None = Depends(require_admin),
    session: Session = Depends(get_session),
):
    try:
        disc = discover_project_monitoring_tasks(session, limit=50)
        proc = run_project_followup_batch(session, limit=max(1, min(limit, 50)))
        bump_generation()
        msg = (
            f"Project monitor: queued {disc.get('created', 0)}, "
            f"monitored {proc.get('monitored', 0)}, "
            f"material {proc.get('material_changes', 0)}"
        )
    except Exception as exc:  # noqa: BLE001
        msg = f"Project monitor failed: {exc}"
    return RedirectResponse("/admin?msg=" + quote_plus(msg), status_code=303)


@router.post("/admin/jobs/run-documents")
def admin_run_documents(
    limit: int = Form(default=15),
    _: None = Depends(require_admin),
    session: Session = Depends(get_session),
):
    capped = max(1, min(limit, 50))
    try:
        dispatch = enqueue_or_run(
            run_documents_rss_and_recheck_task,
            capped,
            job_name="documents_rss_and_recheck",
        )
        if dispatch["mode"] == "queued":
            msg = f"Documents job queued (id={dispatch['job_id']})"
        else:
            rss = dispatch["result"]["rss"]
            recheck = dispatch["result"]["recheck"]
            bump_generation()
            msg = (
                f"Documents: rss created {rss.get('created', 0)}, updated {rss.get('version_changed', 0)}; "
                f"rechecked {recheck.get('checked', 0)}, broken {recheck.get('broken', 0)}"
            )
    except Exception as exc:  # noqa: BLE001
        msg = f"Documents job failed: {exc}"
    return RedirectResponse("/admin?msg=" + quote_plus(msg), status_code=303)


@router.post("/admin/jobs/deliver-alerts")
def admin_deliver_alerts(
    limit: int = Form(default=50),
    _: None = Depends(require_admin),
    session: Session = Depends(get_session),
):
    try:
        res = process_alert_retries(session, limit=max(1, min(limit, 200)))
        msg = (
            f"Alerts delivery: processed {res['processed']}, sent {res['sent']}, "
            f"failed {res['failed']}, permanent {res['permanently_failed']}"
        )
    except Exception as exc:  # noqa: BLE001
        msg = f"Alerts delivery failed: {exc}"
    return RedirectResponse("/admin?msg=" + quote_plus(msg), status_code=303)


@router.post("/admin/jobs/index-embeddings")
def admin_index_embeddings(
    limit_per_kind: int = Form(default=50),
    _: None = Depends(require_admin),
    session: Session = Depends(get_session),
):
    try:
        emb_client = get_embedding_client()
        res = index_missing_embeddings(
            session,
            client=emb_client,
            limit_per_kind=max(1, min(limit_per_kind, 200)),
        )
        if res.get("disabled"):
            msg = "Embeddings indexer skipped: EMBEDDINGS_URL is not configured."
        else:
            msg = (
                f"Embeddings indexed: {res['indexed']}, skipped {res['skipped_existing']}, "
                f"failed {res['failed']}"
            )
    except Exception as exc:  # noqa: BLE001
        msg = f"Embeddings indexing failed: {exc}"
    return RedirectResponse("/admin?msg=" + quote_plus(msg), status_code=303)


def _parse_opt_date(raw: str) -> date | None:
    clean = (raw or "").strip()
    if not clean:
        return None
    try:
        return date.fromisoformat(clean)
    except ValueError:
        return None


@router.post("/admin/decisions/add")
def admin_add_decision(
    title: str = Form(...),
    decision_kind: str = Form(default="fec_approval"),
    announcing_authority: str = Form(default="Federal Executive Council"),
    sector: str = Form(default="governance"),
    implementation_status: str = Form(default="announced"),
    decision_date: str = Form(default=""),
    summary: str = Form(default=""),
    source_name: str = Form(...),
    source_url: str = Form(default=""),
    _: None = Depends(require_admin),
    session: Session = Depends(get_session),
):
    dec, created = upsert_government_decision(
        session,
        title=title.strip(),
        decision_kind=decision_kind.strip(),
        announcing_authority=announcing_authority.strip() or "Federal Executive Council",
        sector=sector.strip() or "governance",
        implementation_status=implementation_status.strip() or "announced",
        decision_date=_parse_opt_date(decision_date),
        summary=summary.strip() or None,
        source_name=source_name.strip(),
        source_url=source_url.strip() or None,
    )
    session.commit()
    bump_generation()
    return RedirectResponse(
        "/admin?msg=" + quote_plus(f"Decision {'created' if created else 'updated'}: {dec.canonical_uid}"),
        status_code=303,
    )


@router.post("/admin/policies/add")
def admin_add_policy(
    title: str = Form(...),
    policy_kind: str = Form(default="regulatory_order"),
    reference_code: str = Form(default=""),
    sector: str = Form(default="finance"),
    status_val: str = Form(default="proposed", alias="status"),
    effective_on: str = Form(default=""),
    what_changed: str = Form(default=""),
    who_is_affected: str = Form(default=""),
    why_it_matters: str = Form(default=""),
    source_name: str = Form(...),
    source_url: str = Form(default=""),
    _: None = Depends(require_admin),
    session: Session = Depends(get_session),
):
    pol, created = upsert_policy_regulation(
        session,
        title=title.strip(),
        policy_kind=policy_kind.strip(),
        reference_code=reference_code.strip() or None,
        sector=sector.strip() or "general",
        status=status_val.strip() or "proposed",
        effective_on=_parse_opt_date(effective_on),
        what_changed=what_changed.strip() or None,
        who_is_affected=who_is_affected.strip() or None,
        why_it_matters=why_it_matters.strip() or None,
        source_name=source_name.strip(),
        source_url=source_url.strip() or None,
    )
    session.commit()
    bump_generation()
    return RedirectResponse(
        "/admin?msg=" + quote_plus(f"Policy {'created' if created else 'updated'}: {pol.canonical_uid}"),
        status_code=303,
    )


@router.post("/admin/bills/add")
def admin_add_bill(
    title: str = Form(...),
    bill_number: str = Form(default=""),
    chamber: str = Form(default="senate"),
    stage: str = Form(default="introduced"),
    sector: str = Form(default="governance"),
    introduced_on: str = Form(default=""),
    summary: str = Form(default=""),
    source_name: str = Form(...),
    source_url: str = Form(default=""),
    _: None = Depends(require_admin),
    session: Session = Depends(get_session),
):
    bill, created = upsert_legislative_bill(
        session,
        title=title.strip(),
        bill_number=bill_number.strip() or None,
        chamber=chamber.strip() or "senate",
        stage=stage.strip() or "introduced",
        sector=sector.strip() or "governance",
        introduced_on=_parse_opt_date(introduced_on),
        summary=summary.strip() or None,
        source_name=source_name.strip(),
        source_url=source_url.strip() or None,
    )
    session.commit()
    bump_generation()
    return RedirectResponse(
        "/admin?msg=" + quote_plus(f"Bill {'created' if created else 'updated'}: {bill.canonical_uid}"),
        status_code=303,
    )


@router.post("/admin/cases/add")
def admin_add_case(
    title: str = Form(...),
    suit_number: str = Form(default=""),
    case_kind: str = Form(default="constitutional"),
    disposition_status: str = Form(default="hearing"),
    filed_on: str = Form(default=""),
    is_published_judgment: str = Form(default=""),
    parties_summary: str = Form(default=""),
    summary: str = Form(default=""),
    source_name: str = Form(...),
    source_url: str = Form(default=""),
    _: None = Depends(require_admin),
    session: Session = Depends(get_session),
):
    jc, created = upsert_judicial_case(
        session,
        title=title.strip(),
        suit_number=suit_number.strip() or None,
        case_kind=case_kind.strip() or "constitutional",
        disposition_status=disposition_status.strip() or "hearing",
        filed_on=_parse_opt_date(filed_on),
        is_published_judgment=is_published_judgment.strip().lower() in ("true", "1", "yes", "on"),
        parties_summary=parties_summary.strip() or None,
        summary=summary.strip() or None,
        source_name=source_name.strip(),
        source_url=source_url.strip() or None,
    )
    session.commit()
    bump_generation()
    return RedirectResponse(
        "/admin?msg=" + quote_plus(f"Case {'created' if created else 'updated'}: {jc.canonical_uid}"),
        status_code=303,
    )


@router.post("/admin/audits/add")
def admin_add_audit(
    title: str = Form(...),
    oversight_body: str = Form(default="oaugf"),
    finding_kind: str = Form(default="reported_finding"),
    followup_status: str = Form(default="awaiting_followup"),
    fiscal_year: str = Form(default=""),
    amount_ngn: str = Form(default=""),
    summary: str = Form(default=""),
    source_name: str = Form(...),
    source_url: str = Form(default=""),
    _: None = Depends(require_admin),
    session: Session = Depends(get_session),
):
    fy = int(fiscal_year.strip()) if fiscal_year.strip().isdigit() else None
    amt: float | None = None
    if amount_ngn.strip():
        try:
            amt = float(amount_ngn.strip())
        except ValueError:
            amt = None
    aud, created = upsert_audit_finding(
        session,
        title=title.strip(),
        oversight_body=oversight_body.strip() or "oaugf",
        finding_kind=finding_kind.strip() or "reported_finding",
        followup_status=followup_status.strip() or "awaiting_followup",
        fiscal_year=fy,
        amount_ngn=amt,
        summary=summary.strip() or None,
        source_name=source_name.strip(),
        source_url=source_url.strip() or None,
    )
    session.commit()
    bump_generation()
    return RedirectResponse(
        "/admin?msg=" + quote_plus(f"Audit finding {'created' if created else 'updated'}: {aud.canonical_uid}"),
        status_code=303,
    )


@router.post("/admin/jobs/run-worldbank-projects")
def admin_run_worldbank_projects(
    rows: int = Form(default=25),
    _: None = Depends(require_admin),
    session: Session = Depends(get_session),
):
    try:
        res = ingest_worldbank_nigeria_projects(session, rows=max(1, min(rows, 100)))
        bump_generation()
        msg = (
            f"World Bank NG projects: fetched {res.get('fetched', 0)}, "
            f"created {res.get('created', 0)}, updated {res.get('updated', 0)}"
        )
    except Exception as exc:  # noqa: BLE001
        msg = f"World Bank projects sync failed: {exc}"
    return RedirectResponse("/admin?msg=" + quote_plus(msg), status_code=303)


@router.post("/admin/jobs/run-worldbank-indicators")
def admin_run_worldbank_indicators(
    per_page: int = Form(default=10),
    _: None = Depends(require_admin),
    session: Session = Depends(get_session),
):
    try:
        res = ingest_worldbank_indicators(session, per_page=max(1, min(per_page, 50)))
        bump_generation()
        msg = (
            f"World Bank indicators: checked {res.get('indicators_checked', 0)}, "
            f"created {res.get('created', 0)}, updated {res.get('updated', 0)}"
        )
    except Exception as exc:  # noqa: BLE001
        msg = f"World Bank indicators sync failed: {exc}"
    return RedirectResponse("/admin?msg=" + quote_plus(msg), status_code=303)


@router.get("/legislature", response_class=HTMLResponse)
def web_legislature(
    request: Request,
    chamber: str = Query(default=""),
    stage: str = Query(default=""),
    oversight_body: str = Query(default=""),
    followup_status: str = Query(default=""),
    q: str = Query(default=""),
    session: Session = Depends(get_session),
):
    selected_chamber = chamber.strip() if chamber.strip() in BILL_CHAMBERS else ""
    selected_stage = stage.strip() if stage.strip() in BILL_STAGES else ""
    selected_body = oversight_body.strip() if oversight_body.strip() in AUDIT_OVERSIGHT_BODIES else ""
    selected_followup = (
        followup_status.strip() if followup_status.strip() in AUDIT_FOLLOWUP_STATUSES else ""
    )

    b_stmt = select(LegislativeBill).where(LegislativeBill.publication_status == "verified")
    if selected_chamber:
        b_stmt = b_stmt.where(LegislativeBill.chamber == selected_chamber)
    if selected_stage:
        b_stmt = b_stmt.where(LegislativeBill.stage == selected_stage)
    if q.strip():
        like = f"%{q.strip()}%"
        b_stmt = b_stmt.where(
            (LegislativeBill.title.ilike(like))
            | (LegislativeBill.bill_number.ilike(like))
            | (LegislativeBill.summary.ilike(like))
        )
    bill_rows = list(
        session.exec(
            b_stmt.order_by(LegislativeBill.last_action_on.desc(), LegislativeBill.id.desc()).limit(100)
        )
    )

    a_stmt = select(AuditFinding).where(AuditFinding.publication_status == "verified")
    if selected_body:
        a_stmt = a_stmt.where(AuditFinding.oversight_body == selected_body)
    if selected_followup:
        a_stmt = a_stmt.where(AuditFinding.followup_status == selected_followup)
    if q.strip():
        like = f"%{q.strip()}%"
        a_stmt = a_stmt.where((AuditFinding.title.ilike(like)) | (AuditFinding.summary.ilike(like)))
    audit_rows = list(
        session.exec(
            a_stmt.order_by(AuditFinding.report_date.desc(), AuditFinding.id.desc()).limit(100)
        )
    )

    off_map = {
        o.id: o
        for o in session.exec(
            select(Official).where(Official.active == True, Official.publication_status == "verified")  # noqa: E712
        )
    }
    inst_map = {i.id: i for i in session.exec(select(Institution))}
    proj_map = {p.id: p.slug for p in session.exec(select(GovernmentProject))}

    bills = [
        {
            "bill": b,
            "sponsor_name": off_map[b.sponsor_official_id].name if b.sponsor_official_id in off_map else None,
            "sponsor_slug": off_map[b.sponsor_official_id].slug if b.sponsor_official_id in off_map else None,
            "committee_name": inst_map[b.committee_institution_id].name
            if b.committee_institution_id in inst_map
            else "",
        }
        for b in bill_rows
    ]
    audits = [
        {
            "audit": a,
            "institution_name": inst_map[a.institution_id].name if a.institution_id in inst_map else "",
            "project_slug": proj_map.get(a.project_id) if a.project_id is not None else None,
        }
        for a in audit_rows
    ]
    return templates.TemplateResponse(
        request,
        "legislature.html",
        {
            "title": "Legislature, Bills & Audit Oversight",
            "active_nav": "legislature",
            "bills": bills,
            "audits": audits,
            "chambers": BILL_CHAMBERS,
            "stages": BILL_STAGES,
            "oversight_bodies": AUDIT_OVERSIGHT_BODIES,
            "followup_statuses": AUDIT_FOLLOWUP_STATUSES,
            "selected_chamber": selected_chamber,
            "selected_stage": selected_stage,
            "selected_body": selected_body,
            "selected_followup": selected_followup,
            "q": q.strip(),
        },
    )


@router.get("/diplomacy", response_class=HTMLResponse)
def web_diplomacy(
    request: Request,
    engagement_kind: str = Query(default=""),
    q: str = Query(default=""),
    session: Session = Depends(get_session),
):
    selected_kind = (
        engagement_kind.strip() if engagement_kind.strip() in DIPLOMATIC_ENGAGEMENT_KINDS else ""
    )
    stmt = select(DiplomaticEngagement).where(DiplomaticEngagement.publication_status == "verified")
    if selected_kind:
        stmt = stmt.where(DiplomaticEngagement.engagement_kind == selected_kind)
    if q.strip():
        like = f"%{q.strip()}%"
        stmt = stmt.where(
            (DiplomaticEngagement.title.ilike(like))
            | (DiplomaticEngagement.summary.ilike(like))
            | (DiplomaticEngagement.partner_country_code.ilike(like))
        )
    rows = list(
        session.exec(
            stmt.order_by(DiplomaticEngagement.engaged_on.desc(), DiplomaticEngagement.id.desc()).limit(100)
        )
    )
    inst_map = {i.id: i for i in session.exec(select(Institution))}
    proj_map = {p.id: p.slug for p in session.exec(select(GovernmentProject))}
    off_map = {
        o.id: o
        for o in session.exec(
            select(Official).where(Official.active == True, Official.publication_status == "verified")  # noqa: E712
        )
    }
    engagements = [
        {
            "engagement": e,
            "partner_name": inst_map[e.partner_institution_id].name
            if e.partner_institution_id in inst_map
            else (e.partner_country_code or ""),
            "project_slug": proj_map.get(e.project_id) if e.project_id is not None else None,
            "official_name": off_map[e.lead_official_id].name if e.lead_official_id in off_map else None,
            "official_slug": off_map[e.lead_official_id].slug if e.lead_official_id in off_map else None,
        }
        for e in rows
    ]
    return templates.TemplateResponse(
        request,
        "diplomacy.html",
        {
            "title": "Diplomacy & International Agreements",
            "active_nav": "diplomacy",
            "profiles": diplomatic_country_profiles(session),
            "engagements": engagements,
            "engagement_kinds": DIPLOMATIC_ENGAGEMENT_KINDS,
            "selected_kind": selected_kind,
            "q": q.strip(),
        },
    )


@router.get("/decisions", response_class=HTMLResponse)
def web_decisions(
    request: Request,
    decision_kind: str = Query(default=""),
    implementation_status: str = Query(default=""),
    q: str = Query(default=""),
    session: Session = Depends(get_session),
):
    selected_kind = decision_kind.strip() if decision_kind.strip() in DECISION_KINDS else ""
    selected_status = (
        implementation_status.strip()
        if implementation_status.strip() in DECISION_IMPLEMENTATION_STATUSES
        else ""
    )
    all_verified = list(
        session.exec(
            select(GovernmentDecision).where(GovernmentDecision.publication_status == "verified")
        )
    )
    counts = {
        "total": len(all_verified),
        "announced": sum(1 for d in all_verified if d.implementation_status == "announced"),
        "in_implementation": sum(1 for d in all_verified if d.implementation_status == "in_implementation"),
        "implemented": sum(1 for d in all_verified if d.implementation_status == "implemented"),
        "unconfirmed": sum(1 for d in all_verified if d.implementation_status == "status_unconfirmed"),
    }
    stmt = select(GovernmentDecision).where(GovernmentDecision.publication_status == "verified")
    if selected_kind:
        stmt = stmt.where(GovernmentDecision.decision_kind == selected_kind)
    if selected_status:
        stmt = stmt.where(GovernmentDecision.implementation_status == selected_status)
    if q.strip():
        like = f"%{q.strip()}%"
        stmt = stmt.where(
            (GovernmentDecision.title.ilike(like))
            | (GovernmentDecision.summary.ilike(like))
            | (GovernmentDecision.announcing_authority.ilike(like))
        )
    rows = list(
        session.exec(
            stmt.order_by(GovernmentDecision.decision_date.desc(), GovernmentDecision.id.desc()).limit(100)
        )
    )
    inst_map = {i.id: i for i in session.exec(select(Institution))}
    reg_map = {r.id: r for r in session.exec(select(AdminRegion))}
    proj_map = {p.id: p.slug for p in session.exec(select(GovernmentProject))}
    decisions = [
        {
            "decision": d,
            "institution_name": inst_map[d.institution_id].name if d.institution_id in inst_map else "",
            "region_name": reg_map[d.region_id].name if d.region_id in reg_map else "",
            "project_slug": proj_map.get(d.project_id) if d.project_id is not None else None,
        }
        for d in rows
    ]
    return templates.TemplateResponse(
        request,
        "decisions.html",
        {
            "title": "Government Decisions & Executive Orders",
            "active_nav": "decisions",
            "decisions": decisions,
            "decision_kinds": DECISION_KINDS,
            "impl_statuses": DECISION_IMPLEMENTATION_STATUSES,
            "selected_kind": selected_kind,
            "selected_status": selected_status,
            "q": q.strip(),
            "counts": counts,
        },
    )


@router.get("/decisions/{slug}", response_class=HTMLResponse)
def web_decision_detail(request: Request, slug: str, session: Session = Depends(get_session)):
    dec = session.exec(
        select(GovernmentDecision).where(
            GovernmentDecision.slug == slug,
            GovernmentDecision.publication_status == "verified",
        )
    ).first()
    if dec is None:
        return templates.TemplateResponse(
            request,
            "error.html",
            {"title": "Decision Not Found", "status_code": 404, "message": "Government decision not found."},
            status_code=404,
        )
    institution = session.get(Institution, dec.institution_id) if dec.institution_id is not None else None
    region = session.get(AdminRegion, dec.region_id) if dec.region_id is not None else None
    official = session.get(Official, dec.official_id) if dec.official_id is not None else None
    if official is not None and (not official.active or official.publication_status != "verified"):
        official = None
    document = session.get(PublicDocument, dec.document_id) if dec.document_id is not None else None
    project = session.get(GovernmentProject, dec.project_id) if dec.project_id is not None else None
    return templates.TemplateResponse(
        request,
        "decision_detail.html",
        {
            "title": dec.title,
            "active_nav": "decisions",
            "decision": dec,
            "institution": institution,
            "region": region,
            "official": official,
            "document": document,
            "project": project,
        },
    )


@router.get("/policies", response_class=HTMLResponse)
def web_policies(
    request: Request,
    policy_kind: str = Query(default=""),
    status_filter: str = Query(default="", alias="status"),
    sector: str = Query(default=""),
    q: str = Query(default=""),
    session: Session = Depends(get_session),
):
    selected_kind = policy_kind.strip() if policy_kind.strip() in POLICY_KINDS else ""
    selected_status = status_filter.strip() if status_filter.strip() in POLICY_STATUSES else ""
    selected_sector = sector.strip()
    stmt = select(PolicyRegulation).where(PolicyRegulation.publication_status == "verified")
    if selected_kind:
        stmt = stmt.where(PolicyRegulation.policy_kind == selected_kind)
    if selected_status:
        stmt = stmt.where(PolicyRegulation.status == selected_status)
    if selected_sector:
        stmt = stmt.where(PolicyRegulation.sector == selected_sector)
    if q.strip():
        like = f"%{q.strip()}%"
        stmt = stmt.where(
            (PolicyRegulation.title.ilike(like))
            | (PolicyRegulation.what_changed.ilike(like))
            | (PolicyRegulation.summary.ilike(like))
            | (PolicyRegulation.reference_code.ilike(like))
        )
    rows = list(
        session.exec(
            stmt.order_by(PolicyRegulation.announced_on.desc(), PolicyRegulation.id.desc()).limit(100)
        )
    )
    inst_map = {i.id: i for i in session.exec(select(Institution))}
    policies = [
        {
            "policy": p,
            "regulator_name": inst_map[p.regulator_institution_id].name
            if p.regulator_institution_id in inst_map
            else "",
            "regulator_slug": inst_map[p.regulator_institution_id].slug
            if p.regulator_institution_id in inst_map
            else None,
        }
        for p in rows
    ]
    return templates.TemplateResponse(
        request,
        "policies.html",
        {
            "title": "Regulatory Change Monitor & Policies",
            "active_nav": "policies",
            "policies": policies,
            "policy_kinds": POLICY_KINDS,
            "policy_statuses": POLICY_STATUSES,
            "selected_kind": selected_kind,
            "selected_status": selected_status,
            "selected_sector": selected_sector,
            "q": q.strip(),
            "monitor": regulatory_change_monitor(session),
        },
    )


@router.get("/policies/{slug}", response_class=HTMLResponse)
def web_policy_detail(request: Request, slug: str, session: Session = Depends(get_session)):
    pol = session.exec(
        select(PolicyRegulation).where(
            PolicyRegulation.slug == slug,
            PolicyRegulation.publication_status == "verified",
        )
    ).first()
    if pol is None:
        return templates.TemplateResponse(
            request,
            "error.html",
            {"title": "Policy Not Found", "status_code": 404, "message": "Policy or regulation not found."},
            status_code=404,
        )
    regulator = (
        session.get(Institution, pol.regulator_institution_id)
        if pol.regulator_institution_id is not None
        else None
    )
    region = session.get(AdminRegion, pol.region_id) if pol.region_id is not None else None
    document = session.get(PublicDocument, pol.document_id) if pol.document_id is not None else None
    replaces_policy = (
        session.get(PolicyRegulation, pol.replaces_policy_id)
        if pol.replaces_policy_id is not None
        else None
    )
    return templates.TemplateResponse(
        request,
        "policy_detail.html",
        {
            "title": pol.title,
            "active_nav": "policies",
            "policy": pol,
            "regulator": regulator,
            "region": region,
            "document": document,
            "replaces_policy": replaces_policy,
        },
    )


def _resolve_doc_entity_links(session: Session, doc_id: int) -> list[dict[str, str | None]]:
    links = list(session.exec(select(DocumentEntityLink).where(DocumentEntityLink.document_id == doc_id)))
    resolved: list[dict[str, str | None]] = []
    for lnk in links:
        label = f"{lnk.entity_kind} #{lnk.entity_id}"
        url: str | None = None
        if lnk.entity_kind == "institution":
            inst = session.get(Institution, lnk.entity_id)
            if inst:
                label = inst.name
                url = f"/institutions/{inst.slug}"
        elif lnk.entity_kind == "official":
            off = session.get(Official, lnk.entity_id)
            if off and off.active and off.publication_status == "verified":
                label = off.name
                url = f"/officials/{off.slug}"
            else:
                continue
        elif lnk.entity_kind == "project":
            proj = session.get(GovernmentProject, lnk.entity_id)
            if proj and proj.publication_status == "verified":
                label = proj.title
                url = f"/projects/{proj.slug}"
            else:
                continue
        elif lnk.entity_kind == "region":
            reg = session.get(AdminRegion, lnk.entity_id)
            if reg:
                label = reg.name
                url = f"/regions/{reg.slug}"
        resolved.append({"kind": lnk.entity_kind, "label": label, "url": url, "role": lnk.role})
    return resolved


@router.get("/documents", response_class=HTMLResponse)
def web_documents(
    request: Request,
    doc_kind: str = Query(default=""),
    status_filter: str = Query(default="", alias="status"),
    q: str = Query(default=""),
    session: Session = Depends(get_session),
):
    stmt = select(PublicDocument).where(PublicDocument.publication_status == "verified")
    selected_kind = doc_kind.strip() if doc_kind.strip() in DOCUMENT_KINDS else ""
    selected_status = status_filter.strip() if status_filter.strip() in DOCUMENT_STATUSES else ""
    if selected_kind:
        stmt = stmt.where(PublicDocument.doc_kind == selected_kind)
    if selected_status:
        stmt = stmt.where(PublicDocument.status == selected_status)
    if q.strip():
        like = f"%{q.strip()}%"
        stmt = stmt.where((PublicDocument.title.ilike(like)) | (PublicDocument.summary.ilike(like)))
    documents = list(
        session.exec(
            stmt.order_by(PublicDocument.published_on.desc(), PublicDocument.id.desc()).limit(100)
        )
    )
    sources = list(session.exec(select(Source).order_by(Source.trust_tier, Source.name)))
    return templates.TemplateResponse(
        request,
        "documents.html",
        {
            "title": "Public Documents & Source Health",
            "active_nav": "documents",
            "documents": documents,
            "health": source_health_summary(session),
            "doc_kinds": DOCUMENT_KINDS,
            "doc_statuses": DOCUMENT_STATUSES,
            "selected_kind": selected_kind,
            "selected_status": selected_status,
            "q": q.strip(),
            "sources": sources,
        },
    )


@router.get("/documents/{slug}", response_class=HTMLResponse)
def web_document_detail(request: Request, slug: str, session: Session = Depends(get_session)):
    doc = session.exec(
        select(PublicDocument).where(
            PublicDocument.slug == slug,
            PublicDocument.publication_status == "verified",
        )
    ).first()
    if doc is None or doc.id is None:
        return templates.TemplateResponse(
            request,
            "error.html",
            {"title": "Document Not Found", "status_code": 404, "message": "Public document not found."},
            status_code=404,
        )
    source = session.get(Source, doc.source_id) if doc.source_id is not None else None
    institution = session.get(Institution, doc.institution_id) if doc.institution_id is not None else None
    region = session.get(AdminRegion, doc.region_id) if doc.region_id is not None else None
    versions = list(
        session.exec(
            select(DocumentVersion)
            .where(DocumentVersion.document_id == doc.id)
            .order_by(DocumentVersion.version_number.desc())
        )
    )
    return templates.TemplateResponse(
        request,
        "document_detail.html",
        {
            "title": doc.title,
            "active_nav": "documents",
            "doc": doc,
            "source": source,
            "institution": institution,
            "region": region,
            "versions": versions,
            "entity_links": _resolve_doc_entity_links(session, doc.id),
        },
    )


@router.post("/admin/jobs/reconcile-projects")
def admin_reconcile_projects(
    _: None = Depends(require_admin),
    session: Session = Depends(get_session),
):
    try:
        summary = reconcile_project_guardian_issues(session)
        bump_generation()
        msg = f"Projects reconciled: {json.dumps(summary)}"
    except Exception as exc:  # noqa: BLE001
        msg = f"Project reconciliation failed: {exc}"
    return RedirectResponse("/admin?msg=" + quote_plus(msg), status_code=303)


@router.post("/admin/import/inec")
def admin_import_inec(
    csv_text: str = Form(...),
    source_name: str = Form(default="INEC Official List"),
    source_url: str = Form(default=""),
    _: None = Depends(require_admin),
    session: Session = Depends(get_session),
):
    try:
        summary = ingest_inec_officials_csv(
            session,
            csv_text,
            source_name=source_name.strip() or "INEC Official List",
            source_url=source_url.strip(),
        )
        bump_generation()
        msg = f"INEC Import: {summary.get('rows_processed', 0)} rows, {summary.get('positions_upserted', 0)} seats linked"
    except Exception as exc:  # noqa: BLE001
        msg = f"INEC Import failed: {exc}"
    return RedirectResponse("/admin/coverage?msg=" + quote_plus(msg), status_code=303)


@router.post("/admin/import/finance")
def admin_import_finance(
    kind: str = Form(default="budgets"),
    csv_text: str = Form(...),
    source_name: str = Form(default=""),
    source_url: str = Form(default=""),
    _: None = Depends(require_admin),
    session: Session = Depends(get_session),
):
    clean_kind = kind.strip().lower()
    importers = {
        "budgets": (ingest_budgets_csv, "Budget Office of the Federation"),
        "procurement": (ingest_procurement_csv, "Bureau of Public Procurement"),
        "projects": (ingest_projects_csv, "Tracka / Public Project Registry"),
    }
    if clean_kind not in importers:
        raise HTTPException(status_code=400, detail=f"Unsupported finance import kind: {clean_kind}")
    fn, default_source = importers[clean_kind]
    try:
        summary = fn(
            session,
            csv_text,
            source_name=source_name.strip() or default_source,
            source_url=source_url.strip(),
        )
        bump_generation()
        msg = (
            f"Finance import ({clean_kind}): {summary.get('rows_processed', 0)} rows, "
            f"{summary.get('created', 0)} created, {summary.get('updated', 0)} updated"
        )
    except Exception as exc:  # noqa: BLE001
        msg = f"Finance import ({clean_kind}) failed: {exc}"
    return RedirectResponse("/admin?msg=" + quote_plus(msg), status_code=303)


@router.post("/admin/import/elections")
def admin_import_elections(
    csv_text: str = Form(...),
    source_name: str = Form(default="INEC Election Results"),
    source_url: str = Form(default=""),
    _: None = Depends(require_admin),
    session: Session = Depends(get_session),
):
    try:
        summary = ingest_election_results_csv(
            session,
            csv_text,
            source_name=source_name.strip() or "INEC Election Results",
            source_url=source_url.strip(),
        )
        bump_generation()
        msg = (
            f"Elections import: {summary.get('rows_processed', 0)} rows, "
            f"{summary.get('created', 0)} created, {summary.get('updated', 0)} updated"
        )
    except Exception as exc:  # noqa: BLE001
        msg = f"Elections import failed: {exc}"
    return RedirectResponse("/admin?msg=" + quote_plus(msg), status_code=303)


@router.post("/admin/pro/keys/create", response_class=HTMLResponse)
def admin_create_pro_key(
    request: Request,
    org_name: str = Form(...),
    org_type: str = Form(default="other"),
    email: str = Form(...),
    plan_tier: str = Form(default="pro"),
    _: None = Depends(require_admin),
    session: Session = Depends(get_session),
):
    row, raw_key = create_subscriber_key(
        session,
        org_name=org_name,
        org_type=org_type,
        email=email,
        plan_tier=plan_tier,
    )
    return templates.TemplateResponse(
        request,
        "admin.html",
        _build_admin_context(
            session,
            msg=f"Created {row.plan_tier.upper()} key for {row.org_name}. Copy the one-time key below.",
            created_pro_key=raw_key,
        ),
    )


@router.get("/seats", response_class=HTMLResponse)
def seats_explorer(
    request: Request,
    seat: str = Query(default=""),
    session: Session = Depends(get_session),
):
    coverage_summary = seat_coverage_summary(session)
    vacancies = vacant_seats(session)
    all_seat_slugs = sorted(
        {
            p.seat_slug
            for p in session.exec(select(Position).where(Position.seat_slug.is_not(None)))
            if p.seat_slug
        }
    )
    seats = []
    for slug in all_seat_slugs:
        tl = seat_timeline(session, slug)
        cur_holder = next(
            (
                h
                for h in tl["holders"]
                if h["position"].ended_on is None and h["position"].temporal_status == "current"
            ),
            None,
        )
        seats.append(
            {
                "seat_slug": slug,
                "is_vacant": tl["is_vacant"],
                "institution": tl["institution"],
                "current_holder": cur_holder,
                "holder_count": len(tl["holders"]),
                "holders": tl["holders"],
            }
        )
    selected_seat = seat_timeline(session, seat) if seat.strip() else None
    if selected_seat and not selected_seat["holders"]:
        selected_seat = None

    return templates.TemplateResponse(
        request,
        "seats.html",
        {
            "title": "Seats, Vacancies & Succession — Gov Insights",
            "active_nav": "seats",
            "coverage_summary": coverage_summary,
            "vacancies": vacancies,
            "seats": seats,
            "selected_seat": selected_seat,
        },
    )


@router.get("/projects", response_class=HTMLResponse)
def projects_hub(
    request: Request,
    q: str = Query(default=""),
    state: str = Query(default=""),
    sector: str = Query(default=""),
    commitment_kind: str = Query(default=""),
    status: str = Query(default=""),
    institution_slug: str = Query(default=""),
    administration: str = Query(default=""),
    view: str = Query(default="all"),
    session: Session = Depends(get_session),
):
    insights = projects_intelligence_insights(session)
    stmt = select(GovernmentProject).where(GovernmentProject.publication_status == "verified")
    if q.strip():
        like = f"%{q.strip()}%"
        stmt = stmt.where(
            GovernmentProject.title.ilike(like)
            | GovernmentProject.aliases_json.ilike(like)
            | GovernmentProject.canonical_uid.ilike(like)
        )
    if sector.strip():
        stmt = stmt.where(GovernmentProject.sector == sector.strip().lower())
    if commitment_kind.strip():
        stmt = stmt.where(GovernmentProject.commitment_kind == commitment_kind.strip().lower())
    if status.strip():
        stmt = stmt.where(GovernmentProject.status == status.strip().lower())
    if administration.strip():
        stmt = stmt.where(GovernmentProject.administration_label.ilike(f"%{administration.strip()}%"))

    reg_map = {r.id: r for r in session.exec(select(AdminRegion))}
    if state.strip():
        st_reg = next((r for r in reg_map.values() if r.slug == state.strip()), None)
        if st_reg and st_reg.id is not None:
            rids = [st_reg.id] + [r.id for r in reg_map.values() if r.parent_id == st_reg.id and r.id is not None]
            stmt = stmt.where(GovernmentProject.region_id.in_(rids))
        else:
            stmt = stmt.where(GovernmentProject.id == -1)

    inst_map = {i.id: i for i in session.exec(select(Institution))}
    if institution_slug.strip():
        inst = next((i for i in inst_map.values() if i.slug == institution_slug.strip()), None)
        if inst and inst.id is not None:
            rpids = session.exec(
                select(ProjectOrganizationRole.project_id).where(ProjectOrganizationRole.institution_id == inst.id)
            ).all()
            if rpids:
                stmt = stmt.where(
                    (GovernmentProject.institution_id == inst.id) | GovernmentProject.id.in_(list(rpids))
                )
            else:
                stmt = stmt.where(GovernmentProject.institution_id == inst.id)
        else:
            stmt = stmt.where(GovernmentProject.id == -1)

    view_key = view.strip().lower()
    if view_key == "mous":
        stmt = stmt.where(GovernmentProject.commitment_kind.in_(["mou", "bilateral_agreement"]))
    elif view_key == "investments":
        stmt = stmt.where(GovernmentProject.commitment_kind.in_(["fdi_commitment", "ppp"]))
    elif view_key == "active":
        stmt = stmt.where(
            GovernmentProject.status.in_(
                ["mobilisation", "under_implementation", "partially_completed", "in_progress", "contract_awarded"]
            )
        )
    elif view_key == "completed":
        stmt = stmt.where(
            GovernmentProject.status.in_(["completed", "commissioned", "operational", "delivering_benefits"])
        )
    elif view_key == "major":
        stmt = stmt.where(GovernmentProject.budgeted_ngn >= 50_000_000_000)

    raw_projects = list(session.exec(stmt.order_by(GovernmentProject.budgeted_ngn.desc(), GovernmentProject.id.desc())))
    if view_key == "deadlines":
        today = date.today()
        raw_projects = [
            p
            for p in raw_projects
            if (p.revised_completion_on or p.original_completion_on or p.expected_completion_on or p.mou_expires_on)
            and p.status not in ("completed", "commissioned", "operational", "delivering_benefits", "cancelled", "abandoned", "mou_expired")
            and (p.revised_completion_on or p.original_completion_on or p.expected_completion_on or p.mou_expires_on) >= today
        ]
    elif view_key == "followup":
        raw_projects = [
            p
            for p in raw_projects
            if p.status in ("proposed", "announced", "mou_signed", "delayed", "suspended", "status_unconfirmed", "stalled")
        ]

    now = utcnow()
    attr_counts: dict[int, int] = {}
    for pid in session.exec(select(ProjectOfficialAttribution.project_id)):
        attr_counts[pid] = attr_counts.get(pid, 0) + 1

    projects = []
    for p in raw_projects[:120]:
        lv = p.last_verified_at
        if lv is not None and lv.tzinfo is None:
            lv = lv.replace(tzinfo=timezone.utc)
        fresh_days = max(0, (now - lv).days) if lv is not None else None
        fin = project_financial_breakdown(session, p.id) if p.id is not None else {"current_by_stage": {}}
        projects.append(
            {
                "project": p,
                "region": reg_map.get(p.region_id),
                "institution": inst_map.get(p.institution_id),
                "officials_count": attr_counts.get(p.id, 0) if p.id is not None else 0,
                "freshness_days": fresh_days,
                "financials": fin,
            }
        )

    states = sorted([r for r in reg_map.values() if r.kind == "state"], key=lambda r: r.name)
    all_verified = list(session.exec(select(GovernmentProject).where(GovernmentProject.publication_status == "verified")))
    sectors = sorted({p.sector for p in all_verified if p.sector})
    administrations = sorted({p.administration_label for p in all_verified if p.administration_label})

    project_map_counts: dict[str, int] = {}
    for vp in all_verified:
        if vp.region_id is not None and vp.region_id in reg_map:
            reg_obj = reg_map[vp.region_id]
            target_reg = reg_map.get(reg_obj.parent_id) if reg_obj.kind == "lga" and reg_obj.parent_id else reg_obj
            if target_reg is not None and target_reg.kind == "state":
                project_map_counts[target_reg.slug] = project_map_counts.get(target_reg.slug, 0) + 1

    return templates.TemplateResponse(
        request,
        "projects.html",
        {
            "title": "Projects & Commitments Intelligence — Gov Insights",
            "active_nav": "projects",
            "projects": projects,
            "insights": insights,
            "states": states,
            "map_counts": project_map_counts,
            "map_base_url": "/projects?state=",
            "map_title": "Verified Projects & Commitments by State & FCT",
            "institutions": sorted(inst_map.values(), key=lambda i: i.name)[:200],
            "sectors": sectors,
            "commitment_kinds": list(PROJECT_COMMITMENT_KINDS),
            "statuses": list(PROJECT_STATUSES),
            "administrations": administrations,
            "filters": {
                "q": q,
                "state": state,
                "sector": sector,
                "commitment_kind": commitment_kind,
                "status": status,
                "institution_slug": institution_slug,
                "administration": administration,
                "view": view_key or "all",
            },
            "total": len(raw_projects),
        },
    )


@router.get("/projects/{slug}", response_class=HTMLResponse)
def project_detail_page(
    request: Request,
    slug: str,
    alert_saved: int = Query(default=0),
    correction_saved: int = Query(default=0),
    session: Session = Depends(get_session),
):
    proj = session.exec(
        select(GovernmentProject).where(
            GovernmentProject.slug == slug,
            GovernmentProject.publication_status == "verified",
        )
    ).first()
    if proj is None or proj.id is None:
        return templates.TemplateResponse(
            request,
            "error.html",
            {"title": "Project Not Found — Gov Insights", "status_code": 404, "message": "The requested project or agreement was not found."},
            status_code=404,
        )

    region = session.get(AdminRegion, proj.region_id) if proj.region_id else None
    parent_state = (
        session.get(AdminRegion, region.parent_id)
        if region and region.kind == "lga" and region.parent_id
        else None
    )
    lv = proj.last_verified_at
    if lv is not None and lv.tzinfo is None:
        lv = lv.replace(tzinfo=timezone.utc)
    freshness_days = max(0, (utcnow() - lv).days) if lv is not None else None

    financials = project_financial_breakdown(session, proj.id)
    timeline = list(
        session.exec(
            select(ProjectStatusEvent)
            .where(ProjectStatusEvent.project_id == proj.id)
            .order_by(ProjectStatusEvent.event_date.desc(), ProjectStatusEvent.id.desc())
        )
    )
    attr_rows = list(
        session.exec(
            select(ProjectOfficialAttribution)
            .where(ProjectOfficialAttribution.project_id == proj.id)
            .order_by(ProjectOfficialAttribution.event_date.desc(), ProjectOfficialAttribution.id.desc())
        )
    )
    off_ids = [a.official_id for a in attr_rows]
    off_map = (
        {
            o.id: o
            for o in session.exec(
                select(Official).where(
                    Official.id.in_(off_ids),
                    Official.active == True,
                    Official.publication_status == "verified",
                )
            )
        }
        if off_ids
        else {}
    )
    inst_map = {i.id: i for i in session.exec(select(Institution))}
    officials = [
        {"attr": a, "official": off_map[a.official_id], "institution": inst_map.get(a.institution_id_at_time)}
        for a in attr_rows
        if a.official_id in off_map
    ]

    org_rows = list(
        session.exec(select(ProjectOrganizationRole).where(ProjectOrganizationRole.project_id == proj.id))
    )
    organizations = [
        {"role": r, "institution": inst_map[r.institution_id]}
        for r in org_rows
        if r.institution_id in inst_map
    ]

    rel_out = list(session.exec(select(ProjectRelation).where(ProjectRelation.source_project_id == proj.id)))
    rel_in = list(session.exec(select(ProjectRelation).where(ProjectRelation.target_project_id == proj.id)))
    rel_ids = list({r.target_project_id for r in rel_out} | {r.source_project_id for r in rel_in})
    rel_proj_map = (
        {
            p.id: p
            for p in session.exec(
                select(GovernmentProject).where(
                    GovernmentProject.id.in_(rel_ids),
                    GovernmentProject.publication_status == "verified",
                )
            )
        }
        if rel_ids
        else {}
    )
    related_projects = {
        "targets": [{"rel": r, "project": rel_proj_map[r.target_project_id]} for r in rel_out if r.target_project_id in rel_proj_map],
        "sources": [{"rel": r, "project": rel_proj_map[r.source_project_id]} for r in rel_in if r.source_project_id in rel_proj_map],
    }

    monitoring_runs = list(
        session.exec(
            select(ProjectMonitoringRun)
            .where(ProjectMonitoringRun.project_id == proj.id)
            .order_by(ProjectMonitoringRun.ran_at.desc())
            .limit(10)
        )
    )

    return templates.TemplateResponse(
        request,
        "project_detail.html",
        {
            "title": f"{proj.title} — Projects & Commitments",
            "active_nav": "projects",
            "project": proj,
            "region": region,
            "parent_state": parent_state,
            "freshness_days": freshness_days,
            "financials": financials,
            "timeline": timeline,
            "officials": officials,
            "organizations": organizations,
            "related_projects": related_projects,
            "monitoring_runs": monitoring_runs,
            "alert_saved": bool(alert_saved),
            "correction_saved": bool(correction_saved),
        },
    )


@router.post("/projects/{slug}/follow")
def project_follow_post(
    slug: str,
    email: str = Form(default=""),
    keyword: str = Form(default=""),
    _: None = Depends(rate_limit("follow")),
    session: Session = Depends(get_session),
):
    proj = session.exec(
        select(GovernmentProject).where(
            GovernmentProject.slug == slug,
            GovernmentProject.publication_status == "verified",
        )
    ).first()
    if proj is None or proj.id is None:
        return RedirectResponse("/projects", status_code=303)
    if email.strip():
        subscribe_watchlist(session, project_id=proj.id, email=email.strip(), keyword=keyword.strip() or None)
    return RedirectResponse(f"/projects/{slug}?alert_saved=1", status_code=303)


@router.post("/projects/{slug}/correction")
def project_correction_post(
    slug: str,
    claim_summary: str = Form(...),
    correction_text: str = Form(...),
    evidence_url: str = Form(default=""),
    submitter_name: str = Form(default=""),
    submitter_email: str = Form(default=""),
    _: None = Depends(rate_limit("correction")),
    session: Session = Depends(get_session),
):
    proj = session.exec(
        select(GovernmentProject).where(
            GovernmentProject.slug == slug,
            GovernmentProject.publication_status == "verified",
        )
    ).first()
    if proj is None or proj.id is None:
        return RedirectResponse("/projects", status_code=303)
    session.add(
        Correction(
            project_id=proj.id,
            institution_id=proj.institution_id,
            claim_summary=claim_summary.strip()[:300],
            correction_text=correction_text.strip()[:2000],
            evidence_url=evidence_url.strip() or None,
            submitter_name=submitter_name.strip() or None,
            submitter_email=submitter_email.strip() or None,
            status="pending",
        )
    )
    session.commit()
    return RedirectResponse(f"/projects/{slug}?correction_saved=1", status_code=303)


@router.get("/finance", response_class=HTMLResponse)
def finance_dashboard(
    request: Request,
    fiscal_year: str = Query(default=""),
    state: str = Query(default=""),
    session: Session = Depends(get_session),
):
    parsed_year: int | None = None
    if fiscal_year.strip().isdigit():
        parsed_year = int(fiscal_year.strip())
    selected_state = state.strip()

    raw_summary = public_finance_summary(
        session,
        fiscal_year=parsed_year,
        region_slug=selected_state or None,
    )
    totals = raw_summary.get("totals", {})
    summary = {
        **raw_summary,
        **totals,
        "execution_pct": totals.get("budget_execution_pct", 0.0),
    }

    region_ids: list[int] | None = None
    if selected_state:
        reg = session.exec(select(AdminRegion).where(AdminRegion.slug == selected_state)).first()
        if reg and reg.id is not None:
            region_ids = [reg.id]
            if reg.kind == "state":
                children = session.exec(select(AdminRegion.id).where(AdminRegion.parent_id == reg.id)).all()
                region_ids.extend([cid for cid in children if cid is not None])
        else:
            region_ids = []

    b_stmt = select(BudgetAllocation)
    p_stmt = select(ProcurementAward)
    g_stmt = select(GovernmentProject)
    if parsed_year is not None:
        b_stmt = b_stmt.where(BudgetAllocation.fiscal_year == parsed_year)
        g_stmt = g_stmt.where(GovernmentProject.fiscal_year == parsed_year)
    if region_ids is not None:
        if region_ids:
            b_stmt = b_stmt.where(BudgetAllocation.region_id.in_(region_ids))
            p_stmt = p_stmt.where(ProcurementAward.region_id.in_(region_ids))
            g_stmt = g_stmt.where(GovernmentProject.region_id.in_(region_ids))
        else:
            b_stmt = b_stmt.where(BudgetAllocation.id == -1)
            p_stmt = p_stmt.where(ProcurementAward.id == -1)
            g_stmt = g_stmt.where(GovernmentProject.id == -1)

    inst_map = {i.id: i for i in session.exec(select(Institution))}
    reg_map = {r.id: r for r in session.exec(select(AdminRegion))}

    budgets = [
        {
            "budget": b,
            "institution_name": inst_map[b.institution_id].name if b.institution_id in inst_map else "",
            "region_name": reg_map[b.region_id].name if b.region_id in reg_map else "",
        }
        for b in session.exec(b_stmt.order_by(BudgetAllocation.fiscal_year.desc(), BudgetAllocation.allocated_ngn.desc()).limit(100))
    ]
    awards = [
        {
            "award": a,
            "institution_name": inst_map[a.institution_id].name if a.institution_id in inst_map else "",
            "region_name": reg_map[a.region_id].name if a.region_id in reg_map else "",
        }
        for a in session.exec(p_stmt.order_by(ProcurementAward.amount_ngn.desc(), ProcurementAward.id.desc()).limit(100))
    ]
    projects = [
        {
            "project": g,
            "institution_name": inst_map[g.institution_id].name if g.institution_id in inst_map else "",
            "region_name": reg_map[g.region_id].name if g.region_id in reg_map else "",
        }
        for g in session.exec(g_stmt.order_by(GovernmentProject.budgeted_ngn.desc(), GovernmentProject.id.desc()).limit(100))
    ]

    states = sorted([r for r in reg_map.values() if r.kind == "state"], key=lambda r: r.name)
    years = sorted(
        {
            y
            for y in list(session.exec(select(BudgetAllocation.fiscal_year).distinct()))
            + list(session.exec(select(GovernmentProject.fiscal_year).distinct()))
            if y is not None
        },
        reverse=True,
    )

    return templates.TemplateResponse(
        request,
        "finance.html",
        {
            "title": "Public Finance, Procurement & Projects — Gov Insights",
            "active_nav": "finance",
            "summary": summary,
            "budgets": budgets,
            "awards": awards,
            "projects": projects,
            "states": states,
            "years": years,
            "selected_year": parsed_year or "",
            "selected_state": selected_state,
            "money_chain": follow_the_money_chain(
                session,
                fiscal_year=parsed_year,
                region_slug=selected_state or None,
            ),
        },
    )


@router.get("/regions/{slug}", response_class=HTMLResponse)
def region_detail_page(
    request: Request,
    slug: str,
    session: Session = Depends(get_session),
):
    profile = region_intelligence_profile(session, slug)
    if profile is None:
        return templates.TemplateResponse(
            request,
            "error.html",
            {
                "title": "Region Not Found — Gov Insights",
                "status_code": 404,
                "message": "The requested state, zone, or LGA could not be found.",
            },
            status_code=404,
        )
    region_name = profile["region"]["name"] if isinstance(profile["region"], dict) else profile["region"].name
    return templates.TemplateResponse(
        request,
        "region_detail.html",
        {
            "title": f"{region_name} Intelligence Profile — Gov Insights",
            "active_nav": "lgas",
            "profile": profile,
            "indicators_comparison": regional_indicators_comparison(session, region_slug=slug),
        },
    )


@router.get("/ask", response_class=HTMLResponse)
def ask_page(
    request: Request,
    q: str = Query(default=""),
    limit: int = Query(default=8, ge=1, le=30),
    session: Session = Depends(get_session),
):
    emb_client = get_embedding_client()
    query_vec = emb_client.embed(q) if (emb_client is not None and q.strip()) else None
    result = ask_gov_insights(
        session,
        q,
        limit=limit,
        query_vector=query_vec,
        embedding_model=emb_client.model if emb_client is not None else None,
    )
    changes = weekly_governance_changes(session, days=7)
    return templates.TemplateResponse(
        request,
        "ask.html",
        {
            "title": "Ask Gov Insights & Weekly Intelligence — Gov Insights",
            "active_nav": "ask",
            "q": q,
            "result": result,
            "changes": changes,
        },
    )


@router.get("/pro", response_class=HTMLResponse)
def pro_hub(
    request: Request,
    inquiry_saved: int = Query(default=0),
    signin_error: str = Query(default=""),
    session: Session = Depends(get_session),
):
    tier, subscriber = resolve_plan_tier(request, session)
    recent_reports = list(session.exec(select(GeneratedReport).order_by(GeneratedReport.id.desc()).limit(15)))
    return templates.TemplateResponse(
        request,
        "pro.html",
        {
            "title": "Gov Insights Pro — Institutional Intelligence Briefs",
            "active_nav": "pro",
            "current_tier": tier.value,
            "subscriber": subscriber,
            "catalog": REPORT_CATALOG,
            "recent_reports": recent_reports,
            "org_types": ORG_TYPES,
            "inquiry_saved": bool(inquiry_saved),
            "signin_error": signin_error or None,
        },
    )


@router.post("/pro/signin")
def pro_signin_post(
    subscriber_key: str = Form(default=""),
    session: Session = Depends(get_session),
):
    raw = subscriber_key.strip()
    digest = hash_subscriber_key(raw)
    sub = session.exec(
        select(SubscriberKey).where(SubscriberKey.key_hash == digest, SubscriberKey.active == True)
    ).first()
    if not sub:
        return RedirectResponse("/pro?signin_error=" + quote_plus("Invalid or inactive subscriber key."), status_code=303)
    resp = RedirectResponse("/pro", status_code=303)
    resp.set_cookie(
        key=PRO_COOKIE_NAME,
        value=raw,
        httponly=True,
        samesite="lax",
        secure=not get_settings().debug,
        path="/",
    )
    return resp


@router.post("/pro/signout")
def pro_signout_post():
    resp = RedirectResponse("/pro", status_code=303)
    resp.delete_cookie(PRO_COOKIE_NAME, path="/")
    return resp


@router.post("/pro/inquiry")
def pro_inquiry_post(
    org_name: str = Form(...),
    org_type: str = Form(default="other"),
    contact_name: str = Form(...),
    email: str = Form(...),
    needs: str = Form(default=""),
    _: None = Depends(rate_limit("pro_inquiry")),
    session: Session = Depends(get_session),
):
    session.add(
        ProInquiry(
            org_name=org_name.strip()[:160],
            org_type=(org_type or "other").strip()[:40],
            contact_name=contact_name.strip()[:120],
            email=email.strip()[:160],
            needs=needs.strip()[:1000],
            status="new",
        )
    )
    session.commit()
    return RedirectResponse("/pro?inquiry_saved=1", status_code=303)


@router.get("/pro/reports/{report_type}.pdf")
def pro_download_report_pdf(
    report_type: str,
    request: Request,
    period: str = Query(default=""),
    period_start: date | None = Query(default=None),
    period_end: date | None = Query(default=None),
    x_subscriber_key: str | None = Header(default=None),
    session: Session = Depends(get_session),
):
    if report_type not in REPORT_CATALOG:
        return Response(status_code=404)
    needed = required_feature_for_report(report_type)
    tier, _ = resolve_plan_tier(request, session, x_subscriber_key=x_subscriber_key)
    if needed not in features_for(tier):
        raise HTTPException(
            status_code=status.HTTP_402_PAYMENT_REQUIRED,
            detail=f"Gov Insights Pro subscription required for {needed.value}",
        )
    pdf_bytes, _ = generate_report_pdf(
        session,
        report_type,
        period_label=period or None,
        period_start=period_start,
        period_end=period_end,
        persist=True,
    )
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="gov-insights-{report_type}.pdf"'},
    )


@router.get("/pro/watchlists", response_class=HTMLResponse)
def pro_watchlists_page(
    request: Request,
    msg: str = Query(default=""),
    session: Session = Depends(get_session),
):
    subscriptions = list(
        session.exec(select(AlertSubscription).order_by(AlertSubscription.id.desc()).limit(100))
    )
    recent_events = list(
        session.exec(select(AlertEvent).order_by(AlertEvent.id.desc()).limit(50))
    )
    officials = list(
        session.exec(
            select(Official)
            .where(Official.active == True, Official.publication_status == "verified")  # noqa: E712
            .order_by(Official.name)
            .limit(100)
        )
    )
    projects = list(
        session.exec(
            select(GovernmentProject)
            .where(GovernmentProject.publication_status == "verified")
            .order_by(GovernmentProject.title)
            .limit(100)
        )
    )
    regions = list(
        session.exec(select(AdminRegion).where(AdminRegion.kind == "state").order_by(AdminRegion.name))
    )
    return templates.TemplateResponse(
        request,
        "pro_watchlists.html",
        {
            "title": "Watchlists & Alert Subscriptions — Gov Insights Pro",
            "active_nav": "pro",
            "subscriptions": subscriptions,
            "recent_events": recent_events,
            "officials": officials,
            "projects": projects,
            "regions": regions,
            "flash_msg": msg or None,
        },
    )


@router.post("/pro/watchlists")
def pro_watchlists_create(
    email: str = Form(default=""),
    webhook_url: str = Form(default=""),
    digest_mode: str = Form(default="instant"),
    official_id: str = Form(default=""),
    project_id: str = Form(default=""),
    region_id: str = Form(default=""),
    sector: str = Form(default=""),
    administration_label: str = Form(default=""),
    keyword: str = Form(default=""),
    session: Session = Depends(get_session),
):
    def _opt_int(raw: str) -> int | None:
        return int(raw.strip()) if raw.strip().isdigit() else None

    try:
        subscribe_watchlist(
            session,
            email=email.strip() or None,
            webhook_url=webhook_url.strip() or None,
            official_id=_opt_int(official_id),
            project_id=_opt_int(project_id),
            region_id=_opt_int(region_id),
            sector=sector.strip() or None,
            administration_label=administration_label.strip() or None,
            keyword=keyword.strip() or None,
            digest_mode=digest_mode.strip() or "instant",
        )
        session.commit()
        msg = "Watchlist subscription saved."
    except Exception as exc:  # noqa: BLE001
        msg = f"Could not create watchlist: {exc}"
    return RedirectResponse("/pro/watchlists?msg=" + quote_plus(msg), status_code=303)


@router.post("/pro/watchlists/{sub_id}/deactivate")
def pro_watchlists_deactivate(sub_id: int, session: Session = Depends(get_session)):
    sub = session.get(AlertSubscription, sub_id)
    if sub is not None:
        sub.active = False
        session.add(sub)
        session.commit()
        msg = f"Watchlist #{sub_id} deactivated."
    else:
        msg = "Watchlist not found."
    return RedirectResponse("/pro/watchlists?msg=" + quote_plus(msg), status_code=303)


@router.get("/alerts/unsubscribe/{token}", response_class=HTMLResponse)
def web_unsubscribe_alert(request: Request, token: str, session: Session = Depends(get_session)):
    ok = unsubscribe_by_token(session, token)
    return templates.TemplateResponse(
        request,
        "error.html",
        {
            "title": "Unsubscribed — Gov Insights" if ok else "Subscription Not Found — Gov Insights",
            "status_code": 200 if ok else 404,
            "message": (
                "Your watchlist alert subscription has been deactivated."
                if ok
                else "The unsubscribe link is invalid or has already expired."
            ),
        },
        status_code=200 if ok else 404,
    )
