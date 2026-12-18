"""Step 2 credibility tests: evidence tiers, pathfinder filtering, seat succession, Acting badges, and migrations."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import date
from pathlib import Path

from fastapi.testclient import TestClient
from sqlalchemy import inspect
from sqlmodel import Session, create_engine, select

from app.models import (
    AdminRegion,
    EducationRecord,
    Institution,
    Official,
    OfficialRelation,
    Position,
)
from app.people.moves import MoveInput, approve_move, submit_move
from app.people.succession import predecessors_and_successors, seat_timeline, vacant_seats
from app.relationships.graph import ego_network, find_paths
from app.relationships.inference import reconcile_relationships, relation_key, tier_for_relation

ROOT_DIR = Path(__file__).resolve().parent.parent


def _make_official(
    session: Session,
    *,
    slug: str,
    name: str,
    birth_year: int | None = None,
    lga_region_id: int | None = None,
) -> Official:
    off = Official(
        slug=slug,
        name=name,
        normalized_name=name.lower(),
        birth_year=birth_year,
        lga_region_id=lga_region_id,
        publication_status="verified",
        active=True,
    )
    session.add(off)
    session.flush()
    return off


def test_tier_for_relation_and_reconcile_evidence_tier(seeded_session: Session):
    assert tier_for_relation("appointed_by") == "documented"
    assert tier_for_relation("deputy_to") == "documented"
    assert tier_for_relation("family_of") == "documented"
    assert tier_for_relation("grew_up_together") == "documented"
    assert tier_for_relation("worked_together", method="owner") == "documented"

    assert tier_for_relation("same_school_alumni") == "shared_attribute"
    assert tier_for_relation("same_lga_cohort") == "shared_attribute"

    assert tier_for_relation("worked_together") == "overlapping_service"
    assert tier_for_relation("served_on_same_bench") == "overlapping_service"
    assert tier_for_relation("served_in_same_cabinet") == "overlapping_service"
    assert tier_for_relation("same_law_school_cohort") == "overlapping_service"

    fec = seeded_session.exec(
        select(Institution).where(Institution.slug == "federal-executive-council")
    ).one()
    unilag = seeded_session.exec(
        select(Institution).where(Institution.slug == "university-of-lagos")
    ).one()
    ikeja = seeded_session.exec(
        select(AdminRegion).where(AdminRegion.slug == "lagos-ikeja", AdminRegion.kind == "lga")
    ).one()

    pres = _make_official(seeded_session, slug="pres-tier", name="President Tier", birth_year=1960, lga_region_id=ikeja.id)
    vp = _make_official(seeded_session, slug="vp-tier", name="Vice President Tier", birth_year=1962, lga_region_id=ikeja.id)
    min_a = _make_official(seeded_session, slug="min-tier", name="Minister Tier")

    seeded_session.add_all(
        [
            Position(
                official_id=pres.id,
                institution_id=fec.id,
                title="President of Nigeria",
                branch="executive",
                started_on=date(2023, 5, 29),
                temporal_status="current",
                temporal_basis="source",
                source_name="State House",
            ),
            Position(
                official_id=vp.id,
                institution_id=fec.id,
                title="Vice President of Nigeria",
                branch="executive",
                started_on=date(2023, 5, 29),
                temporal_status="current",
                temporal_basis="source",
                source_name="State House",
            ),
            Position(
                official_id=min_a.id,
                institution_id=fec.id,
                title="Minister of Finance",
                branch="executive",
                started_on=date(2023, 8, 21),
                temporal_status="current",
                temporal_basis="source",
                source_name="State House",
            ),
            EducationRecord(
                official_id=pres.id,
                institution_id=unilag.id,
                start_year=1978,
                end_year=1982,
                source_name="UNILAG",
            ),
            EducationRecord(
                official_id=min_a.id,
                institution_id=unilag.id,
                start_year=1995,
                end_year=1999,
                source_name="UNILAG",
            ),
        ]
    )
    seeded_session.commit()

    reconcile_relationships(seeded_session)
    rels = {r.relation_key: r for r in seeded_session.exec(select(OfficialRelation))}

    deputy_key = relation_key(pres.id, vp.id, "deputy_to", "institution", fec.id)
    cab_key = relation_key(pres.id, min_a.id, "served_in_same_cabinet", "institution", fec.id)
    alumni_key = relation_key(pres.id, min_a.id, "same_school_alumni", "school", unilag.id)
    lga_key = relation_key(pres.id, vp.id, "same_lga_cohort", "lga", ikeja.id)

    assert rels[deputy_key].evidence_tier == "documented"
    assert rels[cab_key].evidence_tier == "overlapping_service"
    assert rels[alumni_key].evidence_tier == "shared_attribute"
    assert rels[lga_key].evidence_tier == "shared_attribute"


def test_ego_network_returns_by_tier_buckets(session: Session):
    center = _make_official(session, slug="center-off", name="Center Official")
    doc_peer = _make_official(session, slug="doc-peer", name="Documented Peer")
    svc_peer = _make_official(session, slug="svc-peer", name="Service Peer")
    attr_peer = _make_official(session, slug="attr-peer", name="Attribute Peer")

    def _add_edge(peer: Official, relation: str, label: str):
        lo, hi = sorted((center.id, peer.id))
        session.add(
            OfficialRelation(
                relation_key=relation_key(lo, hi, relation, "source", peer.id),
                official_a_id=lo,
                official_b_id=hi,
                relation=relation,
                evidence_tier=tier_for_relation(relation, "rule"),
                context_kind="source",
                context_id=peer.id,
                context_label=label,
                evidence=json.dumps([{"kind": "test"}]),
                source_url="https://example.org/evidence",
                method="rule",
                confidence=0.85,
                status="shown",
            )
        )

    _add_edge(doc_peer, "appointed_by", "Presidential appointment")
    _add_edge(svc_peer, "worked_together", "Ministry committee")
    _add_edge(attr_peer, "same_lga_cohort", "Ikeja LGA")
    session.commit()

    net = ego_network(session, center.id, max_hops=1)
    assert set(net["by_tier"].keys()) == {"documented", "overlapping_service", "shared_attribute"}
    assert [e["peer"]["slug"] for e in net["by_tier"]["documented"]] == ["doc-peer"]
    assert [e["peer"]["slug"] for e in net["by_tier"]["overlapping_service"]] == ["svc-peer"]
    assert [e["peer"]["slug"] for e in net["by_tier"]["shared_attribute"]] == ["attr-peer"]


def test_find_paths_and_connections_shared_attribute_filtering(client: TestClient, seeded_session: Session):
    off_a = _make_official(seeded_session, slug="path-a", name="Path Alpha")
    off_b = _make_official(seeded_session, slug="path-b", name="Path Beta")
    off_c = _make_official(seeded_session, slug="path-c", name="Path Gamma")

    def _edge(x: Official, y: Official, rel: str, label: str):
        lo, hi = sorted((x.id, y.id))
        seeded_session.add(
            OfficialRelation(
                relation_key=relation_key(lo, hi, rel, "source", x.id),
                official_a_id=lo,
                official_b_id=hi,
                relation=rel,
                evidence_tier=tier_for_relation(rel, "rule"),
                context_kind="source",
                context_id=x.id,
                context_label=label,
                evidence=json.dumps([{"kind": "test"}]),
                source_url="https://example.org/path-evidence",
                method="rule",
                confidence=0.75,
                status="shown",
            )
        )

    _edge(off_a, off_b, "same_lga_cohort", "Ikeja LGA Cohort")
    _edge(off_b, off_c, "same_school_alumni", "University of Lagos")
    seeded_session.commit()

    assert find_paths(seeded_session, off_a.id, off_c.id) == []
    assert find_paths(seeded_session, off_a.id, off_c.id, include_shared_attributes=False) == []

    included = find_paths(seeded_session, off_a.id, off_c.id, include_shared_attributes=True)
    assert len(included) == 1
    assert included[0]["hops"] == 2
    assert [s["evidence_tier"] for s in included[0]["steps"]] == ["shared_attribute", "shared_attribute"]

    api_default = client.get(f"/api/v1/connections/path?a={off_a.slug}&b={off_c.slug}")
    assert api_default.status_code == 200
    assert api_default.json()["include_shared"] is False
    assert api_default.json()["paths"] == []

    api_false = client.get(f"/api/v1/connections/path?a={off_a.slug}&b={off_c.slug}&include_shared=false")
    assert api_false.status_code == 200
    assert api_false.json()["include_shared"] is False
    assert api_false.json()["paths"] == []

    api_true = client.get(f"/api/v1/connections/path?a={off_a.slug}&b={off_c.slug}&include_shared=true")
    assert api_true.status_code == 200
    assert api_true.json()["include_shared"] is True
    assert len(api_true.json()["paths"]) == 1

    html_default = client.get(f"/connections?a={off_a.slug}&b={off_c.slug}")
    assert html_default.status_code == 200
    assert "dark:" not in html_default.text
    assert 'name="include_shared"' in html_default.text
    assert "Include shared background attributes (same alumni / LGA)" in html_default.text
    assert "Shortest-path results exclude passive shared attributes by default" in html_default.text
    assert "No verified path found within 4 hops" in html_default.text

    html_included = client.get(f"/connections?a={off_a.slug}&b={off_c.slug}&include_shared=1")
    assert html_included.status_code == 200
    assert "dark:" not in html_included.text
    assert "Connection Chain #1" in html_included.text
    assert "checked" in html_included.text


def test_seat_succession_acting_badge_and_tiered_official_detail(client: TestClient, seeded_session: Session):
    ministry = seeded_session.exec(
        select(Institution).where(Institution.slug == "federal-ministry-of-justice")
    ).one()

    former_holder = _make_official(seeded_session, slug="abubakar-malami", name="Abubakar Malami")
    acting_holder = _make_official(seeded_session, slug="beatrice-jedy-agba", name="Beatrice Jedy-Agba")
    doc_peer = _make_official(seeded_session, slug="doc-colleague", name="Bola Tinubu")
    svc_peer = _make_official(seeded_session, slug="svc-colleague", name="Lateef Fagbemi")
    attr_peer = _make_official(seeded_session, slug="attr-colleague", name="Chidi Okafor")

    pos_former = Position(
        official_id=former_holder.id,
        institution_id=ministry.id,
        title="Attorney General of the Federation and Minister of Justice",
        seat_slug="attorney-general-of-the-federation",
        is_acting=False,
        branch="executive",
        mandate_kind="appointed",
        started_on=date(2015, 11, 11),
        ended_on=date(2023, 5, 29),
        temporal_status="former",
        temporal_basis="end_date",
        source_name="State House",
        source_url="https://statehouse.gov.ng/former-agf",
    )
    seeded_session.add(pos_former)
    seeded_session.commit()

    # Before replacement, seat appears vacant
    vacancies_before = vacant_seats(seeded_session)
    assert any(v["seat_slug"] == "attorney-general-of-the-federation" for v in vacancies_before)

    vac_resp = client.get("/api/v1/seats/vacancies")
    assert vac_resp.status_code == 200
    assert any(item["seat_slug"] == "attorney-general-of-the-federation" for item in vac_resp.json()["items"])

    # Submit and approve an acting move into the same canonical seat_slug
    move = submit_move(
        seeded_session,
        MoveInput(
            official_id=acting_holder.id,
            to_institution_id=ministry.id,
            to_title="Acting Solicitor General / AGF",
            to_seat_slug="attorney-general-of-the-federation",
            to_is_acting=True,
            to_branch="executive",
            move_kind="appointment",
            effective_on=date(2023, 6, 1),
            source_name="Federal Ministry of Justice",
            source_url="https://justice.gov.ng/acting-agf",
            source_excerpt="Designated in acting capacity pending ministerial confirmation.",
        ),
    )
    approved = approve_move(seeded_session, move.id, note="Verified acting designation")
    assert approved.resulting_position_id is not None

    pos_acting = seeded_session.get(Position, approved.resulting_position_id)
    assert pos_acting is not None
    assert pos_acting.seat_slug == "attorney-general-of-the-federation"
    assert pos_acting.is_acting is True

    # Seat is no longer vacant
    assert not any(v["seat_slug"] == "attorney-general-of-the-federation" for v in vacant_seats(seeded_session))

    timeline = seat_timeline(seeded_session, "attorney-general-of-the-federation")
    assert timeline["is_vacant"] is False
    assert [h["official"].id for h in timeline["holders"]] == [former_holder.id, acting_holder.id]
    assert timeline["holders"][1]["is_acting"] is True

    former_succ = predecessors_and_successors(seeded_session, pos_former)
    assert former_succ is not None
    assert former_succ["predecessor"] is None
    assert former_succ["successor"]["official"].id == acting_holder.id

    acting_succ = predecessors_and_successors(seeded_session, pos_acting)
    assert acting_succ is not None
    assert acting_succ["predecessor"]["official"].id == former_holder.id
    assert acting_succ["successor"] is None

    seat_api = client.get("/api/v1/seats/attorney-general-of-the-federation")
    assert seat_api.status_code == 200
    seat_json = seat_api.json()
    assert seat_json["is_vacant"] is False
    assert len(seat_json["holders"]) == 2
    assert seat_json["holders"][1]["is_acting"] is True

    assert client.get("/api/v1/seats/does-not-exist").status_code == 404

    # Attach 1 edge in each of the 3 tiers to acting_holder
    for peer, rel, lbl in [
        (doc_peer, "appointed_by", "State House appointment"),
        (svc_peer, "worked_together", "Federal Ministry of Justice"),
        (attr_peer, "same_school_alumni", "University of Lagos"),
    ]:
        lo, hi = sorted((acting_holder.id, peer.id))
        seeded_session.add(
            OfficialRelation(
                relation_key=relation_key(lo, hi, rel, "source", peer.id),
                official_a_id=lo,
                official_b_id=hi,
                relation=rel,
                evidence_tier=tier_for_relation(rel, "rule"),
                context_kind="source",
                context_id=peer.id,
                context_label=lbl,
                evidence=json.dumps([{"kind": "test"}]),
                source_url="https://example.org/rel",
                method="rule",
                confidence=0.85,
                status="shown",
            )
        )
    seeded_session.commit()

    detail_acting = client.get(f"/officials/{acting_holder.slug}")
    assert detail_acting.status_code == 200
    html = detail_acting.text
    assert "dark:" not in html
    assert "Acting</span>" in html
    assert "bg-amber-50" in html
    assert "Predecessor:" in html
    assert f'/officials/{former_holder.slug}' in html
    assert "Documented Relationships" in html
    assert "Verified Overlapping Service &amp; Cohorts" in html
    assert "Shared Background Attributes" in html
    assert "Shared school alumni status or LGA origin does not imply a personal relationship, political alliance, or influence." in html
    assert '<svg id="ego-svg"' in html

    detail_former = client.get(f"/officials/{former_holder.slug}")
    assert detail_former.status_code == 200
    assert "Successor:" in detail_former.text
    assert f'/officials/{acting_holder.slug}' in detail_former.text


def test_alembic_upgrade_head_and_check_with_step2_columns(tmp_path: Path):
    db_path = (tmp_path / "step2_mig.db").resolve()
    db_url = f"sqlite:///{db_path.as_posix()}"
    env = os.environ.copy()
    env["DATABASE_URL"] = db_url
    env["AUTO_CREATE_SCHEMA"] = "false"

    up = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=ROOT_DIR,
        env=env,
        capture_output=True,
        text=True,
    )
    assert up.returncode == 0, f"alembic upgrade failed:\n{up.stdout}\n{up.stderr}"

    chk = subprocess.run(
        [sys.executable, "-m", "alembic", "check"],
        cwd=ROOT_DIR,
        env=env,
        capture_output=True,
        text=True,
    )
    assert chk.returncode == 0, f"alembic check failed:\n{chk.stdout}\n{chk.stderr}"

    engine = create_engine(db_url)
    try:
        insp = inspect(engine)
        pos_cols = {c["name"] for c in insp.get_columns("position")}
        move_cols = {c["name"] for c in insp.get_columns("officemove")}
        rel_cols = {c["name"] for c in insp.get_columns("officialrelation")}

        assert {"seat_slug", "is_acting"}.issubset(pos_cols)
        assert {"to_seat_slug", "to_is_acting"}.issubset(move_cols)
        assert "evidence_tier" in rel_cols
    finally:
        engine.dispose()
