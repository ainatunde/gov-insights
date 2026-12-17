"""Tests for evidence-backed relationship inference, edge withdrawal, and multi-hop BFS."""
from __future__ import annotations

import json
from datetime import date

from sqlmodel import Session, select

from app.models import AdminRegion, EducationRecord, Institution, Official, OfficialRelation, Position
from app.relationships.graph import find_paths
from app.relationships.inference import reconcile_relationships, relation_key


def _make_official(
    session: Session,
    *,
    slug: str,
    name: str,
    birth_year: int | None = None,
    lga_region_id: int | None = None,
    bar_call_year: int | None = None,
) -> Official:
    off = Official(
        slug=slug,
        name=name,
        normalized_name=name.lower(),
        birth_year=birth_year,
        lga_region_id=lga_region_id,
        bar_call_year=bar_call_year,
        publication_status="verified",
        active=True,
    )
    session.add(off)
    session.flush()
    return off


def test_reconcile_relationships_cohorts_benches_cabinet_lga_and_withdrawal(seeded_session: Session):
    law_school = seeded_session.exec(
        select(Institution).where(Institution.slug == "nigerian-law-school")
    ).one()
    unilag = seeded_session.exec(
        select(Institution).where(Institution.slug == "university-of-lagos")
    ).one()
    supreme = seeded_session.exec(
        select(Institution).where(Institution.slug == "supreme-court-of-nigeria")
    ).one()
    fec = seeded_session.exec(
        select(Institution).where(Institution.slug == "federal-executive-council")
    ).one()
    ikeja = seeded_session.exec(
        select(AdminRegion).where(AdminRegion.slug == "lagos-ikeja", AdminRegion.kind == "lga")
    ).one()

    a = _make_official(seeded_session, slug="off-a", name="Adaobi Nwachukwu", birth_year=1965, lga_region_id=ikeja.id)
    b = _make_official(seeded_session, slug="off-b", name="Bamidele Ogunleye", birth_year=1967, lga_region_id=ikeja.id)
    c = _make_official(seeded_session, slug="off-c", name="Chukwuma Eze", bar_call_year=1992)
    d = _make_official(seeded_session, slug="off-d", name="Damilola Adeyemi", bar_call_year=1992)

    # Overlapping Law School years -> same_law_school_cohort (>= 0.85)
    edu_a_ls = EducationRecord(
        official_id=a.id,
        institution_id=law_school.id,
        start_year=1989,
        end_year=1990,
        source_name="Nigerian Bar",
        source_url="https://example.org/bar/a",
    )
    edu_b_ls = EducationRecord(
        official_id=b.id,
        institution_id=law_school.id,
        start_year=1989,
        end_year=1990,
        source_name="Nigerian Bar",
        source_url="https://example.org/bar/b",
    )
    # Non-overlapping University of Lagos years -> same_school_alumni
    edu_a_uni = EducationRecord(
        official_id=a.id,
        institution_id=unilag.id,
        start_year=1985,
        end_year=1989,
        source_name="UNILAG",
    )
    edu_c_uni = EducationRecord(
        official_id=c.id,
        institution_id=unilag.id,
        start_year=1998,
        end_year=2002,
        source_name="UNILAG",
    )
    seeded_session.add_all([edu_a_ls, edu_b_ls, edu_a_uni, edu_c_uni])

    # Overlapping positions at Supreme Court -> served_on_same_bench
    seeded_session.add_all(
        [
            Position(
                official_id=a.id,
                institution_id=supreme.id,
                title="Justice of the Supreme Court",
                branch="judicial",
                started_on=date(2016, 1, 1),
                temporal_status="current",
                temporal_basis="source",
                source_name="NJC",
                source_url="https://njc.gov.ng/a",
            ),
            Position(
                official_id=c.id,
                institution_id=supreme.id,
                title="Justice of the Supreme Court",
                branch="judicial",
                started_on=date(2018, 1, 1),
                temporal_status="current",
                temporal_basis="source",
                source_name="NJC",
                source_url="https://njc.gov.ng/c",
            ),
        ]
    )

    # Overlapping positions at Federal Executive Council -> served_in_same_cabinet
    seeded_session.add_all(
        [
            Position(
                official_id=b.id,
                institution_id=fec.id,
                title="Minister of Works",
                branch="executive",
                started_on=date(2023, 8, 21),
                temporal_status="current",
                temporal_basis="source",
                source_name="State House",
                source_url="https://statehouse.gov.ng/b",
            ),
            Position(
                official_id=d.id,
                institution_id=fec.id,
                title="Minister of Finance",
                branch="executive",
                started_on=date(2023, 8, 21),
                temporal_status="current",
                temporal_basis="source",
                source_name="State House",
                source_url="https://statehouse.gov.ng/d",
            ),
        ]
    )

    # Owner-curated edge that must NEVER be overwritten or withdrawn
    owner_key = relation_key(a.id, d.id, "party_ally", "source", None)
    seeded_session.add(
        OfficialRelation(
            relation_key=owner_key,
            official_a_id=min(a.id, d.id),
            official_b_id=max(a.id, d.id),
            relation="party_ally",
            context_kind="source",
            context_label="Verified party caucus",
            evidence=json.dumps([{"kind": "manual", "note": "Curated by editor"}]),
            method="owner",
            confidence=1.0,
            status="shown",
        )
    )
    seeded_session.commit()

    summary = reconcile_relationships(seeded_session)
    assert summary["created"] >= 5

    rels = {r.relation_key: r for r in seeded_session.exec(select(OfficialRelation))}
    assert rels[owner_key].status == "shown"
    assert rels[owner_key].method == "owner"

    # Law School cohort (overlap)
    ls_key = relation_key(a.id, b.id, "same_law_school_cohort", "school", law_school.id)
    assert ls_key in rels
    assert rels[ls_key].confidence >= 0.85
    assert rels[ls_key].status == "shown"

    # Bar call year cohort
    bar_key = relation_key(c.id, d.id, "same_law_school_cohort", "school", law_school.id)
    assert bar_key in rels
    assert rels[bar_key].confidence >= 0.85

    # Non-overlapping university -> same_school_alumni
    uni_key = relation_key(a.id, c.id, "same_school_alumni", "school", unilag.id)
    assert uni_key in rels
    assert rels[uni_key].relation == "same_school_alumni"

    # Supreme Court -> served_on_same_bench
    bench_key = relation_key(a.id, c.id, "served_on_same_bench", "court", supreme.id)
    assert bench_key in rels

    # FEC -> served_in_same_cabinet
    cab_key = relation_key(b.id, d.id, "served_in_same_cabinet", "institution", fec.id)
    assert cab_key in rels

    # Same LGA + birth_year within 3 years -> same_lga_cohort
    lga_key = relation_key(a.id, b.id, "same_lga_cohort", "lga", ikeja.id)
    assert lga_key in rels

    # Remove Law School EducationRecord -> edge must be withdrawn while owner edge stays shown
    seeded_session.delete(edu_a_ls)
    seeded_session.commit()

    summary2 = reconcile_relationships(seeded_session)
    assert summary2["withdrawn"] >= 1

    seeded_session.refresh(rels[ls_key])
    seeded_session.refresh(rels[owner_key])
    assert rels[ls_key].status == "withdrawn"
    assert rels[owner_key].status == "shown"
    assert rels[owner_key].method == "owner"
    assert rels[owner_key].confidence == 1.0


