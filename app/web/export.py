"""CSV and JSON data export helpers for officials, judiciary, LGAs, projects, decisions, policies, bills, audits, and money chains."""
from __future__ import annotations

import csv
import io
import json
from collections import defaultdict
from datetime import date

from sqlmodel import Session, select

from app.analytics.finance import follow_the_money_chain
from app.models import (
    AdminRegion,
    AuditFinding,
    GovernmentDecision,
    GovernmentProject,
    Institution,
    LegislativeBill,
    Official,
    PolicyRegulation,
    Position,
)
from app.people.temporal import current_clause
from app.projects.registry import aggregate_financials_deduplicated


def _iso(val: date | None) -> str:
    return val.isoformat() if val is not None else ""


def _render_csv(headers: list[str], rows: list[list[str]]) -> str:
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(headers)
    writer.writerows(rows)
    return buf.getvalue()


def export_officials_csv(session: Session) -> str:
    """Export verified active officials with regions and current offices as CSV."""
    officials = list(
        session.exec(
            select(Official)
            .where(Official.active == True, Official.publication_status == "verified")  # noqa: E712
            .order_by(Official.name)
        )
    )
    regions = {r.id: r for r in session.exec(select(AdminRegion)) if r.id is not None}
    institutions = {i.id: i for i in session.exec(select(Institution)) if i.id is not None}

    official_ids = [o.id for o in officials if o.id is not None]
    current_positions: dict[int, list[str]] = defaultdict(list)
    if official_ids:
        for pos in session.exec(
            select(Position).where(Position.official_id.in_(official_ids), current_clause())
        ):
            inst = institutions.get(pos.institution_id)
            label = f"{pos.title} ({inst.name})" if inst else pos.title
            current_positions[pos.official_id].append(label)

    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(
        [
            "slug",
            "name",
            "honorifics",
            "party_slug",
            "birth_year",
            "death_year",
            "state",
            "lga",
            "bar_call_year",
            "current_offices",
            "wikidata_qid",
        ]
    )
    for o in officials:
        state_reg = regions.get(o.state_region_id) if o.state_region_id else None
        lga_reg = regions.get(o.lga_region_id) if o.lga_region_id else None
        offices = "; ".join(current_positions.get(o.id, [])) if o.id is not None else ""
        writer.writerow(
            [
                o.slug,
                o.name,
                o.honorifics or "",
                o.party_slug or "",
                "" if o.birth_year is None else str(o.birth_year),
                "" if o.death_year is None else str(o.death_year),
                state_reg.name if state_reg else "",
                lga_reg.name if lga_reg else "",
                "" if o.bar_call_year is None else str(o.bar_call_year),
                offices,
                o.wikidata_qid or "",
            ]
        )
    return buf.getvalue()


def export_judiciary_csv(session: Session) -> str:
    """Export judicial positions across courts with temporal status and source attribution."""
    courts = {
        i.id: i
        for i in session.exec(select(Institution).where(Institution.kind == "judiciary"))
        if i.id is not None
    }
    regions = {r.id: r for r in session.exec(select(AdminRegion)) if r.id is not None}
    officials = {
        o.id: o
        for o in session.exec(
            select(Official).where(Official.active == True, Official.publication_status == "verified")
        )
        if o.id is not None
    }

    positions = (
        list(session.exec(select(Position).where(Position.institution_id.in_(list(courts)))))
        if courts
        else []
    )

    rows: list[tuple[str, str, str, str, str, str, str]] = []
    for pos in positions:
        court = courts.get(pos.institution_id)
        official = officials.get(pos.official_id)
        if not court or not official:
            continue
        state_name = regions[court.region_id].name if court.region_id and court.region_id in regions else "Federal"
        rows.append(
            (
                court.name,
                state_name,
                official.name,
                pos.title,
                pos.temporal_status,
                pos.source_name,
                pos.source_url or "",
            )
        )
    rows.sort(key=lambda r: (r[0], r[2], r[3]))

    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(["court", "state", "official_name", "title", "temporal_status", "source_name", "source_url"])
    writer.writerows(rows)
    return buf.getvalue()


