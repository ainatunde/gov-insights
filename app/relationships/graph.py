"""Ego-network and shortest-path traversal over verified OfficialRelation edges."""
from __future__ import annotations

from collections import defaultdict, deque
from typing import Any

from sqlmodel import Session, select

from app.models import AdminRegion, EducationRecord, Institution, Official, OfficialRelation, Position
from app.relationships.inference import tier_for_relation

RELATION_LABELS = {
    "same_law_school_cohort": "Nigerian Law School Cohort",
    "same_school_cohort": "School Classmates / Cohort",
    "same_school_alumni": "Same School Alumni",
    "served_on_same_bench": "Served on Same Bench",
    "served_in_same_cabinet": "Served in Same Cabinet",
    "served_on_same_committee": "Same Legislative Committee",
    "worked_together": "Worked Together",
    "grew_up_together": "Grew Up Together",
    "same_lga_cohort": "Same LGA & Birth Cohort",
    "appointed_by": "Appointed By",
    "deputy_to": "Principal & Deputy",
    "family_of": "Family Tie",
    "party_ally": "Party Colleague",
}


def _active_edges(session: Session, *, min_confidence: float = 0.0) -> list[OfficialRelation]:
    stmt = select(OfficialRelation).where(OfficialRelation.status == "shown")
    if min_confidence > 0:
        stmt = stmt.where(OfficialRelation.confidence >= min_confidence)
    return list(session.exec(stmt))


def _format_link(
    edge: OfficialRelation,
    *,
    source_id: int,
    peer: Official,
    hop: int,
) -> dict[str, Any]:
    return {
        "relation_id": edge.id,
        "relation": edge.relation,
        "evidence_tier": edge.evidence_tier or tier_for_relation(edge.relation, edge.method),
        "relation_label": RELATION_LABELS.get(edge.relation, edge.relation.replace("_", " ").title()),
        "context_kind": edge.context_kind,
        "context_label": edge.context_label,
        "confidence": edge.confidence,
        "temporal_status": edge.temporal_status,
        "source_url": edge.source_url,
        "method": edge.method,
        "hop": hop,
        "source_id": source_id,
        "target_id": peer.id,
        "peer": {
            "id": peer.id,
            "slug": peer.slug,
            "name": peer.name,
            "honorifics": peer.honorifics,
            "party_slug": peer.party_slug,
        },
    }


def ego_network(
    session: Session,
    official_id: int,
    *,
    relation_filter: str | None = None,
    min_confidence: float = 0.0,
    max_hops: int = 1,
) -> dict[str, Any]:
    """Return 1-hop or 2-hop neighbors grouped by relation plus node/edge lists for SVG rendering."""
    hops = max(1, min(2, max_hops))
    edges = _active_edges(session, min_confidence=min_confidence)
    filtered = [e for e in edges if not relation_filter or e.relation == relation_filter]

    hop1_edges = [e for e in filtered if e.official_a_id == official_id or e.official_b_id == official_id]
    hop1_candidate_ids = {
        e.official_b_id if e.official_a_id == official_id else e.official_a_id for e in hop1_edges
    }
    initial_ids = list(hop1_candidate_ids | {official_id})
    officials = {o.id: o for o in session.exec(select(Official).where(Official.id.in_(initial_ids)))}

    verified_hop1_ids = {
        oid
        for oid in hop1_candidate_ids
        if (peer := officials.get(oid)) is not None and peer.publication_status == "verified"
    }

    hop2_edges: list[OfficialRelation] = []
    if hops == 2 and verified_hop1_ids:
        hop1_keys = {e.id if e.id is not None else e.relation_key for e in hop1_edges}
        hop2_edges = [
            e
            for e in filtered
            if (e.id if e.id is not None else e.relation_key) not in hop1_keys
            and e.official_a_id != official_id
            and e.official_b_id != official_id
            and (e.official_a_id in verified_hop1_ids or e.official_b_id in verified_hop1_ids)
        ]
        missing_ids = (
            {e.official_a_id for e in hop2_edges} | {e.official_b_id for e in hop2_edges}
        ) - set(officials)
        if missing_ids:
            for o in session.exec(select(Official).where(Official.id.in_(list(missing_ids)))):
                officials[o.id] = o

    links: list[dict[str, Any]] = []
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    seen_edges: set[int | str] = set()
    node_hops: dict[int, int] = {}

    center_official = officials.get(official_id)
    if center_official is not None and center_official.publication_status == "verified":
        node_hops[official_id] = 0

    for e in sorted(hop1_edges, key=lambda r: (-r.confidence, r.id or 0)):
        edge_key = e.id if e.id is not None else e.relation_key
        if edge_key in seen_edges:
            continue
        peer_id = e.official_b_id if e.official_a_id == official_id else e.official_a_id
        peer = officials.get(peer_id)
        if not peer or peer.publication_status != "verified" or peer.id is None:
            continue
        seen_edges.add(edge_key)
        item = _format_link(e, source_id=official_id, peer=peer, hop=1)
        links.append(item)
        grouped[e.relation].append(item)
        node_hops[peer.id] = 1

    if hops == 2:
        for e in sorted(hop2_edges, key=lambda r: (-r.confidence, r.id or 0)):
            edge_key = e.id if e.id is not None else e.relation_key
            if edge_key in seen_edges:
                continue
            off_a = officials.get(e.official_a_id)
            off_b = officials.get(e.official_b_id)
            if (
                not off_a
                or not off_b
                or off_a.publication_status != "verified"
                or off_b.publication_status != "verified"
                or off_a.id is None
                or off_b.id is None
            ):
                continue
            if off_b.id in verified_hop1_ids and off_a.id not in verified_hop1_ids:
                source_id, peer = off_b.id, off_a
            else:
                source_id, peer = off_a.id, off_b
            seen_edges.add(edge_key)
            item = _format_link(e, source_id=source_id, peer=peer, hop=2)
            links.append(item)
            grouped[e.relation].append(item)
            if peer.id not in node_hops:
                node_hops[peer.id] = 2

    nodes = [
        {
            "id": o.id,
            "slug": o.slug,
            "name": o.name,
            "is_center": o.id == official_id,
            "hop": hop_val,
        }
        for oid, hop_val in sorted(node_hops.items(), key=lambda kv: (kv[1], kv[0]))
        if (o := officials.get(oid)) is not None
    ]
    by_tier: dict[str, list[dict[str, Any]]] = {
        "documented": [],
        "overlapping_service": [],
        "shared_attribute": [],
    }
    for lnk in links:
        tier = lnk.get("evidence_tier") or "overlapping_service"
        by_tier.setdefault(tier, []).append(lnk)

    return {
        "center_id": official_id,
        "max_hops": hops,
        "nodes": nodes,
        "links": links,
        "grouped": dict(grouped),
        "by_tier": by_tier,
    }


