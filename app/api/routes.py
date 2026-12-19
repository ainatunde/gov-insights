"""JSON REST API under /api/v1."""
from __future__ import annotations

from datetime import date

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, status
from fastapi.responses import Response
from pydantic import BaseModel
from sqlalchemy import func
from sqlmodel import Session, select

from app.alerts.service import subscribe_watchlist, unsubscribe_by_token
from app.analytics.coverage import national_coverage_report
from app.config import get_settings
from app.documents.service import source_health_summary
from app.analytics.finance import (
    electoral_history_summary,
    follow_the_money_chain,
    public_finance_summary,
    region_intelligence_profile,
)
from app.analytics.intelligence import ask_gov_insights, weekly_governance_changes
from app.analytics.velocity import trending_officials
from app.auth.entitlements import Feature, features_for, require_entitlement, resolve_plan_tier
from app.net.safe_url import UnsafeUrlError
from app.database import get_session
from app.governance.specialized import (
    diplomatic_country_profiles,
    regional_indicators_comparison,
)
from app.guardian.checks import run_all_checks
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
    JUDICIAL_CASE_KINDS,
    JUDICIAL_DISPOSITIONS,
    POLICY_KINDS,
    POLICY_STATUSES,
    ActivityEvent,
    AdminRegion,
    AlertEvent,
    AuditFinding,
    BudgetAllocation,
    CuratedItem,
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
    PublicDocument,
    Source,
)
from app.people.succession import seat_coverage_summary, seat_timeline, vacant_seats
from app.people.temporal import current_clause
from app.projects.insights import projects_intelligence_insights
from app.projects.registry import project_financial_breakdown
from app.relationships.graph import ego_network, find_paths, shared_connections
from app.reports.generator import REPORT_CATALOG, generate_report_pdf, required_feature_for_report
from app.web.ratelimit import rate_limit

router = APIRouter(prefix="/api/v1", tags=["api"])


@router.get("/health")
def api_health(session: Session = Depends(get_session)):
    report = run_all_checks(session)
    return {"status": "ok", "guardian": report}


@router.get("/trending")
def api_trending(
    days: int = Query(default=7, ge=1, le=90),
    limit: int = Query(default=10, ge=1, le=50),
    session: Session = Depends(get_session),
):
    rows = trending_officials(session, days=days, limit=limit)
    return {
        "days": days,
        "note": "Media coverage volume across RSS, Google News, and GDELT — not an approval or popularity metric.",
        "items": [
            {
                "official": r["official"].model_dump() if hasattr(r["official"], "model_dump") else r["official"],
                "mentions_7d": r["mentions_7d"],
                "mentions_24h": r["mentions_24h"],
                "avg_sentiment": r["avg_sentiment"],
                "label": r["label"],
            }
            for r in rows
        ],
    }


@router.get("/officials")
def api_officials(
    q: str = Query(default=""),
    branch: str = Query(default=""),
    state: str = Query(default=""),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    session: Session = Depends(get_session),
):
    stmt = select(Official).where(
        Official.active == True,
        Official.publication_status == "verified",
    )
    if q.strip():
        like = f"%{q.strip()}%"
        stmt = stmt.where(Official.name.ilike(like) | Official.summary.ilike(like))
    if state.strip():
        reg = session.exec(select(AdminRegion).where(AdminRegion.slug == state.strip())).first()
        if reg:
            stmt = stmt.where(Official.state_region_id == reg.id)

    rows = list(session.exec(stmt.order_by(Official.name)))
    if branch.strip():
        branch_ids = {
            p.official_id
            for p in session.exec(select(Position).where(Position.branch == branch.strip(), current_clause()))
        }
        rows = [o for o in rows if o.id in branch_ids]

    total = len(rows)
    sliced = rows[offset : offset + limit]
    return {"total": total, "items": [o.model_dump() for o in sliced]}


@router.get("/officials/{slug}")
def api_official_detail(slug: str, session: Session = Depends(get_session)):
    official = session.exec(
        select(Official).where(
            Official.slug == slug,
            Official.active == True,
            Official.publication_status == "verified",
        )
    ).first()
    if not official:
        raise HTTPException(status_code=404, detail="Official not found")

    positions = list(session.exec(select(Position).where(Position.official_id == official.id)))
    inst_ids = {p.institution_id for p in positions}
    edus = list(session.exec(select(EducationRecord).where(EducationRecord.official_id == official.id)))
    inst_ids.update(e.institution_id for e in edus)
    insts = {i.id: i.model_dump() for i in session.exec(select(Institution).where(Institution.id.in_(list(inst_ids))))} if inst_ids else {}

    parties = list(session.exec(select(PartyMembership).where(PartyMembership.official_id == official.id)))
    activities = list(session.exec(select(ActivityEvent).where(ActivityEvent.official_id == official.id)))
    gkg_links = list(session.exec(select(GkgArticleOfficial).where(GkgArticleOfficial.official_id == official.id)))
    gkg_ids = [lnk.article_id for lnk in gkg_links]
    gkg_articles = list(session.exec(select(GkgArticle).where(GkgArticle.id.in_(gkg_ids)).limit(20))) if gkg_ids else []

    return {
        "official": official.model_dump(),
        "current_positions": [
            {**p.model_dump(), "institution": insts.get(p.institution_id)}
            for p in positions
            if p.ended_on is None and p.temporal_status == "current"
        ],
        "past_positions": [
            {**p.model_dump(), "institution": insts.get(p.institution_id)}
            for p in positions
            if p.temporal_status in ("former", "historical") or p.ended_on is not None
        ],
        "education": [{**e.model_dump(), "institution": insts.get(e.institution_id)} for e in edus],
        "party_history": [p.model_dump() for p in parties],
        "activities": [a.model_dump() for a in activities],
        "gdelt_articles": [g.model_dump() for g in gkg_articles],
    }