def export_lgas_csv(session: Session) -> str:
    """Export all LGAs with geopolitical zone, state, council name, current leaders, and mandate kinds."""
    all_regions = list(session.exec(select(AdminRegion)))
    regions_by_id = {r.id: r for r in all_regions if r.id is not None}
    lgas = [r for r in all_regions if r.kind == "lga"]

    councils = {
        i.region_id: i
        for i in session.exec(select(Institution).where(Institution.kind == "local_government"))
        if i.region_id is not None
    }
    council_ids = [c.id for c in councils.values() if c.id is not None]
    officials = {
        o.id: o
        for o in session.exec(
            select(Official).where(Official.active == True, Official.publication_status == "verified")
        )
        if o.id is not None
    }

    leaders_by_inst: dict[int, list[tuple[Position, Official]]] = defaultdict(list)
    if council_ids:
        for pos in session.exec(select(Position).where(Position.institution_id.in_(council_ids), current_clause())):
            official = officials.get(pos.official_id)
            if official:
                leaders_by_inst[pos.institution_id].append((pos, official))

    rows: list[tuple[str, str, str, str, str, str]] = []
    for lga in lgas:
        state_reg = regions_by_id.get(lga.parent_id) if lga.parent_id else None
        zone_reg = regions_by_id.get(state_reg.parent_id) if state_reg and state_reg.parent_id else None
        council = councils.get(lga.id) if lga.id is not None else None
        leaders = leaders_by_inst.get(council.id, []) if council and council.id is not None else []
        leader_text = "; ".join(f"{off.name} ({pos.title})" for pos, off in leaders)
        mandate_text = "; ".join(sorted({pos.mandate_kind for pos, _ in leaders if pos.mandate_kind}))
        rows.append(
            (
                zone_reg.name if zone_reg else "",
                state_reg.name if state_reg else "",
                lga.name,
                council.name if council else "",
                leader_text,
                mandate_text,
            )
        )
    rows.sort(key=lambda r: (r[0], r[1], r[2]))

    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(["zone", "state", "lga", "council_name", "current_leaders", "mandate_kinds"])
    writer.writerows(rows)
    return buf.getvalue()


def export_projects_csv(session: Session) -> str:
    """Export verified government projects, commitments, and delivery metrics as UTF-8 CSV."""
    projects = list(
        session.exec(
            select(GovernmentProject)
            .where(GovernmentProject.publication_status == "verified")
            .order_by(GovernmentProject.title)
        )
    )
    institutions = {i.id: i for i in session.exec(select(Institution)) if i.id is not None}
    regions = {r.id: r for r in session.exec(select(AdminRegion)) if r.id is not None}
    officials = {
        o.id: o
        for o in session.exec(
            select(Official).where(Official.active == True, Official.publication_status == "verified")  # noqa: E712
        )
        if o.id is not None
    }

    headers = [
        "slug",
        "title",
        "commitment_kind",
        "sector",
        "status",
        "institution",
        "region",
        "overseeing_official",
        "administration_label",
        "fiscal_year",
        "budgeted_ngn",
        "disbursed_ngn",
        "completion_pct",
        "contractor_name",
        "announced_on",
        "expected_completion_on",
        "source_name",
        "source_url",
    ]
    rows: list[list[str]] = []
    for p in projects:
        inst = institutions.get(p.institution_id) if p.institution_id else None
        reg = regions.get(p.region_id) if p.region_id else None
        off = officials.get(p.overseeing_official_id) if p.overseeing_official_id else None
        rows.append(
            [
                p.slug,
                p.title,
                p.commitment_kind,
                p.sector,
                p.status,
                inst.name if inst else "",
                reg.name if reg else "",
                off.name if off else "",
                p.administration_label or "",
                "" if p.fiscal_year is None else str(p.fiscal_year),
                f"{float(p.budgeted_ngn or 0.0):.2f}",
                "" if p.disbursed_ngn is None else f"{float(p.disbursed_ngn):.2f}",
                str(int(p.completion_pct or 0)),
                p.contractor_name or "",
                _iso(p.announced_on),
                _iso(p.expected_completion_on),
                p.source_name,
                p.source_url or "",
            ]
        )
    return _render_csv(headers, rows)


