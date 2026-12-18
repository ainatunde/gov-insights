"""CSV data export helpers for officials, judiciary positions, and the 774 LGAs."""
from __future__ import annotations

import csv
import io
from collections import defaultdict

from sqlmodel import Session, select

from app.models import AdminRegion, Institution, Official, Position
from app.people.temporal import current_clause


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