@router.get("/officials/{slug}/relationships")
def api_official_relationships(
    slug: str,
    relation: str = Query(default=""),
    min_confidence: float = Query(default=0.0, ge=0.0, le=1.0),
    max_hops: int = Query(default=1, ge=1, le=2),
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
        raise HTTPException(status_code=404, detail="Official not found")
    return ego_network(
        session,
        official.id,
        relation_filter=relation or None,
        min_confidence=min_confidence,
        max_hops=max_hops,
    )


@router.get("/connections/path")
def api_connection_path(
    a: str = Query(..., description="Slug of first official"),
    b: str = Query(..., description="Slug of second official"),
    max_hops: int = Query(default=4, ge=1, le=6),
    include_shared: bool = Query(default=False),
    session: Session = Depends(get_session),
):
    off_a = session.exec(
        select(Official).where(Official.slug == a, Official.active == True, Official.publication_status == "verified")
    ).first()
    off_b = session.exec(
        select(Official).where(Official.slug == b, Official.active == True, Official.publication_status == "verified")
    ).first()
    if not off_a or not off_b or off_a.id is None or off_b.id is None:
        raise HTTPException(status_code=404, detail="One or both officials not found")
    paths = find_paths(
        session,
        off_a.id,
        off_b.id,
        max_hops=max_hops,
        include_shared_attributes=include_shared,
    )
    return {"from": off_a.slug, "to": off_b.slug, "include_shared": include_shared, "paths": paths}


@router.get("/seats/coverage")
def api_seat_coverage(session: Session = Depends(get_session)):
    return seat_coverage_summary(session)


@router.get("/coverage")
def api_national_coverage(session: Session = Depends(get_session)):
    return national_coverage_report(session)


@router.get("/intelligence/changes")
def api_intelligence_changes(
    days: int = Query(default=7, ge=1, le=90),
    session: Session = Depends(get_session),
):
    return weekly_governance_changes(session, days=days)


@router.get("/ask")
def api_ask_gov_insights(
    q: str = Query(default=""),
    limit: int = Query(default=8, ge=1, le=30),
    session: Session = Depends(get_session),
):
    return ask_gov_insights(session, q, limit=limit)


@router.get("/seats/vacancies")
def api_seat_vacancies(session: Session = Depends(get_session)):
    rows = vacant_seats(session)
    return {
        "count": len(rows),
        "items": [
            {
                "seat_slug": r["seat_slug"],
                "title": r["title"],
                "institution": r["institution"].model_dump() if r["institution"] else None,
                "last_holder": r["last_holder"].model_dump() if r["last_holder"] else None,
                "vacated_on": r["vacated_on"].isoformat() if r["vacated_on"] else None,
            }
            for r in rows
        ],
    }


@router.get("/seats/{seat_slug}")
def api_seat_timeline(seat_slug: str, session: Session = Depends(get_session)):
    data = seat_timeline(session, seat_slug)
    if not data["holders"]:
        raise HTTPException(status_code=404, detail="Seat not found")
    return {
        "seat_slug": data["seat_slug"],
        "is_vacant": data["is_vacant"],
        "institution": data["institution"].model_dump() if data["institution"] else None,
        "holders": [
            {
                "official": h["official"].model_dump(),
                "position": h["position"].model_dump(),
                "tenure_days": h["tenure_days"],
                "is_acting": h["is_acting"],
            }
            for h in data["holders"]
        ],
    }


@router.get("/connections/shared")
def api_connection_shared(
    a: str = Query(..., description="Slug of first official"),
    b: str = Query(..., description="Slug of second official"),
    session: Session = Depends(get_session),
):
    off_a = session.exec(
        select(Official).where(Official.slug == a, Official.active == True, Official.publication_status == "verified")
    ).first()
    off_b = session.exec(
        select(Official).where(Official.slug == b, Official.active == True, Official.publication_status == "verified")
    ).first()
    if not off_a or not off_b or off_a.id is None or off_b.id is None:
        raise HTTPException(status_code=404, detail="One or both officials not found")
    data = shared_connections(session, off_a.id, off_b.id)
    return {
        "from": off_a.slug,
        "to": off_b.slug,
        "shared_schools": [
            {"institution": s["institution"].model_dump(), "a_years": s["a_years"], "b_years": s["b_years"]}
            for s in data["shared_schools"]
        ],
        "shared_institutions": [
            {"institution": i["institution"].model_dump(), "a_titles": i["a_titles"], "b_titles": i["b_titles"]}
            for i in data["shared_institutions"]
        ],
        "same_state": data["same_state"].model_dump() if data["same_state"] else None,
        "same_lga": data["same_lga"].model_dump() if data["same_lga"] else None,
        "mutual_colleagues": [
            {"official": m["official"].model_dump(), "edge_to_a": m["edge_to_a"].relation, "edge_to_b": m["edge_to_b"].relation}
            for m in data["mutual_colleagues"]
        ],
    }


@router.get("/institutions")
def api_institutions(
    kind: str = Query(default=""),
    q: str = Query(default=""),
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    session: Session = Depends(get_session),
):
    stmt = select(Institution).where(Institution.active == True)
    if kind.strip():
        stmt = stmt.where(Institution.kind == kind.strip())
    if q.strip():
        stmt = stmt.where(Institution.name.ilike(f"%{q.strip()}%"))
    all_items = list(session.exec(stmt.order_by(Institution.name)))
    return {"total": len(all_items), "items": [i.model_dump() for i in all_items[offset : offset + limit]]}


@router.get("/regions")
def api_regions(
    kind: str = Query(default="state"),
    parent_slug: str = Query(default=""),
    session: Session = Depends(get_session),
):
    stmt = select(AdminRegion).where(AdminRegion.kind == kind)
    if parent_slug.strip():
        parent = session.exec(select(AdminRegion).where(AdminRegion.slug == parent_slug.strip())).first()
        if parent:
            stmt = stmt.where(AdminRegion.parent_id == parent.id)
    rows = list(session.exec(stmt.order_by(AdminRegion.name)))
    return {"count": len(rows), "items": [r.model_dump() for r in rows]}


@router.get("/moves")
def api_moves(limit: int = Query(default=50, ge=1, le=200), session: Session = Depends(get_session)):
    rows = list(
        session.exec(
            select(OfficeMove).where(OfficeMove.status == "approved").order_by(OfficeMove.id.desc()).limit(limit)
        )
    )
    return {"items": [m.model_dump() for m in rows]}


@router.get("/news")
def api_news(limit: int = Query(default=50, ge=1, le=200), session: Session = Depends(get_session)):
    rows = list(session.exec(select(CuratedItem).order_by(CuratedItem.id.desc()).limit(limit)))
    return {"items": [i.model_dump() for i in rows]}


@router.get("/search")
def api_search(q: str = Query(..., min_length=1), session: Session = Depends(get_session)):
    like = f"%{q.strip()}%"
    officials = list(
        session.exec(
            select(Official)
            .where(Official.publication_status == "verified", Official.name.ilike(like))
            .limit(15)
        )
    )
    institutions = list(session.exec(select(Institution).where(Institution.name.ilike(like)).limit(15)))
    regions = list(session.exec(select(AdminRegion).where(AdminRegion.name.ilike(like)).limit(15)))
    projects = list(
        session.exec(
            select(GovernmentProject)
            .where(
                GovernmentProject.publication_status == "verified",
                (GovernmentProject.title.ilike(like) | GovernmentProject.aliases_json.ilike(like)),
            )
            .limit(15)
        )
    )
    decisions = list(
        session.exec(
            select(GovernmentDecision)
            .where(
                GovernmentDecision.publication_status == "verified",
                (GovernmentDecision.title.ilike(like) | GovernmentDecision.summary.ilike(like)),
            )
            .limit(15)
        )
    )
    policies = list(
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
            .limit(15)
        )
    )
    documents = list(
        session.exec(
            select(PublicDocument)
            .where(
                PublicDocument.publication_status == "verified",
                (PublicDocument.title.ilike(like) | PublicDocument.summary.ilike(like)),
            )
            .limit(15)
        )
    )
    bills = list(
        session.exec(
            select(LegislativeBill)
            .where(
                LegislativeBill.publication_status == "verified",
                (LegislativeBill.title.ilike(like) | LegislativeBill.bill_number.ilike(like)),
            )
            .limit(15)
        )
    )
    cases = list(
        session.exec(
            select(JudicialCase)
            .where(
                JudicialCase.publication_status == "verified",
                (JudicialCase.title.ilike(like) | JudicialCase.suit_number.ilike(like)),
            )
            .limit(15)
        )
    )
    audits = list(
        session.exec(
            select(AuditFinding)
            .where(
                AuditFinding.publication_status == "verified",
                (AuditFinding.title.ilike(like) | AuditFinding.summary.ilike(like)),
            )
            .limit(15)
        )
    )
    diplomacy = list(
        session.exec(
            select(DiplomaticEngagement)
            .where(
                DiplomaticEngagement.publication_status == "verified",
                (
                    DiplomaticEngagement.title.ilike(like)
                    | DiplomaticEngagement.partner_country_code.ilike(like)
                ),
            )
            .limit(15)
        )
    )
    counts = {
        "officials": session.exec(select(func.count(Official.id))).one(),
        "institutions": session.exec(select(func.count(Institution.id))).one(),
        "projects": session.exec(
            select(func.count(GovernmentProject.id)).where(GovernmentProject.publication_status == "verified")
        ).one(),
        "decisions": session.exec(
            select(func.count(GovernmentDecision.id)).where(GovernmentDecision.publication_status == "verified")
        ).one(),
        "policies": session.exec(
            select(func.count(PolicyRegulation.id)).where(PolicyRegulation.publication_status == "verified")
        ).one(),
        "documents": session.exec(
            select(func.count(PublicDocument.id)).where(PublicDocument.publication_status == "verified")
        ).one(),
        "bills": session.exec(
            select(func.count(LegislativeBill.id)).where(LegislativeBill.publication_status == "verified")
        ).one(),
        "cases": session.exec(
            select(func.count(JudicialCase.id)).where(JudicialCase.publication_status == "verified")
        ).one(),
        "audits": session.exec(
            select(func.count(AuditFinding.id)).where(AuditFinding.publication_status == "verified")
        ).one(),
        "diplomacy": session.exec(
            select(func.count(DiplomaticEngagement.id)).where(DiplomaticEngagement.publication_status == "verified")
        ).one(),
    }
    return {
        "officials": [o.model_dump() for o in officials],
        "institutions": [i.model_dump() for i in institutions],
        "regions": [r.model_dump() for r in regions],
        "projects": [p.model_dump(mode="json") for p in projects],
        "decisions": [d.model_dump(mode="json") for d in decisions],
        "policies": [p.model_dump(mode="json") for p in policies],
        "documents": [d.model_dump(mode="json") for d in documents],
        "bills": [b.model_dump(mode="json") for b in bills],
        "cases": [c.model_dump(mode="json") for c in cases],
        "audits": [a.model_dump(mode="json") for a in audits],
        "diplomacy": [d.model_dump(mode="json") for d in diplomacy],
        "totals": counts,
    }


