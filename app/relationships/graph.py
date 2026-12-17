"""Ego-network and shortest-path traversal over verified OfficialRelation edges."""
from __future__ import annotations

from collections import defaultdict, deque
from typing import Any

from sqlmodel import Session, select

from app.models import Official, OfficialRelation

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


def ego_network(
    session: Session,
    official_id: int,
    *,
    relation_filter: str | None = None,
    min_confidence: float = 0.0,
) -> dict[str, Any]:
    """Return 1-hop neighbors grouped by relation plus lightweight node/edge lists for SVG rendering."""
    edges = _active_edges(session, min_confidence=min_confidence)
    relevant = [
        e
        for e in edges
        if (e.official_a_id == official_id or e.official_b_id == official_id)
        and (not relation_filter or e.relation == relation_filter)
    ]
    peer_ids = {e.official_b_id if e.official_a_id == official_id else e.official_a_id for e in relevant}
    peer_ids.add(official_id)
    officials = {o.id: o for o in session.exec(select(Official).where(Official.id.in_(list(peer_ids))))}

    links: list[dict[str, Any]] = []
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)

    for e in sorted(relevant, key=lambda r: (-r.confidence, r.id or 0)):
        peer_id = e.official_b_id if e.official_a_id == official_id else e.official_a_id
        peer = officials.get(peer_id)
        if not peer or peer.publication_status != "verified":
            continue
        item = {
            "relation_id": e.id,
            "relation": e.relation,
            "relation_label": RELATION_LABELS.get(e.relation, e.relation.replace("_", " ").title()),
            "context_kind": e.context_kind,
            "context_label": e.context_label,
            "confidence": e.confidence,
            "temporal_status": e.temporal_status,
            "source_url": e.source_url,
            "method": e.method,
            "peer": {
                "id": peer.id,
                "slug": peer.slug,
                "name": peer.name,
                "honorifics": peer.honorifics,
                "party_slug": peer.party_slug,
            },
        }
        links.append(item)
        grouped[e.relation].append(item)

    nodes = [
        {
            "id": o.id,
            "slug": o.slug,
            "name": o.name,
            "is_center": o.id == official_id,
        }
        for o in officials.values()
        if o.publication_status == "verified"
    ]
    return {"center_id": official_id, "nodes": nodes, "links": links, "grouped": dict(grouped)}


def find_paths(
    session: Session,
    official_a_id: int,
    official_b_id: int,
    *,
    max_hops: int = 4,
    min_confidence: float = 0.0,
) -> list[dict[str, Any]]:
    """Find shortest connection paths (BFS) between two officials with edge evidence."""
    if official_a_id == official_b_id:
        return []

    edges = _active_edges(session, min_confidence=min_confidence)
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
                    "relation_label": RELATION_LABELS.get(edge.relation, edge.relation.replace("_", " ").title()),
                    "context_label": edge.context_label,
                    "confidence": edge.confidence,
                    "source_url": edge.source_url,
                }
            )
            prev_id = next_id
        formatted.append({"hops": len(steps), "steps": steps})
    return formatted