def _format_edu_years(rec: EducationRecord) -> str:
    if rec.start_year and rec.end_year:
        return f"{rec.start_year}-{rec.end_year}"
    if rec.start_year:
        return str(rec.start_year)
    if rec.end_year:
        return str(rec.end_year)
    return "undated"


def shared_connections(session: Session, official_a_id: int, official_b_id: int) -> dict[str, Any]:
    """Return shared schools, shared institutions, shared regions, and mutual colleagues between two officials."""
    off_a = session.get(Official, official_a_id)
    off_b = session.get(Official, official_b_id)
    if not off_a or not off_b:
        return {
            "shared_schools": [],
            "shared_institutions": [],
            "same_state": None,
            "same_lga": None,
            "mutual_colleagues": [],
        }

    edus_a: dict[int, list[EducationRecord]] = defaultdict(list)
    edus_b: dict[int, list[EducationRecord]] = defaultdict(list)
    for rec in session.exec(
        select(EducationRecord).where(EducationRecord.official_id.in_([official_a_id, official_b_id]))
    ):
        if rec.official_id == official_a_id:
            edus_a[rec.institution_id].append(rec)
        else:
            edus_b[rec.institution_id].append(rec)

    pos_a: dict[int, list[Position]] = defaultdict(list)
    pos_b: dict[int, list[Position]] = defaultdict(list)
    for pos in session.exec(select(Position).where(Position.official_id.in_([official_a_id, official_b_id]))):
        if pos.official_id == official_a_id:
            pos_a[pos.institution_id].append(pos)
        else:
            pos_b[pos.institution_id].append(pos)

    common_school_ids = set(edus_a) & set(edus_b)
    common_inst_ids = set(pos_a) & set(pos_b)
    needed_inst_ids = list(common_school_ids | common_inst_ids)
    institutions = (
        {i.id: i for i in session.exec(select(Institution).where(Institution.id.in_(needed_inst_ids)))}
        if needed_inst_ids
        else {}
    )

    shared_schools = [
        {
            "institution": inst,
            "a_years": [_format_edu_years(r) for r in edus_a[iid]],
            "b_years": [_format_edu_years(r) for r in edus_b[iid]],
        }
        for iid in sorted(common_school_ids, key=lambda i: institutions[i].name if i in institutions else "")
        if (inst := institutions.get(iid)) is not None
    ]

    shared_institutions = [
        {
            "institution": inst,
            "a_titles": [p.title for p in pos_a[iid]],
            "b_titles": [p.title for p in pos_b[iid]],
        }
        for iid in sorted(common_inst_ids, key=lambda i: institutions[i].name if i in institutions else "")
        if (inst := institutions.get(iid)) is not None
    ]

    same_state = (
        session.get(AdminRegion, off_a.state_region_id)
        if off_a.state_region_id and off_a.state_region_id == off_b.state_region_id
        else None
    )
    same_lga = (
        session.get(AdminRegion, off_a.lga_region_id)
        if off_a.lga_region_id and off_a.lga_region_id == off_b.lga_region_id
        else None
    )

    edges_a: dict[int, OfficialRelation] = {}
    edges_b: dict[int, OfficialRelation] = {}
    candidate_edges = list(
        session.exec(
            select(OfficialRelation).where(
                OfficialRelation.status == "shown",
                (
                    OfficialRelation.official_a_id.in_([official_a_id, official_b_id])
                    | OfficialRelation.official_b_id.in_([official_a_id, official_b_id])
                ),
            )
        )
    )
    for edge in sorted(candidate_edges, key=lambda r: (-r.confidence, r.id or 0)):
        if edge.official_a_id == official_a_id or edge.official_b_id == official_a_id:
            peer_id = edge.official_b_id if edge.official_a_id == official_a_id else edge.official_a_id
            if peer_id not in (official_a_id, official_b_id) and peer_id not in edges_a:
                edges_a[peer_id] = edge
        if edge.official_a_id == official_b_id or edge.official_b_id == official_b_id:
            peer_id = edge.official_b_id if edge.official_a_id == official_b_id else edge.official_a_id
            if peer_id not in (official_a_id, official_b_id) and peer_id not in edges_b:
                edges_b[peer_id] = edge

    mutual_ids = list(set(edges_a) & set(edges_b))
    mutual_officials = (
        {
            o.id: o
            for o in session.exec(
                select(Official).where(Official.id.in_(mutual_ids), Official.publication_status == "verified")
            )
        }
        if mutual_ids
        else {}
    )
    mutual_colleagues = [
        {
            "official": off,
            "edge_to_a": edges_a[oid],
            "edge_to_b": edges_b[oid],
        }
        for oid in mutual_ids
        if (off := mutual_officials.get(oid)) is not None
    ]
    mutual_colleagues.sort(
        key=lambda item: (
            -(item["edge_to_a"].confidence + item["edge_to_b"].confidence),
            item["official"].name,
        )
    )

    return {
        "shared_schools": shared_schools,
        "shared_institutions": shared_institutions,
        "same_state": same_state,
        "same_lga": same_lga,
        "mutual_colleagues": mutual_colleagues,
    }