@router.get("/metrics")
def api_metrics(session: Session = Depends(get_session)):
    settings = get_settings()
    guardian = run_all_checks(session)
    alert_counts = {
        st: session.exec(select(func.count(AlertEvent.id)).where(AlertEvent.status == st)).one()
        for st in ("queued", "sent", "failed", "permanently_failed")
    }
    recent_runs = [
        {
            "id": r.id,
            "job_name": r.job_name,
            "status": r.status,
            "started_at": r.started_at.isoformat() if r.started_at else None,
            "finished_at": r.finished_at.isoformat() if r.finished_at else None,
            "error": r.error,
        }
        for r in session.exec(select(OperationalRun).order_by(OperationalRun.id.desc()).limit(10))
    ]
    return {
        "counts": {
            "officials": session.exec(select(func.count(Official.id))).one(),
            "institutions": session.exec(select(func.count(Institution.id))).one(),
            "regions": session.exec(select(func.count(AdminRegion.id))).one(),
            "projects": session.exec(select(func.count(GovernmentProject.id))).one(),
            "decisions": session.exec(select(func.count(GovernmentDecision.id))).one(),
            "policies": session.exec(select(func.count(PolicyRegulation.id))).one(),
            "documents": session.exec(select(func.count(PublicDocument.id))).one(),
            "bills": session.exec(select(func.count(LegislativeBill.id))).one(),
            "cases": session.exec(select(func.count(JudicialCase.id))).one(),
            "audits": session.exec(select(func.count(AuditFinding.id))).one(),
            "diplomacy": session.exec(select(func.count(DiplomaticEngagement.id))).one(),
            "reports": session.exec(select(func.count(GeneratedReport.id))).one(),
        },
        "guardian_overall": guardian["overall"],
        "guardian_checks_count": len(guardian["checks"]),
        "source_health": source_health_summary(session),
        "alerts": alert_counts,
        "recent_runs": recent_runs,
        "runtime": {
            "use_task_queue": bool(settings.use_task_queue),
            "embeddings_enabled": bool((settings.embeddings_url or "").strip()),
            "smtp_enabled": bool((settings.smtp_host or "").strip()),
        },
    }