def export_decisions_csv(session: Session) -> str:
    """Export verified government decisions and executive directives as UTF-8 CSV."""
    decisions = list(
        session.exec(
            select(GovernmentDecision)
            .where(GovernmentDecision.publication_status == "verified")
            .order_by(GovernmentDecision.title)
        )
    )
    institutions = {i.id: i for i in session.exec(select(Institution)) if i.id is not None}
    regions = {r.id: r for r in session.exec(select(AdminRegion)) if r.id is not None}

    headers = [
        "slug",
        "title",
        "decision_kind",
        "announcing_authority",
        "institution",
        "region",
        "sector",
        "decision_date",
        "effective_on",
        "implementation_status",
        "administration_label",
        "verification_status",
        "source_name",
        "source_url",
    ]
    rows: list[list[str]] = []
    for d in decisions:
        inst = institutions.get(d.institution_id) if d.institution_id else None
        reg = regions.get(d.region_id) if d.region_id else None
        rows.append(
            [
                d.slug,
                d.title,
                d.decision_kind,
                d.announcing_authority,
                inst.name if inst else "",
                reg.name if reg else "",
                d.sector,
                _iso(d.decision_date),
                _iso(d.effective_on),
                d.implementation_status,
                d.administration_label or "",
                d.verification_status,
                d.source_name,
                d.source_url or "",
            ]
        )
    return _render_csv(headers, rows)


def export_policies_csv(session: Session) -> str:
    """Export verified policies and regulatory instruments as UTF-8 CSV."""
    policies = list(
        session.exec(
            select(PolicyRegulation)
            .where(PolicyRegulation.publication_status == "verified")
            .order_by(PolicyRegulation.title)
        )
    )
    institutions = {i.id: i for i in session.exec(select(Institution)) if i.id is not None}
    regions = {r.id: r for r in session.exec(select(AdminRegion)) if r.id is not None}

    headers = [
        "slug",
        "title",
        "policy_kind",
        "regulator",
        "region",
        "sector",
        "reference_code",
        "status",
        "announced_on",
        "effective_on",
        "verification_status",
        "source_name",
        "source_url",
    ]
    rows: list[list[str]] = []
    for pol in policies:
        inst = institutions.get(pol.regulator_institution_id) if pol.regulator_institution_id else None
        reg = regions.get(pol.region_id) if pol.region_id else None
        rows.append(
            [
                pol.slug,
                pol.title,
                pol.policy_kind,
                inst.name if inst else "",
                reg.name if reg else "",
                pol.sector,
                pol.reference_code or "",
                pol.status,
                _iso(pol.announced_on),
                _iso(pol.effective_on),
                pol.verification_status,
                pol.source_name,
                pol.source_url or "",
            ]
        )
    return _render_csv(headers, rows)