def find_paths(
    session: Session,
    official_a_id: int,
    official_b_id: int,
    *,
    max_hops: int = 4,
    min_confidence: float = 0.0,
    include_shared_attributes: bool = False,
) -> list[dict[str, Any]]:
    """Find shortest connection paths (BFS) between two officials with edge evidence.

    By default excludes passive ``shared_attribute`` edges (same alumni without years,
    same LGA cohort) so shortest paths reflect documented or overlapping service ties.
    """
    if official_a_id == official_b_id:
        return []

    edges = _active_edges(session, min_confidence=min_confidence)
    if not include_shared_attributes:
        edges = [
            e
            for e in edges
            if (e.evidence_tier or tier_for_relation(e.relation, e.method)) != "shared_attribute"
        ]
    adj: dict[int, list[tuple[int, OfficialRelation]]] = defaultdict(list)
    for e in edges:
        adj[e.official_a_id].append((e.official_b_id, e))
        adj[e.official_b_id].append((e.official_a_id, e))

    queue: deque[tuple[int, list[tuple[int, OfficialRelation]]]] = deque([(official_a_id, [])])
    visited_depth: dict[int, int] = {official_a_id: 0}
    shortest_len: int | None = None
    raw_paths: list[list[tuple[int, OfficialRelation]]] = []

    while queue:
        node, path = queue.popleft()
        depth = len(path)
        if shortest_len is not None and depth >= shortest_len:
            continue
        if depth >= max_hops:
            continue
        for nxt, edge in adj.get(node, []):
            if any(p_node == nxt for p_node, _ in path) or nxt == official_a_id:
                continue
            new_path = [*path, (nxt, edge)]
            new_depth = len(new_path)
            if nxt == official_b_id:
                shortest_len = new_depth
                raw_paths.append(new_path)
                continue
            prev_best = visited_depth.get(nxt)
            if prev_best is None or new_depth <= prev_best:
                visited_depth[nxt] = new_depth
                queue.append((nxt, new_path))
                if len(raw_paths) >= 5:
                    break

    if not raw_paths:
        return []

    needed_ids = {official_a_id, official_b_id}
    for path in raw_paths:
        for node_id, _ in path:
            needed_ids.add(node_id)
    officials = {o.id: o for o in session.exec(select(Official).where(Official.id.in_(list(needed_ids))))}

    formatted: list[dict[str, Any]] = []
    for path in raw_paths[:5]:
        steps = []
        prev_id = official_a_id
        for next_id, edge in path:
            src_o = officials.get(prev_id)
            dst_o = officials.get(next_id)
            if not src_o or not dst_o:
                continue
            steps.append(
                {
                    "from": {"id": src_o.id, "slug": src_o.slug, "name": src_o.name},
                    "to": {"id": dst_o.id, "slug": dst_o.slug, "name": dst_o.name},
                    "relation": edge.relation,
                    "evidence_tier": edge.evidence_tier or tier_for_relation(edge.relation, edge.method),
                    "relation_label": RELATION_LABELS.get(edge.relation, edge.relation.replace("_", " ").title()),
                    "context_label": edge.context_label,
                    "confidence": edge.confidence,
                    "source_url": edge.source_url,
                }
            )
            prev_id = next_id
        formatted.append({"hops": len(steps), "steps": steps})
    return formatted