@router.get("/pro/reports")
def api_pro_reports(session: Session = Depends(get_session)):
    recent = list(session.exec(select(GeneratedReport).order_by(GeneratedReport.id.desc()).limit(20)))
    return {
        "catalog": REPORT_CATALOG,
        "recent": [r.model_dump() for r in recent],
    }


@router.get("/pro/reports/archive")
def api_pro_reports_archive(
    report_type: str = Query(default=""),
    limit: int = Query(default=50, ge=1, le=200),
    _: object = Depends(require_entitlement(Feature.PRO_REPORTS_WEEKLY)),
    session: Session = Depends(get_session),
):
    stmt = select(GeneratedReport)
    if report_type.strip():
        stmt = stmt.where(GeneratedReport.report_type == report_type.strip())
    rows = list(session.exec(stmt.order_by(GeneratedReport.id.desc()).limit(limit)))
    return {
        "count": len(rows),
        "editions": [
            {
                "id": r.id,
                "report_type": r.report_type,
                "title": r.title,
                "period_label": r.period_label,
                "period_start": r.period_start.isoformat() if r.period_start else None,
                "period_end": r.period_end.isoformat() if r.period_end else None,
                "bytes_size": r.bytes_size,
                "created_at": r.created_at.isoformat() if r.created_at else None,
            }
            for r in rows
        ],
    }


@router.get("/pro/reports/{report_type}.pdf")
def api_pro_report_pdf(
    report_type: str,
    request: Request,
    period: str = Query(default=""),
    period_start: date | None = Query(default=None),
    period_end: date | None = Query(default=None),
    x_subscriber_key: str | None = Header(default=None),
    session: Session = Depends(get_session),
):
    if report_type not in REPORT_CATALOG:
        raise HTTPException(status_code=404, detail="Unknown report type")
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


class WatchlistCreatePayload(BaseModel):
    official_id: int | None = None
    institution_id: int | None = None
    region_id: int | None = None
    project_id: int | None = None
    sector: str | None = None
    administration_label: str | None = None
    keyword: str | None = None
    email: str | None = None
    webhook_url: str | None = None
    digest_mode: str = "instant"