def export_bills_csv(session: Session) -> str:
    """Export verified legislative bills as UTF-8 CSV."""
    bills = list(
        session.exec(
            select(LegislativeBill)
            .where(LegislativeBill.publication_status == "verified")
            .order_by(LegislativeBill.title)
        )
    )
    institutions = {i.id: i for i in session.exec(select(Institution)) if i.id is not None}
    regions = {r.id: r for r in session.exec(select(AdminRegion)) if r.id is not None}
    officials = {
        o.id: o
        for o in session.exec(
            select(Official).where(Official.active == True, Official.publication_status == "verified")  # noqa: E712
        )
        if o.id is not None
    }

    headers = [
        "slug",
        "bill_number",
        "title",
        "chamber",
        "sponsor",
        "committee",
        "region",
        "stage",
        "introduced_on",
        "last_action_on",
        "assented_on",
        "sector",
        "source_name",
        "source_url",
    ]
    rows: list[list[str]] = []
    for b in bills:
        sponsor = officials.get(b.sponsor_official_id) if b.sponsor_official_id else None
        committee = institutions.get(b.committee_institution_id) if b.committee_institution_id else None
        reg = regions.get(b.region_id) if b.region_id else None
        rows.append(
            [
                b.slug,
                b.bill_number or "",
                b.title,
                b.chamber,
                sponsor.name if sponsor else "",
                committee.name if committee else "",
                reg.name if reg else "",
                b.stage,
                _iso(b.introduced_on),
                _iso(b.last_action_on),
                _iso(b.assented_on),
                b.sector,
                b.source_name,
                b.source_url or "",
            ]
        )
    return _render_csv(headers, rows)


def export_audits_csv(session: Session) -> str:
    """Export verified Auditor-General, PAC, and oversight audit findings as UTF-8 CSV."""
    audits = list(
        session.exec(
            select(AuditFinding)
            .where(AuditFinding.publication_status == "verified")
            .order_by(AuditFinding.title)
        )
    )
    institutions = {i.id: i for i in session.exec(select(Institution)) if i.id is not None}
    projects = {
        p.id: p
        for p in session.exec(select(GovernmentProject).where(GovernmentProject.publication_status == "verified"))
        if p.id is not None
    }

    headers = [
        "slug",
        "title",
        "oversight_body",
        "institution",
        "project_slug",
        "fiscal_year",
        "amount_ngn",
        "finding_kind",
        "followup_status",
        "report_date",
        "source_name",
        "source_url",
    ]
    rows: list[list[str]] = []
    for a in audits:
        inst = institutions.get(a.institution_id) if a.institution_id else None
        proj = projects.get(a.project_id) if a.project_id else None
        rows.append(
            [
                a.slug,
                a.title,
                a.oversight_body,
                inst.name if inst else "",
                proj.slug if proj else "",
                "" if a.fiscal_year is None else str(a.fiscal_year),
                "" if a.amount_ngn is None else f"{float(a.amount_ngn):.2f}",
                a.finding_kind,
                a.followup_status,
                _iso(a.report_date),
                a.source_name,
                a.source_url or "",
            ]
        )
    return _render_csv(headers, rows)


def export_follow_the_money_json(session: Session) -> str:
    """Export verified Budget -> Procurement -> Project Follow-the-Money chains as UTF-8 JSON."""
    data = follow_the_money_chain(session)
    verified_projects = list(
        session.exec(
            select(GovernmentProject).where(GovernmentProject.publication_status == "verified")
        ).all()
    )
    verified_project_ids = {p.id for p in verified_projects if p.id is not None}
    unverified_exists = (
        session.exec(
            select(GovernmentProject.id)
            .where(GovernmentProject.publication_status != "verified")
            .limit(1)
        ).first()
        is not None
    )

    if unverified_exists:
        data["linked_chains"] = [
            chain
            for chain in data.get("linked_chains", [])
            if chain.get("project_id") is None or chain.get("project_id") in verified_project_ids
        ]
        fin_agg = aggregate_financials_deduplicated(session, verified_projects)
        by_stage = fin_agg["by_stage"]
        data["stages"]["projects"] = {
            "included_projects": fin_agg["included_projects"],
            "excluded_projects": fin_agg["excluded_projects"],
            "financing_secured": round(float(by_stage.get("financing_secured", 0.0) or 0.0), 2),
            "released_disbursed": round(float(by_stage.get("released_disbursed", 0.0) or 0.0), 2),
            "confirmed_expenditure": round(float(by_stage.get("confirmed_expenditure", 0.0) or 0.0), 2),
            "by_stage": by_stage,
        }

    return json.dumps(data, ensure_ascii=False, indent=2)
