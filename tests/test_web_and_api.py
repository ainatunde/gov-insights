"""Integration tests for public web routes, light-theme enforcement, forms, and JSON APIs."""
from __future__ import annotations

import json
import xml.etree.ElementTree as ET
from datetime import date

from fastapi.testclient import TestClient
from sqlmodel import Session, select

from app.models import (
    AdminRegion,
    AlertSubscription,
    Correction,
    Institution,
    OfficeMove,
    Official,
    OfficialRelation,
    Position,
)
from app.relationships.inference import relation_key


def _seed_sample_data(session: Session) -> dict[str, str]:
    lagos = session.exec(select(AdminRegion).where(AdminRegion.slug == "lagos", AdminRegion.kind == "state")).one()
    ikeja = session.exec(select(AdminRegion).where(AdminRegion.slug == "lagos-ikeja", AdminRegion.kind == "lga")).one()
    supreme = session.exec(select(Institution).where(Institution.slug == "supreme-court-of-nigeria")).one()
    fec = session.exec(select(Institution).where(Institution.slug == "federal-executive-council")).one()

    off1 = Official(
        slug="kudirat-kekere-ekun",
        name="Kudirat Kekere-Ekun",
        normalized_name="kudirat kekere-ekun",
        honorifics="Hon. Justice, CFR",
        state_region_id=lagos.id,
        lga_region_id=ikeja.id,
        publication_status="verified",
        active=True,
    )
    off2 = Official(
        slug="bola-ahmed-tinubu",
        name="Bola Ahmed Tinubu",
        normalized_name="bola ahmed tinubu",
        honorifics="GCFR",
        state_region_id=lagos.id,
        lga_region_id=ikeja.id,
        publication_status="verified",
        active=True,
    )
    session.add_all([off1, off2])
    session.flush()

    pos1 = Position(
        official_id=off1.id,
        institution_id=supreme.id,
        title="Chief Justice of Nigeria",
        branch="judicial",
        started_on=date(2024, 8, 23),
        temporal_status="current",
        temporal_basis="source",
        source_name="NJC",
        source_url="https://njc.gov.ng/cjn",
    )
    pos2 = Position(
        official_id=off2.id,
        institution_id=fec.id,
        title="President of Nigeria",
        branch="executive",
        started_on=date(2023, 5, 29),
        temporal_status="current",
        temporal_basis="source",
        source_name="State House",
        source_url="https://statehouse.gov.ng",
    )
    session.add_all([pos1, pos2])
    session.flush()

    move = OfficeMove(
        official_id=off1.id,
        to_institution_id=supreme.id,
        to_title="Chief Justice of Nigeria",
        to_branch="judicial",
        move_kind="confirmation",
        effective_on=date(2024, 9, 25),
        source_name="Senate Gazette",
        source_url="https://nass.gov.ng/cjn-confirm",
        source_excerpt="Senate confirms Justice Kudirat Kekere-Ekun as Chief Justice of Nigeria.",
        status="approved",
        resulting_position_id=pos1.id,
    )
    session.add(move)

    lo, hi = sorted((off1.id, off2.id))
    session.add(
        OfficialRelation(
            relation_key=relation_key(lo, hi, "same_lga_cohort", "lga", ikeja.id),
            official_a_id=lo,
            official_b_id=hi,
            relation="same_lga_cohort",
            context_kind="lga",
            context_id=ikeja.id,
            context_label="Ikeja LGA",
            evidence=json.dumps([{"kind": "lga_cohort"}]),
            source_url="https://example.org/lagos",
            method="rule",
            confidence=0.8,
            status="shown",
        )
    )
    session.commit()
    return {
        "off1_slug": off1.slug,
        "off2_slug": off2.slug,
        "inst_slug": supreme.slug,
    }


def _assert_light_theme(html: str) -> None:
    assert "bg-slate-50" in html
    assert "bg-slate-950" not in html
    assert "bg-gray-900" not in html
    assert "dark:" not in html


def test_public_pages_render_light_theme_and_rss(client: TestClient, seeded_session: Session):
    ctx = _seed_sample_data(seeded_session)

    html_paths = [
        "/",
        "/officials",
        f"/officials/{ctx['off1_slug']}",
        "/judiciary",
        "/local-governments",
        "/institutions",
        f"/institutions/{ctx['inst_slug']}",
        "/moves",
        f"/connections?a={ctx['off1_slug']}&b={ctx['off2_slug']}",
    ]
    for path in html_paths:
        resp = client.get(path)
        assert resp.status_code == 200, f"GET {path} returned {resp.status_code}"
        _assert_light_theme(resp.text)

    rss_resp = client.get("/moves.xml")
    assert rss_resp.status_code == 200
    assert "xml" in rss_resp.headers["content-type"]
    root = ET.fromstring(rss_resp.text)
    assert root.tag == "rss"
    items = root.findall("./channel/item")
    assert len(items) == 1


def test_follow_and_correction_forms_persist_and_redirect(client: TestClient, seeded_session: Session):
    ctx = _seed_sample_data(seeded_session)
    slug = ctx["off1_slug"]

    follow_resp = client.post(
        f"/officials/{slug}/follow",
        data={"email": "citizen@example.ng", "keyword": "Supreme Court"},
        follow_redirects=False,
    )
    assert follow_resp.status_code == 303
    assert follow_resp.headers["location"] == f"/officials/{slug}?alert_saved=1"

    subs = list(seeded_session.exec(select(AlertSubscription)))
    assert len(subs) == 1
    assert subs[0].email == "citizen@example.ng"
    assert subs[0].keyword == "Supreme Court"

    corr_resp = client.post(
        f"/officials/{slug}/correction",
        data={
            "claim_summary": "Appointment date",
            "correction_text": "Sworn in as acting CJN on 23 August 2024.",
            "evidence_url": "https://supremecourt.gov.ng/cjn",
            "submitter_name": "Chidi Okonkwo",
            "submitter_email": "chidi@example.ng",
        },
        follow_redirects=False,
    )
    assert corr_resp.status_code == 303
    assert corr_resp.headers["location"] == f"/officials/{slug}?correction_saved=1"

    corrs = list(seeded_session.exec(select(Correction)))
    assert len(corrs) == 1
    assert corrs[0].claim_summary == "Appointment date"
    assert corrs[0].status == "pending"


def test_json_api_v1_endpoints(client: TestClient, seeded_session: Session):
    ctx = _seed_sample_data(seeded_session)

    health = client.get("/api/v1/health")
    assert health.status_code == 200
    assert health.json()["status"] == "ok"
    assert "guardian" in health.json()

    officials = client.get("/api/v1/officials")
    assert officials.status_code == 200
    assert officials.json()["total"] == 2

    rels = client.get(f"/api/v1/officials/{ctx['off1_slug']}/relationships")
    assert rels.status_code == 200
    assert len(rels.json()["links"]) == 1

    path = client.get(f"/api/v1/connections/path?a={ctx['off1_slug']}&b={ctx['off2_slug']}")
    assert path.status_code == 200
    assert len(path.json()["paths"]) == 1
    assert path.json()["paths"][0]["hops"] == 1

    lagos_lgas = client.get("/api/v1/regions?kind=lga&parent_slug=lagos")
    assert lagos_lgas.status_code == 200
    assert lagos_lgas.json()["count"] == 20

    search = client.get("/api/v1/search?q=Kudirat")
    assert search.status_code == 200
    assert len(search.json()["officials"]) == 1