@router.post("/watchlists", status_code=201)
def api_create_watchlist(
    payload: WatchlistCreatePayload,
    _: None = Depends(rate_limit("api_watchlist", max_requests=20, window_seconds=60)),
    session: Session = Depends(get_session),
):
    try:
        sub = subscribe_watchlist(
            session,
            official_id=payload.official_id,
            institution_id=payload.institution_id,
            region_id=payload.region_id,
            project_id=payload.project_id,
            sector=payload.sector,
            administration_label=payload.administration_label,
            keyword=payload.keyword,
            email=payload.email,
            webhook_url=payload.webhook_url,
            digest_mode=payload.digest_mode,
        )
    except (ValueError, UnsafeUrlError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {
        "id": sub.id,
        "official_id": sub.official_id,
        "institution_id": sub.institution_id,
        "region_id": sub.region_id,
        "project_id": sub.project_id,
        "sector": sub.sector,
        "administration_label": sub.administration_label,
        "keyword": sub.keyword,
        "digest_mode": sub.digest_mode,
        "active": sub.active,
        "unsubscribe_token": sub.unsubscribe_token,
        "unsubscribe_url": f"/alerts/unsubscribe/{sub.unsubscribe_token}",
    }


@router.get("/alerts/unsubscribe/{token}")
def api_unsubscribe_alert(token: str, session: Session = Depends(get_session)):
    ok = unsubscribe_by_token(session, token)
    if not ok:
        raise HTTPException(status_code=404, detail="Unsubscribe token not found")
    return {"ok": True, "unsubscribed": True}


def _scope_region_ids(session: Session, region_slug: str) -> list[int] | None:
    slug = region_slug.strip()
    if not slug:
        return None
    region = session.exec(select(AdminRegion).where(AdminRegion.slug == slug)).first()
    if region is None or region.id is None:
        return []
    ids = [region.id]
    if region.kind == "state":
        children = session.exec(select(AdminRegion.id).where(AdminRegion.parent_id == region.id)).all()
        ids.extend([cid for cid in children if cid is not None])
    elif region.kind == "zone":
        states = list(session.exec(select(AdminRegion).where(AdminRegion.parent_id == region.id)))
        for st in states:
            if st.id is not None:
                ids.append(st.id)
                lgas = session.exec(select(AdminRegion.id).where(AdminRegion.parent_id == st.id)).all()
                ids.extend([lid for lid in lgas if lid is not None])
    return ids


@router.get("/finance/summary")
def api_finance_summary(
    fiscal_year: int | None = Query(default=None),
    region_slug: str = Query(default=""),
    institution_slug: str = Query(default=""),
    session: Session = Depends(get_session),
):
    return public_finance_summary(
        session,
        fiscal_year=fiscal_year,
        region_slug=region_slug.strip() or None,
        institution_slug=institution_slug.strip() or None,
    )


@router.get("/finance/budgets")
def api_finance_budgets(
    fiscal_year: int | None = Query(default=None),
    region_slug: str = Query(default=""),
    sector: str = Query(default=""),
    limit: int = Query(default=50, ge=1, le=200),
    session: Session = Depends(get_session),
):
    stmt = select(BudgetAllocation)
    if fiscal_year is not None:
        stmt = stmt.where(BudgetAllocation.fiscal_year == fiscal_year)
    if sector.strip():
        stmt = stmt.where(BudgetAllocation.sector == sector.strip().lower())
    rids = _scope_region_ids(session, region_slug)
    if rids is not None:
        if not rids:
            return {"count": 0, "items": []}
        stmt = stmt.where(BudgetAllocation.region_id.in_(rids))
    rows = list(session.exec(stmt.order_by(BudgetAllocation.fiscal_year.desc(), BudgetAllocation.allocated_ngn.desc()).limit(limit)))
    return {"count": len(rows), "items": [r.model_dump(mode="json") for r in rows]}


@router.get("/finance/procurement")
def api_finance_procurement(
    region_slug: str = Query(default=""),
    contractor: str = Query(default=""),
    limit: int = Query(default=50, ge=1, le=200),
    session: Session = Depends(get_session),
):
    stmt = select(ProcurementAward)
    if contractor.strip():
        stmt = stmt.where(ProcurementAward.contractor_name.ilike(f"%{contractor.strip()}%"))
    rids = _scope_region_ids(session, region_slug)
    if rids is not None:
        if not rids:
            return {"count": 0, "items": []}
        stmt = stmt.where(ProcurementAward.region_id.in_(rids))
    rows = list(session.exec(stmt.order_by(ProcurementAward.amount_ngn.desc(), ProcurementAward.id.desc()).limit(limit)))
    return {"count": len(rows), "items": [r.model_dump(mode="json") for r in rows]}


@router.get("/finance/projects")
def api_finance_projects(
    region_slug: str = Query(default=""),
    status: str = Query(default=""),
    sector: str = Query(default=""),
    limit: int = Query(default=50, ge=1, le=200),
    session: Session = Depends(get_session),
):
    stmt = select(GovernmentProject)
    if status.strip():
        stmt = stmt.where(GovernmentProject.status == status.strip().lower())
    if sector.strip():
        stmt = stmt.where(GovernmentProject.sector == sector.strip().lower())
    rids = _scope_region_ids(session, region_slug)
    if rids is not None:
        if not rids:
            return {"count": 0, "items": []}
        stmt = stmt.where(GovernmentProject.region_id.in_(rids))
    rows = list(session.exec(stmt.order_by(GovernmentProject.budgeted_ngn.desc(), GovernmentProject.id.desc()).limit(limit)))
    return {"count": len(rows), "items": [r.model_dump(mode="json") for r in rows]}


@router.get("/elections")
def api_elections(
    election_year: int | None = Query(default=None),
    region_slug: str = Query(default=""),
    seat_slug: str = Query(default=""),
    party_slug: str = Query(default=""),
    session: Session = Depends(get_session),
):
    return electoral_history_summary(
        session,
        election_year=election_year,
        region_slug=region_slug.strip() or None,
        seat_slug=seat_slug.strip() or None,
        party_slug=party_slug.strip() or None,
    )


@router.get("/regions/{slug}/intelligence")
def api_region_intelligence(slug: str, session: Session = Depends(get_session)):
    profile = region_intelligence_profile(session, slug)
    if profile is None:
        raise HTTPException(status_code=404, detail="Region not found")
    return profile


@router.get("/projects/insights")
def api_projects_insights(session: Session = Depends(get_session)):
    return projects_intelligence_insights(session)


@router.get("/projects")
def api_projects_list(
    q: str = Query(default=""),
    state: str = Query(default=""),
    lga: str = Query(default=""),
    sector: str = Query(default=""),
    commitment_kind: str = Query(default=""),
    status: str = Query(default=""),
    institution_slug: str = Query(default=""),
    official_slug: str = Query(default=""),
    administration: str = Query(default=""),
    min_ngn: float | None = Query(default=None),
    view: str = Query(default="all"),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    session: Session = Depends(get_session),
):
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
    if min_ngn is not None:
        stmt = stmt.where(GovernmentProject.budgeted_ngn >= min_ngn)

    region_filter = lga.strip() or state.strip()
    if region_filter:
        rids = _scope_region_ids(session, region_filter) or []
        if not rids:
            return {"count": 0, "total": 0, "items": []}
        stmt = stmt.where(GovernmentProject.region_id.in_(rids))

    if institution_slug.strip():
        inst = session.exec(select(Institution).where(Institution.slug == institution_slug.strip())).first()
        if not inst or inst.id is None:
            return {"count": 0, "total": 0, "items": []}
        role_pids = session.exec(
            select(ProjectOrganizationRole.project_id).where(ProjectOrganizationRole.institution_id == inst.id)
        ).all()
        if role_pids:
            stmt = stmt.where(
                (GovernmentProject.institution_id == inst.id) | GovernmentProject.id.in_(list(role_pids))
            )
        else:
            stmt = stmt.where(GovernmentProject.institution_id == inst.id)

    if official_slug.strip():
        off = session.exec(
            select(Official).where(
                Official.slug == official_slug.strip(),
                Official.active == True,
                Official.publication_status == "verified",
            )
        ).first()
        if not off or off.id is None:
            return {"count": 0, "total": 0, "items": []}
        attr_pids = session.exec(
            select(ProjectOfficialAttribution.project_id).where(ProjectOfficialAttribution.official_id == off.id)
        ).all()
        if attr_pids:
            stmt = stmt.where(
                (GovernmentProject.overseeing_official_id == off.id) | GovernmentProject.id.in_(list(attr_pids))
            )
        else:
            stmt = stmt.where(GovernmentProject.overseeing_official_id == off.id)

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

    all_rows = list(session.exec(stmt.order_by(GovernmentProject.budgeted_ngn.desc(), GovernmentProject.id.desc())))
    if view_key == "deadlines":
        today = date.today()
        all_rows = [
            p
            for p in all_rows
            if (p.revised_completion_on or p.original_completion_on or p.expected_completion_on or p.mou_expires_on)
            and p.status not in ("completed", "commissioned", "operational", "delivering_benefits", "cancelled", "abandoned", "mou_expired")
            and (p.revised_completion_on or p.original_completion_on or p.expected_completion_on or p.mou_expires_on) >= today
        ]
    elif view_key == "followup":
        all_rows = [
            p
            for p in all_rows
            if p.status in ("proposed", "announced", "mou_signed", "delayed", "suspended", "status_unconfirmed", "stalled")
        ]

    total = len(all_rows)
    page_rows = all_rows[offset : offset + limit]
    return {"count": len(page_rows), "total": total, "items": [p.model_dump(mode="json") for p in page_rows]}


@router.get("/projects/{slug}")
def api_project_detail(slug: str, session: Session = Depends(get_session)):
    proj = session.exec(
        select(GovernmentProject).where(
            GovernmentProject.slug == slug,
            GovernmentProject.publication_status == "verified",
        )
    ).first()
    if proj is None or proj.id is None:
        raise HTTPException(status_code=404, detail="Project not found")

    timeline = list(
        session.exec(
            select(ProjectStatusEvent)
            .where(ProjectStatusEvent.project_id == proj.id)
            .order_by(ProjectStatusEvent.event_date.desc(), ProjectStatusEvent.id.desc())
        )
    )
    attr_rows = list(
        session.exec(select(ProjectOfficialAttribution).where(ProjectOfficialAttribution.project_id == proj.id))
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
    org_rows = list(
        session.exec(select(ProjectOrganizationRole).where(ProjectOrganizationRole.project_id == proj.id))
    )
    inst_ids = [r.institution_id for r in org_rows]
    inst_map = (
        {i.id: i for i in session.exec(select(Institution).where(Institution.id.in_(inst_ids)))}
        if inst_ids
        else {}
    )
    rel_out = list(session.exec(select(ProjectRelation).where(ProjectRelation.source_project_id == proj.id)))
    rel_in = list(session.exec(select(ProjectRelation).where(ProjectRelation.target_project_id == proj.id)))
    runs = list(
        session.exec(
            select(ProjectMonitoringRun)
            .where(ProjectMonitoringRun.project_id == proj.id)
            .order_by(ProjectMonitoringRun.ran_at.desc())
            .limit(10)
        )
    )
    return {
        "project": proj.model_dump(mode="json"),
        "financials": project_financial_breakdown(session, proj.id),
        "timeline": [t.model_dump(mode="json") for t in timeline],
        "officials": [
            {**a.model_dump(mode="json"), "official": off_map[a.official_id].model_dump(mode="json")}
            for a in attr_rows
            if a.official_id in off_map
        ],
        "organizations": [
            {**r.model_dump(mode="json"), "institution": inst_map[r.institution_id].model_dump(mode="json")}
            for r in org_rows
            if r.institution_id in inst_map
        ],
        "related_projects": {
            "outgoing": [r.model_dump(mode="json") for r in rel_out],
            "incoming": [r.model_dump(mode="json") for r in rel_in],
        },
        "monitoring_runs": [m.model_dump(mode="json") for m in runs],
    }


@router.get("/projects/{slug}/timeline")
def api_project_timeline(slug: str, session: Session = Depends(get_session)):
    proj = session.exec(
        select(GovernmentProject).where(
            GovernmentProject.slug == slug,
            GovernmentProject.publication_status == "verified",
        )
    ).first()
    if proj is None or proj.id is None:
        raise HTTPException(status_code=404, detail="Project not found")
    rows = list(
        session.exec(
            select(ProjectStatusEvent)
            .where(ProjectStatusEvent.project_id == proj.id)
            .order_by(ProjectStatusEvent.event_date.desc(), ProjectStatusEvent.id.desc())
        )
    )
    return {"slug": proj.slug, "canonical_uid": proj.canonical_uid, "events": [r.model_dump(mode="json") for r in rows]}


@router.get("/projects/{slug}/financials")
def api_project_financials(slug: str, session: Session = Depends(get_session)):
    proj = session.exec(
        select(GovernmentProject).where(
            GovernmentProject.slug == slug,
            GovernmentProject.publication_status == "verified",
        )
    ).first()
    if proj is None or proj.id is None:
        raise HTTPException(status_code=404, detail="Project not found")
    return {"slug": proj.slug, "canonical_uid": proj.canonical_uid, **project_financial_breakdown(session, proj.id)}


@router.get("/sources/health")
def api_sources_health(session: Session = Depends(get_session)):
    sources = list(session.exec(select(Source).order_by(Source.trust_tier, Source.name)))
    return {
        **source_health_summary(session),
        "sources": [
            {
                "id": s.id,
                "slug": s.slug,
                "name": s.name,
                "source_type": s.source_type,
                "trust_tier": s.trust_tier,
                "url": s.url,
                "active": s.active,
                "consecutive_failures": s.consecutive_failures,
                "last_http_status": s.last_http_status,
                "last_success_at": s.last_success_at.isoformat() if s.last_success_at else None,
                "last_fetched_at": s.last_fetched_at.isoformat() if s.last_fetched_at else None,
                "last_error": s.last_error,
            }
            for s in sources
        ],
    }


@router.get("/documents")
def api_documents_list(
    doc_kind: str = Query(default=""),
    status_filter: str = Query(default="", alias="status"),
    q: str = Query(default=""),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    session: Session = Depends(get_session),
):
    stmt = select(PublicDocument).where(PublicDocument.publication_status == "verified")
    if doc_kind and doc_kind in DOCUMENT_KINDS:
        stmt = stmt.where(PublicDocument.doc_kind == doc_kind)
    if status_filter and status_filter in DOCUMENT_STATUSES:
        stmt = stmt.where(PublicDocument.status == status_filter)
    if q.strip():
        like = f"%{q.strip()}%"
        stmt = stmt.where((PublicDocument.title.ilike(like)) | (PublicDocument.summary.ilike(like)))
    rows = list(
        session.exec(
            stmt.order_by(PublicDocument.published_on.desc(), PublicDocument.id.desc())
            .offset(offset)
            .limit(limit)
        )
    )
    return {
        "total": len(rows),
        "items": [r.model_dump(mode="json") for r in rows],
    }


@router.get("/documents/{slug}")
def api_document_detail(slug: str, session: Session = Depends(get_session)):
    doc = session.exec(
        select(PublicDocument).where(
            PublicDocument.slug == slug,
            PublicDocument.publication_status == "verified",
        )
    ).first()
    if doc is None or doc.id is None:
        raise HTTPException(status_code=404, detail="Document not found")
    versions = list(
        session.exec(
            select(DocumentVersion)
            .where(DocumentVersion.document_id == doc.id)
            .order_by(DocumentVersion.version_number.desc())
        )
    )
    links = list(
        session.exec(select(DocumentEntityLink).where(DocumentEntityLink.document_id == doc.id))
    )
    source = session.get(Source, doc.source_id) if doc.source_id is not None else None
    inst = session.get(Institution, doc.institution_id) if doc.institution_id is not None else None
    region = session.get(AdminRegion, doc.region_id) if doc.region_id is not None else None
    return {
        "document": doc.model_dump(mode="json"),
        "source": source.model_dump(mode="json") if source else None,
        "institution": inst.model_dump(mode="json") if inst else None,
        "region": region.model_dump(mode="json") if region else None,
        "versions": [v.model_dump(mode="json") for v in versions],
        "entity_links": [lnk.model_dump(mode="json") for lnk in links],
    }


@router.get("/decisions")
def api_decisions_list(
    decision_kind: str = Query(default=""),
    implementation_status: str = Query(default=""),
    q: str = Query(default=""),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    session: Session = Depends(get_session),
):
    stmt = select(GovernmentDecision).where(GovernmentDecision.publication_status == "verified")
    if decision_kind and decision_kind in DECISION_KINDS:
        stmt = stmt.where(GovernmentDecision.decision_kind == decision_kind)
    if implementation_status and implementation_status in DECISION_IMPLEMENTATION_STATUSES:
        stmt = stmt.where(GovernmentDecision.implementation_status == implementation_status)
    if q.strip():
        like = f"%{q.strip()}%"
        stmt = stmt.where(
            (GovernmentDecision.title.ilike(like)) | (GovernmentDecision.summary.ilike(like))
        )
    rows = list(
        session.exec(
            stmt.order_by(GovernmentDecision.decision_date.desc(), GovernmentDecision.id.desc())
            .offset(offset)
            .limit(limit)
        )
    )
    return {"total": len(rows), "items": [r.model_dump(mode="json") for r in rows]}


@router.get("/decisions/{slug}")
def api_decision_detail(slug: str, session: Session = Depends(get_session)):
    dec = session.exec(
        select(GovernmentDecision).where(
            GovernmentDecision.slug == slug,
            GovernmentDecision.publication_status == "verified",
        )
    ).first()
    if dec is None:
        raise HTTPException(status_code=404, detail="Decision not found")
    return {"decision": dec.model_dump(mode="json")}


@router.get("/policies")
def api_policies_list(
    policy_kind: str = Query(default=""),
    status_filter: str = Query(default="", alias="status"),
    sector: str = Query(default=""),
    q: str = Query(default=""),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    session: Session = Depends(get_session),
):
    stmt = select(PolicyRegulation).where(PolicyRegulation.publication_status == "verified")
    if policy_kind and policy_kind in POLICY_KINDS:
        stmt = stmt.where(PolicyRegulation.policy_kind == policy_kind)
    if status_filter and status_filter in POLICY_STATUSES:
        stmt = stmt.where(PolicyRegulation.status == status_filter)
    if sector.strip():
        stmt = stmt.where(PolicyRegulation.sector == sector.strip())
    if q.strip():
        like = f"%{q.strip()}%"
        stmt = stmt.where(
            (PolicyRegulation.title.ilike(like))
            | (PolicyRegulation.what_changed.ilike(like))
            | (PolicyRegulation.summary.ilike(like))
        )
    rows = list(
        session.exec(
            stmt.order_by(PolicyRegulation.announced_on.desc(), PolicyRegulation.id.desc())
            .offset(offset)
            .limit(limit)
        )
    )
    return {"total": len(rows), "items": [r.model_dump(mode="json") for r in rows]}


@router.get("/policies/{slug}")
def api_policy_detail(slug: str, session: Session = Depends(get_session)):
    pol = session.exec(
        select(PolicyRegulation).where(
            PolicyRegulation.slug == slug,
            PolicyRegulation.publication_status == "verified",
        )
    ).first()
    if pol is None:
        raise HTTPException(status_code=404, detail="Policy not found")
    return {"policy": pol.model_dump(mode="json")}


@router.get("/finance/follow-the-money")
def api_follow_the_money(
    fiscal_year: int | None = Query(default=None),
    region_slug: str | None = Query(default=None),
    institution_slug: str | None = Query(default=None),
    session: Session = Depends(get_session),
):
    return follow_the_money_chain(
        session,
        fiscal_year=fiscal_year,
        region_slug=region_slug,
        institution_slug=institution_slug,
    )


@router.get("/bills")
def api_bills_list(
    chamber: str = Query(default=""),
    stage: str = Query(default=""),
    q: str = Query(default=""),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    session: Session = Depends(get_session),
):
    stmt = select(LegislativeBill).where(LegislativeBill.publication_status == "verified")
    if chamber and chamber in BILL_CHAMBERS:
        stmt = stmt.where(LegislativeBill.chamber == chamber)
    if stage and stage in BILL_STAGES:
        stmt = stmt.where(LegislativeBill.stage == stage)
    if q.strip():
        like = f"%{q.strip()}%"
        stmt = stmt.where(
            (LegislativeBill.title.ilike(like)) | (LegislativeBill.bill_number.ilike(like))
        )
    rows = list(
        session.exec(
            stmt.order_by(LegislativeBill.last_action_on.desc(), LegislativeBill.id.desc())
            .offset(offset)
            .limit(limit)
        )
    )
    return {"total": len(rows), "items": [r.model_dump(mode="json") for r in rows]}


@router.get("/cases")
def api_cases_list(
    case_kind: str = Query(default=""),
    disposition_status: str = Query(default=""),
    published_only: bool = Query(default=False),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    session: Session = Depends(get_session),
):
    stmt = select(JudicialCase).where(JudicialCase.publication_status == "verified")
    if case_kind and case_kind in JUDICIAL_CASE_KINDS:
        stmt = stmt.where(JudicialCase.case_kind == case_kind)
    if disposition_status and disposition_status in JUDICIAL_DISPOSITIONS:
        stmt = stmt.where(JudicialCase.disposition_status == disposition_status)
    if published_only:
        stmt = stmt.where(JudicialCase.is_published_judgment == True)  # noqa: E712
    rows = list(
        session.exec(
            stmt.order_by(JudicialCase.decided_on.desc(), JudicialCase.id.desc())
            .offset(offset)
            .limit(limit)
        )
    )
    return {"total": len(rows), "items": [r.model_dump(mode="json") for r in rows]}


@router.get("/audits")
def api_audits_list(
    oversight_body: str = Query(default=""),
    followup_status: str = Query(default=""),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    session: Session = Depends(get_session),
):
    stmt = select(AuditFinding).where(AuditFinding.publication_status == "verified")
    if oversight_body and oversight_body in AUDIT_OVERSIGHT_BODIES:
        stmt = stmt.where(AuditFinding.oversight_body == oversight_body)
    if followup_status and followup_status in AUDIT_FOLLOWUP_STATUSES:
        stmt = stmt.where(AuditFinding.followup_status == followup_status)
    rows = list(
        session.exec(
            stmt.order_by(AuditFinding.report_date.desc(), AuditFinding.id.desc())
            .offset(offset)
            .limit(limit)
        )
    )
    return {"total": len(rows), "items": [r.model_dump(mode="json") for r in rows]}


@router.get("/diplomacy")
def api_diplomacy(
    engagement_kind: str = Query(default=""),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    session: Session = Depends(get_session),
):
    stmt = select(DiplomaticEngagement).where(DiplomaticEngagement.publication_status == "verified")
    if engagement_kind and engagement_kind in DIPLOMATIC_ENGAGEMENT_KINDS:
        stmt = stmt.where(DiplomaticEngagement.engagement_kind == engagement_kind)
    rows = list(
        session.exec(
            stmt.order_by(DiplomaticEngagement.engaged_on.desc(), DiplomaticEngagement.id.desc())
            .offset(offset)
            .limit(limit)
        )
    )
    return {
        "profiles": diplomatic_country_profiles(session),
        "total": len(rows),
        "items": [r.model_dump(mode="json") for r in rows],
    }


@router.get("/indicators")
def api_indicators(
    region_slug: str | None = Query(default=None),
    session: Session = Depends(get_session),
):
    return regional_indicators_comparison(session, region_slug=region_slug)