def test_find_paths_multihop_bfs(session: Session):
    o1 = _make_official(session, slug="node-1", name="Official One")
    o2 = _make_official(session, slug="node-2", name="Official Two")
    o3 = _make_official(session, slug="node-3", name="Official Three")
    o4 = _make_official(session, slug="node-4", name="Official Four")

    def _edge(x: Official, y: Official, rel: str, label: str, url: str):
        lo, hi = sorted((x.id, y.id))
        session.add(
            OfficialRelation(
                relation_key=relation_key(lo, hi, rel, "institution", 1),
                official_a_id=lo,
                official_b_id=hi,
                relation=rel,
                context_kind="institution",
                context_id=1,
                context_label=label,
                evidence=json.dumps([{"kind": "source"}]),
                source_url=url,
                method="rule",
                confidence=0.9,
                status="shown",
            )
        )

    _edge(o1, o2, "same_law_school_cohort", "Nigerian Law School (1990)", "https://example.org/e1")
    _edge(o2, o3, "served_on_same_bench", "Supreme Court of Nigeria", "https://example.org/e2")
    _edge(o3, o4, "served_in_same_cabinet", "Federal Executive Council", "https://example.org/e3")
    session.commit()

    two_hop = find_paths(session, o1.id, o3.id, max_hops=4)
    assert len(two_hop) == 1
    assert two_hop[0]["hops"] == 2
    assert [s["source_url"] for s in two_hop[0]["steps"]] == [
        "https://example.org/e1",
        "https://example.org/e2",
    ]

    three_hop = find_paths(session, o1.id, o4.id, max_hops=4)
    assert len(three_hop) == 1
    assert three_hop[0]["hops"] == 3
    assert three_hop[0]["steps"][0]["from"]["slug"] == "node-1"
    assert three_hop[0]["steps"][-1]["to"]["slug"] == "node-4"
    assert all(step["source_url"] for step in three_hop[0]["steps"])
