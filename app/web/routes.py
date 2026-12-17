"""Public & admin server-rendered web routes for Gov Insights."""
from __future__ import annotations

import json
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import format_datetime
from pathlib import Path

from fastapi import APIRouter, Depends, Form, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from sqlalchemy import func
from sqlmodel import Session, select

from app.alerts.service import subscribe_official
from app.auth.service import require_admin
from app.corrections.service import review_correction, submit_correction
from app.curation.pipeline import run_all_curation
from app.database import get_session
from app.guardian.checks import run_all_checks
from app.media.store import file_for
from app.models import (
    AdminRegion,
    Correction,
    CuratedItem,
    CuratedItemOfficial,
    EducationRecord,
    GkgArticle,
    Institution,
    OfficeMove,
    Official,
    OfficialRelation,
    OperationalRun,
    Position,
    Source,
    utcnow,
)
from app.people.moves import MoveError, approve_move, reject_move
from app.people.temporal import current_clause, judicial_retirement_alerts, reconcile as reconcile_temporal
from app.relationships.graph import ego_network, find_paths
from app.relationships.inference import reconcile_relationships

TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

router = APIRouter(tags=["web"])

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

    featured_raw = list(
        session.exec(
            select(Official)
            .where(Official.active == True, Official.publication_status == "verified")  # noqa: E712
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

    return templates.TemplateResponse(
        request,
        "home.html",
        {
            "title": "Gov Insights — Nigerian Officials, Judiciary & 774 LGAs",
            "active_nav": "home",
            "stats": stats,
            "recent_moves": recent_moves,
            "recent_news": recent_news,
            "recent_gdelt": recent_gdelt,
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
    session: Session = Depends(get_session),
):
    stmt = select(Official).where(
        Official.active == True,  # noqa: E712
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
    any_by_off: set[int] = set()
    branch_match: set[int] = set()
    for p in all_positions:
        any_by_off.add(p.official_id)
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

    states = sorted([r for r in region_map.values() if r.kind == "state"], key=lambda r: r.name)
    return templates.TemplateResponse(
        request,
        "officials.html",
        {
            "title": "Officials Directory — Gov Insights",
            "active_nav": "officials",
            "officials": filtered[:120],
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
    alert_saved: int = Query(default=0),
    correction_saved: int = Query(default=0),
    session: Session = Depends(get_session),
):
    official = session.exec(select(Official).where(Official.slug == slug)).first()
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
    inst_ids = {p.institution_id for p in positions} | {e.institution_id for e in edus}
    inst_map = (
        {i.id: i for i in session.exec(select(Institution).where(Institution.id.in_(list(inst_ids))))}
        if inst_ids
        else {}
    )

    current_positions = []
    past_positions = []
    unknown_positions = []
    for p in sorted(positions, key=lambda x: (x.started_on or utcnow().date()), reverse=True):
        entry = {"position": p, "institution": inst_map.get(p.institution_id)}
        if p.ended_on is None and p.temporal_status == "current":
            current_positions.append(entry)
        elif p.temporal_status == "unknown":
            unknown_positions.append(entry)
        else:
            past_positions.append(entry)

    educations = [{"edu": e, "institution": inst_map.get(e.institution_id)} for e in edus]
    network = ego_network(session, official.id)

    item_links = list(session.exec(select(CuratedItemOfficial).where(CuratedItemOfficial.official_id == official.id)))
    item_ids = [lnk.item_id for lnk in item_links]
    news_items = (
        list(session.exec(select(CuratedItem).where(CuratedItem.id.in_(item_ids)).order_by(CuratedItem.id.desc()).limit(15)))
        if item_ids
        else []
    )
    sentiment_summary = {
        "positive": sum(1 for n in news_items if n.sentiment_label == "positive"),
        "neutral": sum(1 for n in news_items if n.sentiment_label == "neutral"),
        "negative": sum(1 for n in news_items if n.sentiment_label == "negative"),
        "total": len(news_items),
    }

    return templates.TemplateResponse(
        request,
        "official_detail.html",
        {
            "title": f"{official.name} — Gov Insights",
            "active_nav": "officials",
            "official": official,
            "state": state,
            "lga": lga,
            "current_positions": current_positions,
            "past_positions": past_positions,
            "unknown_positions": unknown_positions,
            "educations": educations,
            "network": network,
            "news_items": news_items,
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
    session: Session = Depends(get_session),
):
    official = session.exec(select(Official).where(Official.slug == slug)).first()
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
    session: Session = Depends(get_session),
):
    official = session.exec(select(Official).where(Official.slug == slug)).first()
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
        },
    )


@router.get("/institutions", response_class=HTMLResponse)
def institutions_directory(
    request: Request,
    kind: str = Query(default=""),
    q: str = Query(default=""),
    session: Session = Depends(get_session),
):
    stmt = select(Institution).where(Institution.active == True)  # noqa: E712
    if kind.strip():
        stmt = stmt.where(Institution.kind == kind.strip())
    if q.strip():
        stmt = stmt.where(Institution.name.ilike(f"%{q.strip()}%"))
    items = list(session.exec(stmt.order_by(Institution.name).limit(200)))
    return templates.TemplateResponse(
        request,
        "institutions.html",
        {
            "title": "Institutions, Courts & Schools — Gov Insights",
            "active_nav": "institutions",
            "institutions": items,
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
        ET.SubElement(item, "pubDate").text = format_datetime(dt.replace(tzinfo=timezone.utc))

    return Response(content=ET.tostring(rss, encoding="utf-8", xml_declaration=True), media_type="application/rss+xml")


@router.get("/connections", response_class=HTMLResponse)
def connections_finder(
    request: Request,
    a: str = Query(default=""),
    b: str = Query(default=""),
    session: Session = Depends(get_session),
):
    officials = list(
        session.exec(
            select(Official)
            .where(Official.active == True, Official.publication_status == "verified")  # noqa: E712
            .order_by(Official.name)
        )
    )
    by_slug = {o.slug: o for o in officials}
    official_a = by_slug.get(a.strip()) if a.strip() else None
    official_b = by_slug.get(b.strip()) if b.strip() else None
    searched = bool(a.strip() and b.strip())
    paths = (
        find_paths(session, official_a.id, official_b.id)
        if (official_a and official_b and official_a.id and official_b.id)
        else []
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
            "paths": paths,
            "searched": searched,
        },
    )


@router.get("/admin", response_class=HTMLResponse)
def admin_console(
    request: Request,
    msg: str = Query(default=""),
    _: None = Depends(require_admin),
    session: Session = Depends(get_session),
):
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

    return templates.TemplateResponse(
        request,
        "admin.html",
        {
            "title": "Admin Console — Gov Insights",
            "active_nav": "admin",
            "pending_moves": pending_moves,
            "pending_corrections": pending_corrections,
            "guardian_report": run_all_checks(session),
            "sources": sources,
            "retirement_alerts": judicial_retirement_alerts(session),
            "recent_runs": recent_runs,
            "action_message": msg or None,
        },
    )


@router.post("/admin/moves/{move_id}/approve")
def admin_approve_move(move_id: int, _: None = Depends(require_admin), session: Session = Depends(get_session)):
    try:
        approve_move(session, move_id)
        reconcile_temporal(session)
        reconcile_relationships(session)
        msg = f"Approved move #{move_id}"
    except MoveError as exc:
        msg = str(exc)
    return RedirectResponse(f"/admin?msg={msg}", status_code=303)


@router.post("/admin/moves/{move_id}/reject")
def admin_reject_move(move_id: int, _: None = Depends(require_admin), session: Session = Depends(get_session)):
    try:
        reject_move(session, move_id)
        msg = f"Rejected move #{move_id}"
    except MoveError as exc:
        msg = str(exc)
    return RedirectResponse(f"/admin?msg={msg}", status_code=303)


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
    summary = reconcile_relationships(session)
    return RedirectResponse(f"/admin?msg=Reconciled+relationships:+{json.dumps(summary)}", status_code=303)


@router.post("/admin/jobs/run-curation")
def admin_run_curation(_: None = Depends(require_admin), session: Session = Depends(get_session)):
    run = OperationalRun(job_name="manual_curation", status="running")
    session.add(run)
    session.commit()
    session.refresh(run)
    try:
        summary = run_all_curation(session)
        run.status = "success"
        run.finished_at = utcnow()
        run.summary_json = json.dumps(summary)
        msg = "Curation+cycle+completed"
    except Exception as exc:
        run.status = "failed"
        run.finished_at = utcnow()
        run.error = str(exc)[:300]
        msg = f"Curation+failed:+{exc}"
    session.add(run)
    session.commit()
    return RedirectResponse(f"/admin?msg={msg}", status_code=303)
