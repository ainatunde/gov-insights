"""Comprehensive v2 feature tests: migrations, auth, Wikipedia parser, merge, CSV, GDELT/velocity, 2-hop graph, exports, rate limit, and admin CRUD."""
from __future__ import annotations

import csv
import io
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import inspect
from sqlmodel import Session, create_engine, select

from app.analytics.velocity import trending_officials
from app.auth.service import ADMIN_COOKIE_NAME
from app.cache import cache_clear
from app.config import get_settings
from app.curation.bulk_import import import_officials_csv
from app.curation.wikipedia_bio import enrich_official_from_wikipedia, parse_wikipedia_infobox
from app.models import (
    ActivityEvent,
    AdminRegion,
    CuratedItem,
    CuratedItemOfficial,
    EducationRecord,
    GkgArticle,
    GkgArticleOfficial,
    Institution,
    Official,
    OfficialRelation,
    PartyMembership,
    Position,
    Source,
)
from app.people.merge import merge_officials
from app.relationships.graph import ego_network, shared_connections
from app.relationships.inference import relation_key
from app.web.ratelimit import reset_rate_limits

ROOT_DIR = Path(__file__).resolve().parent.parent


def test_alembic_upgrade_head_creates_core_and_v2_tables(tmp_path: Path):
    db_path = (tmp_path / "mig.db").resolve()
    db_url = f"sqlite:///{db_path.as_posix()}"
    env = os.environ.copy()
    env["DATABASE_URL"] = db_url
    env["AUTO_CREATE_SCHEMA"] = "false"

    proc = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=ROOT_DIR,
        env=env,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, f"alembic upgrade failed:\n{proc.stdout}\n{proc.stderr}"

    engine = create_engine(db_url, connect_args={"check_same_thread": False})
    try:
        tables = set(inspect(engine).get_table_names())
    finally:
        engine.dispose()

    expected = {"partymembership", "activityevent", "gkgarticleofficial", "official", "adminregion"}
    assert expected.issubset(tables)


def test_admin_browser_login_and_logout(
    client: TestClient,
    session: Session,
    monkeypatch: pytest.MonkeyPatch,
):
    _ = session
    monkeypatch.setenv("DEBUG", "false")
    monkeypatch.setenv("ADMIN_API_KEY", "secret-123")
    get_settings.cache_clear()
    client.base_url = "https://testserver"

    redirect_resp = client.get("/admin", headers={"Accept": "text/html"}, follow_redirects=False)
    assert redirect_resp.status_code == 303
    assert redirect_resp.headers["location"] == "/admin/login"

    wrong_resp = client.post(
        "/admin/login",
        data={"api_key": "wrong-key"},
        headers={"Origin": "https://testserver"},
        follow_redirects=False,
    )
    assert wrong_resp.status_code == 401

    login_resp = client.post(
        "/admin/login",
        data={"api_key": "secret-123"},
        headers={"Origin": "https://testserver"},
        follow_redirects=False,
    )
    assert login_resp.status_code == 303
    assert login_resp.headers["location"] == "/admin"
    assert login_resp.cookies.get(ADMIN_COOKIE_NAME) == "secret-123"

    authed_resp = client.get("/admin", headers={"Accept": "text/html"}, follow_redirects=False)
    assert authed_resp.status_code == 200
    assert "Admin Console" in authed_resp.text

    logout_resp = client.post(
        "/admin/logout",
        headers={"Origin": "https://testserver"},
        follow_redirects=False,
    )
    assert logout_resp.status_code == 303
    assert logout_resp.headers["location"] == "/admin/login"
    set_cookie_hdr = logout_resp.headers.get("set-cookie", "")
    assert ADMIN_COOKIE_NAME in set_cookie_hdr

    after_logout = client.get("/admin", headers={"Accept": "text/html"}, follow_redirects=False)
    assert after_logout.status_code == 303
    assert after_logout.headers["location"] == "/admin/login"


def test_wikipedia_infobox_parser_and_enricher_idempotent(session: Session):
    wikitext = """
{{Infobox judge
| name = Justice Amina Bello
| birth_place = [[Abeokuta]], [[Ogun State]]
| alma_mater = [[University of Lagos]]<br>[[Nigerian Law School]]
| party = PDP (1999–2014)<br>APC (2014–present)
}}
'''Amina Bello''' is a Nigerian jurist. She was called to the Nigerian Bar in 1988.
"""
    parsed = parse_wikipedia_infobox(wikitext, title="Amina Bello")
    assert parsed["alma_mater"] == ["University of Lagos", "Nigerian Law School"]
    assert parsed["birth_place"] == "Abeokuta, Ogun State"
    assert parsed["bar_call_year"] == 1988
    assert len(parsed["party_history"]) == 2
    assert parsed["party_history"][0]["party_slug"] == "pdp"
    assert parsed["party_history"][0]["start_year"] == 1999
    assert parsed["party_history"][0]["end_year"] == 2014
    assert parsed["party_history"][1]["party_slug"] == "apc"
    assert parsed["party_history"][1]["start_year"] == 2014
    assert parsed["party_history"][1]["end_year"] is None

    official = Official(
        slug="amina-bello",
        name="Amina Bello",
        normalized_name="amina bello",
        wikipedia_title="Amina Bello",
        publication_status="verified",
    )
    session.add(official)
    session.commit()

    page_url = "https://en.wikipedia.org/wiki/Amina_Bello"
    first = enrich_official_from_wikipedia(session, official, wikitext=wikitext, page_url=page_url)
    session.refresh(official)

    assert official.bar_call_year == 1988
    assert official.birth_place == "Abeokuta, Ogun State"
    assert first["education_added"] == 2
    assert first["party_memberships_added"] == 2

    edus = list(session.exec(select(EducationRecord).where(EducationRecord.official_id == official.id)))
    parties = list(session.exec(select(PartyMembership).where(PartyMembership.official_id == official.id)))
    assert len(edus) == 2
    assert len(parties) == 2

    second = enrich_official_from_wikipedia(session, official, wikitext=wikitext, page_url=page_url)
    assert second["education_added"] == 0
    assert second["party_memberships_added"] == 0
    assert len(list(session.exec(select(EducationRecord).where(EducationRecord.official_id == official.id)))) == 2
    assert len(list(session.exec(select(PartyMembership).where(PartyMembership.official_id == official.id)))) == 2


def test_merge_officials_transfers_records_and_withdraws_self_loop(seeded_session: Session):
    inst = seeded_session.exec(select(Institution).where(Institution.slug == "supreme-court-of-nigeria")).one()
    school = seeded_session.exec(select(Institution).where(Institution.slug == "university-of-lagos")).one()
    src = seeded_session.exec(select(Source)).first()
    assert inst.id is not None and school.id is not None and src is not None and src.id is not None

    off_a = Official(
        slug="chidi-okafor-dup",
        name="Chief Chidi Okafor",
        normalized_name="chidi okafor dup",
        bar_call_year=1992,
        publication_status="verified",
    )
    off_b = Official(
        slug="chidi-okafor",
        name="Chidi Okafor",
        normalized_name="chidi okafor",
        publication_status="verified",
    )
    off_c = Official(
        slug="ngozi-eze",
        name="Ngozi Eze",
        normalized_name="ngozi eze",
        publication_status="verified",
    )
    seeded_session.add_all([off_a, off_b, off_c])
    seeded_session.flush()
    assert off_a.id is not None and off_b.id is not None and off_c.id is not None

    seeded_session.add(
        Position(
            official_id=off_a.id,
            institution_id=inst.id,
            title="Justice",
            branch="judicial",
            temporal_status="current",
            source_name="NJC",
        )
    )
    seeded_session.add(
        EducationRecord(
            official_id=off_a.id,
            institution_id=school.id,
            degree="LL.B",
            start_year=1987,
            source_name="Wikipedia",
        )
    )
    seeded_session.add(
        PartyMembership(
            official_id=off_a.id,
            party_slug="apc",
            source_name="INEC",
        )
    )
    seeded_session.add(
        ActivityEvent(
            official_id=off_a.id,
            institution_id=inst.id,
            kind="ruling",
            status="concluded",
            title="Delivered constitutional panel judgment",
            source_name="Law Report",
        )
    )

    curated_item = CuratedItem(
        source_id=src.id,
        title="Chidi Okafor addresses judicial seminar",
        url="https://premiumtimesng.com/chidi-okafor-seminar",
        publisher_domain="premiumtimesng.com",
        published_at=datetime.now(timezone.utc),
    )
    gkg_art = GkgArticle(
        gkg_record_id="20261217120000-99",
        url="https://thecable.ng/chidi-okafor-gkg",
        domain="thecable.ng",
        title="Chidi Okafor at Abuja conference",
        tone=1.5,
        published_at=datetime.now(timezone.utc),
    )
    seeded_session.add_all([curated_item, gkg_art])
    seeded_session.flush()
    assert curated_item.id is not None and gkg_art.id is not None

    seeded_session.add(CuratedItemOfficial(item_id=curated_item.id, official_id=off_a.id))
    seeded_session.add(GkgArticleOfficial(article_id=gkg_art.id, official_id=off_a.id))

    lo_ab, hi_ab = sorted((off_a.id, off_b.id))
    self_loop_rel = OfficialRelation(
        relation_key=relation_key(lo_ab, hi_ab, "worked_together", "institution", inst.id),
        official_a_id=lo_ab,
        official_b_id=hi_ab,
        relation="worked_together",
        context_kind="institution",
        context_id=inst.id,
        context_label=inst.name,
        evidence=json.dumps([{"kind": "test"}]),
        confidence=0.85,
        status="shown",
    )
    lo_ac, hi_ac = sorted((off_a.id, off_c.id))
    peer_rel = OfficialRelation(
        relation_key=relation_key(lo_ac, hi_ac, "worked_together", "institution", inst.id),
        official_a_id=lo_ac,
        official_b_id=hi_ac,
        relation="worked_together",
        context_kind="institution",
        context_id=inst.id,
        context_label=inst.name,
        evidence=json.dumps([{"kind": "test"}]),
        confidence=0.9,
        status="shown",
    )
    seeded_session.add_all([self_loop_rel, peer_rel])
    seeded_session.commit()

    summary = merge_officials(seeded_session, off_a.id, off_b.id)
    assert summary["positions"] == 1
    assert summary["education_records"] == 1
    assert summary["party_memberships"] == 1
    assert summary["activity_events"] == 1
    assert summary["curated_items"] == 1
    assert summary["gkg_articles"] == 1
    assert summary["relations_withdrawn"] == 1
    assert summary["relations_rekeyed"] == 1

    seeded_session.refresh(off_a)
    seeded_session.refresh(off_b)
    seeded_session.refresh(self_loop_rel)
    seeded_session.refresh(peer_rel)

    assert off_a.publication_status == "merged"
    assert off_a.merged_into_id == off_b.id
    assert off_a.active is False
    assert off_b.bar_call_year == 1992

    assert seeded_session.exec(select(Position).where(Position.official_id == off_b.id)).first() is not None
    assert seeded_session.exec(select(EducationRecord).where(EducationRecord.official_id == off_b.id)).first() is not None
    assert seeded_session.exec(select(PartyMembership).where(PartyMembership.official_id == off_b.id)).first() is not None
    assert seeded_session.exec(select(ActivityEvent).where(ActivityEvent.official_id == off_b.id)).first() is not None
    assert seeded_session.exec(select(CuratedItemOfficial).where(CuratedItemOfficial.official_id == off_b.id)).first() is not None
    assert seeded_session.exec(select(GkgArticleOfficial).where(GkgArticleOfficial.official_id == off_b.id)).first() is not None

    assert self_loop_rel.status == "withdrawn"
    lo_bc, hi_bc = sorted((off_b.id, off_c.id))
    assert peer_rel.status == "shown"
    assert peer_rel.official_a_id == lo_bc
    assert peer_rel.official_b_id == hi_bc
    assert peer_rel.relation_key == relation_key(lo_bc, hi_bc, "worked_together", "institution", inst.id)


def test_bulk_import_csv_lga_judge_and_rejects_missing_source_url(seeded_session: Session):
    csv_text = "\n".join(
        [
            "name,state,lga,title,institution,branch,mandate_kind,party,bar_call_year,school,started_on,source_url",
            "Akeem Dauda,Lagos,Ikeja,Executive Chairman,,local_government,elected,APC,,University of Lagos,2021-07-27,https://lagosstate.gov.ng/ikeja",
            "Hon. Justice Funke Adeyemi,Lagos,,Judge of the High Court,Lagos State High Court,judicial,appointed,,1995,Nigerian Law School,2018-05-01,https://lagosjudiciary.gov.ng/funke",
            "Missing Source Person,Lagos,Ikeja,Councillor,,local_government,elected,PDP,,,,",
        ]
    )

    result = import_officials_csv(seeded_session, csv_text)
    assert result["created_officials"] == 2
    assert result["positions_added"] == 2
    assert len(result["errors"]) == 1
    assert "source_url" in result["errors"][0]

    assert (
        seeded_session.exec(select(Official).where(Official.normalized_name == "missing source person")).first()
        is None
    )

    ikeja_reg = seeded_session.exec(
        select(AdminRegion).where(AdminRegion.slug == "lagos-ikeja", AdminRegion.kind == "lga")
    ).one()
    ikeja_council = seeded_session.exec(
        select(Institution).where(Institution.slug == "lagos-ikeja-lga-council")
    ).one()
    lagos_hc = seeded_session.exec(select(Institution).where(Institution.slug == "lagos-high-court")).one()

    chair = seeded_session.exec(select(Official).where(Official.normalized_name == "akeem dauda")).one()
    assert chair.lga_region_id == ikeja_reg.id
    chair_pos = seeded_session.exec(select(Position).where(Position.official_id == chair.id)).one()
    assert chair_pos.institution_id == ikeja_council.id
    assert chair_pos.branch == "local_government"
    assert chair_pos.mandate_kind == "elected"
    assert len(list(seeded_session.exec(select(EducationRecord).where(EducationRecord.official_id == chair.id)))) == 1
    assert len(list(seeded_session.exec(select(PartyMembership).where(PartyMembership.official_id == chair.id)))) == 1

    judge = seeded_session.exec(select(Official).where(Official.normalized_name == "funke adeyemi")).one()
    assert judge.bar_call_year == 1995
    judge_pos = seeded_session.exec(select(Position).where(Position.official_id == judge.id)).one()
    assert judge_pos.institution_id == lagos_hc.id
    assert judge_pos.branch == "judicial"
    assert len(list(seeded_session.exec(select(EducationRecord).where(EducationRecord.official_id == judge.id)))) == 1


def test_gdelt_linking_velocity_and_api_trending(client: TestClient, seeded_session: Session):
    cache_clear()
    try:
        src = seeded_session.exec(select(Source)).first()
        assert src is not None and src.id is not None

        off_top = Official(
            slug="oluremi-adeyemi",
            name="Oluremi Adeyemi",
            normalized_name="oluremi adeyemi",
            publication_status="verified",
            active=True,
        )
        off_second = Official(
            slug="suleiman-bello",
            name="Suleiman Bello",
            normalized_name="suleiman bello",
            publication_status="verified",
            active=True,
        )
        seeded_session.add_all([off_top, off_second])
        seeded_session.flush()
        assert off_top.id is not None and off_second.id is not None

        now = datetime.now(timezone.utc)
        item1 = CuratedItem(
            source_id=src.id,
            title="Oluremi Adeyemi leads policy briefing",
            url="https://premiumtimesng.com/oluremi-1",
            publisher_domain="premiumtimesng.com",
            published_at=now - timedelta(hours=2),
            sentiment_score=0.4,
            sentiment_label="positive",
        )
        item2 = CuratedItem(
            source_id=src.id,
            title="Oluremi Adeyemi meets stakeholders",
            url="https://thecable.ng/oluremi-2",
            publisher_domain="thecable.ng",
            published_at=now - timedelta(days=2),
            sentiment_score=0.2,
            sentiment_label="positive",
        )
        item3 = CuratedItem(
            source_id=src.id,
            title="Suleiman Bello attends summit",
            url="https://dailytrust.com/suleiman-1",
            publisher_domain="dailytrust.com",
            published_at=now - timedelta(days=3),
            sentiment_score=0.0,
            sentiment_label="neutral",
        )
        gkg = GkgArticle(
            gkg_record_id="20261217123000-7",
            url="https://reuters.com/nigeria/oluremi-adeyemi",
            domain="reuters.com",
            title="Oluremi Adeyemi GDELT mention",
            tone=3.0,
            published_at=now - timedelta(hours=4),
        )
        seeded_session.add_all([item1, item2, item3, gkg])
        seeded_session.flush()
        assert item1.id and item2.id and item3.id and gkg.id

        seeded_session.add_all(
            [
                CuratedItemOfficial(item_id=item1.id, official_id=off_top.id),
                CuratedItemOfficial(item_id=item2.id, official_id=off_top.id),
                CuratedItemOfficial(item_id=item3.id, official_id=off_second.id),
                GkgArticleOfficial(article_id=gkg.id, official_id=off_top.id),
            ]
        )
        seeded_session.commit()

        ranked = trending_officials(seeded_session, days=7, limit=10)
        assert len(ranked) == 2
        assert ranked[0]["official"]["slug"] == "oluremi-adeyemi"
        assert ranked[0]["mentions_7d"] == 3
        assert ranked[0]["mentions_24h"] == 2
        assert ranked[1]["official"]["slug"] == "suleiman-bello"
        assert ranked[1]["mentions_7d"] == 1

        resp = client.get("/api/v1/trending?days=7&limit=10")
        assert resp.status_code == 200
        payload = resp.json()
        assert len(payload["items"]) == 2
        assert payload["items"][0]["official"]["slug"] == "oluremi-adeyemi"
        assert payload["items"][0]["mentions_7d"] == 3
        assert payload["items"][1]["official"]["slug"] == "suleiman-bello"
        assert payload["items"][1]["mentions_7d"] == 1
    finally:
        cache_clear()


def test_two_hop_ego_network_and_shared_connections(client: TestClient, seeded_session: Session):
    lagos = seeded_session.exec(select(AdminRegion).where(AdminRegion.slug == "lagos", AdminRegion.kind == "state")).one()
    unilag = seeded_session.exec(select(Institution).where(Institution.slug == "university-of-lagos")).one()
    assert lagos.id is not None and unilag.id is not None

    off_a = Official(
        slug="alpha-official",
        name="Alpha Official",
        normalized_name="alpha official",
        state_region_id=lagos.id,
        publication_status="verified",
    )
    off_b = Official(
        slug="beta-official",
        name="Beta Official",
        normalized_name="beta official",
        publication_status="verified",
    )
    off_c = Official(
        slug="gamma-official",
        name="Gamma Official",
        normalized_name="gamma official",
        state_region_id=lagos.id,
        publication_status="verified",
    )
    seeded_session.add_all([off_a, off_b, off_c])
    seeded_session.flush()
    assert off_a.id and off_b.id and off_c.id

    seeded_session.add_all(
        [
            EducationRecord(
                official_id=off_a.id,
                institution_id=unilag.id,
                start_year=1990,
                end_year=1994,
                source_name="Wikipedia",
            ),
            EducationRecord(
                official_id=off_c.id,
                institution_id=unilag.id,
                start_year=1995,
                end_year=1999,
                source_name="Wikipedia",
            ),
        ]
    )

    lo_ab, hi_ab = sorted((off_a.id, off_b.id))
    lo_bc, hi_bc = sorted((off_b.id, off_c.id))
    seeded_session.add_all(
        [
            OfficialRelation(
                relation_key=relation_key(lo_ab, hi_ab, "worked_together", "source", None),
                official_a_id=lo_ab,
                official_b_id=hi_ab,
                relation="worked_together",
                context_kind="source",
                context_label="Senate Panel",
                evidence=json.dumps([{"kind": "test"}]),
                confidence=0.9,
                status="shown",
            ),
            OfficialRelation(
                relation_key=relation_key(lo_bc, hi_bc, "worked_together", "source", None),
                official_a_id=lo_bc,
                official_b_id=hi_bc,
                relation="worked_together",
                context_kind="source",
                context_label="Ministry Taskforce",
                evidence=json.dumps([{"kind": "test"}]),
                confidence=0.85,
                status="shown",
            ),
        ]
    )
    seeded_session.commit()

    net = ego_network(seeded_session, off_a.id, max_hops=2)
    nodes_by_id = {n["id"]: n for n in net["nodes"]}
    assert off_c.id in nodes_by_id
    assert nodes_by_id[off_c.id]["hop"] == 2
    hop2_links = [lnk for lnk in net["links"] if lnk["peer"]["id"] == off_c.id]
    assert len(hop2_links) == 1
    assert hop2_links[0]["hop"] == 2

    shared = shared_connections(seeded_session, off_a.id, off_c.id)
    assert len(shared["mutual_colleagues"]) == 1
    assert shared["mutual_colleagues"][0]["official"].id == off_b.id
    assert len(shared["shared_schools"]) == 1
    assert shared["shared_schools"][0]["institution"].id == unilag.id
    assert shared["same_state"] is not None
    assert shared["same_state"].id == lagos.id

    api_resp = client.get(f"/api/v1/connections/shared?a={off_a.slug}&b={off_c.slug}")
    assert api_resp.status_code == 200
    data = api_resp.json()
    assert data["same_state"]["slug"] == "lagos"
    assert len(data["shared_schools"]) == 1
    assert data["shared_schools"][0]["institution"]["slug"] == "university-of-lagos"
    assert len(data["mutual_colleagues"]) == 1
    assert data["mutual_colleagues"][0]["official"]["slug"] == "beta-official"


def test_pagination_exports_opengraph_rate_limit_and_admin_crud(
    client: TestClient,
    seeded_session: Session,
    monkeypatch: pytest.MonkeyPatch,
):
    # 1. Institutions pagination (?page=2) with total > 24
    inst_page2 = client.get("/institutions?page=2")
    assert inst_page2.status_code == 200
    match = re.search(r"(\d+)\s+total\s+\(24 per page\)", inst_page2.text)
    assert match is not None
    assert int(match.group(1)) > 24
    assert "Page <strong class=\"text-slate-900\">2</strong>" in inst_page2.text

    # 2. CSV Exports
    for export_path in ("/export/officials.csv", "/export/judiciary.csv", "/export/local-governments.csv"):
        csv_resp = client.get(export_path)
        assert csv_resp.status_code == 200
        assert "text/csv" in csv_resp.headers["content-type"]
        rows = list(csv.reader(io.StringIO(csv_resp.text)))
        assert len(rows) >= 1

    # 3. Official detail OpenGraph + Party History + Civic Activity Log + GDELT mentions
    sample = Official(
        slug="ibrahim-musa",
        name="Ibrahim Musa",
        normalized_name="ibrahim musa",
        summary="Nigerian senator and committee chair.",
        publication_status="verified",
    )
    seeded_session.add(sample)
    seeded_session.flush()
    assert sample.id is not None

    seeded_session.add(PartyMembership(official_id=sample.id, party_slug="apc", source_name="INEC"))
    seeded_session.add(
        ActivityEvent(
            official_id=sample.id,
            kind="bill",
            status="passed",
            title="Electoral Reform Amendment Bill",
            source_name="National Assembly",
        )
    )
    gkg = GkgArticle(
        gkg_record_id="20261217124500-42",
        url="https://guardian.ng/ibrahim-musa-bill",
        domain="guardian.ng",
        title="Ibrahim Musa sponsors reform bill",
        tone=2.1,
    )
    seeded_session.add(gkg)
    seeded_session.flush()
    assert gkg.id is not None
    seeded_session.add(GkgArticleOfficial(article_id=gkg.id, official_id=sample.id))
    seeded_session.commit()

    detail_resp = client.get(f"/officials/{sample.slug}")
    assert detail_resp.status_code == 200
    assert '<meta property="og:title"' in detail_resp.text
    assert "Party History" in detail_resp.text
    assert "Civic Activity Log" in detail_resp.text
    assert "GDELT Global Knowledge Graph Mentions" in detail_resp.text
    assert "Electoral Reform Amendment Bill" in detail_resp.text
    assert "Ibrahim Musa sponsors reform bill" in detail_resp.text

    # 4. Rate limit on POST /officials/{slug}/follow
    reset_rate_limits()
    monkeypatch.setenv("RATE_LIMIT_PER_MINUTE", "3")
    get_settings.cache_clear()
    try:
        for _ in range(3):
            ok_follow = client.post(
                f"/officials/{sample.slug}/follow",
                data={"email": "watcher@example.ng"},
                follow_redirects=False,
            )
            assert ok_follow.status_code == 303
        limited = client.post(
            f"/officials/{sample.slug}/follow",
            data={"email": "watcher@example.ng"},
            follow_redirects=False,
        )
        assert limited.status_code == 429
    finally:
        reset_rate_limits()

    # 5. Admin CRUD forms with same-origin Origin header
    origin_hdr = {"Origin": "http://testserver"}

    add_off_1 = client.post(
        "/admin/officials/add",
        data={
            "name": "Senator Tunde Balogun",
            "title": "Senator",
            "institution_slug": "senate-of-nigeria",
            "branch": "legislative",
            "state_slug": "lagos",
            "party_slug": "apc",
            "birth_year": "1968",
            "source_name": "NASS",
            "source_url": "https://nass.gov.ng/tunde-balogun",
        },
        headers=origin_hdr,
        follow_redirects=False,
    )
    assert add_off_1.status_code == 303
    assert add_off_1.headers["location"].startswith("/admin?msg=")

    add_off_2 = client.post(
        "/admin/officials/add",
        data={
            "name": "Tunde Balogun Duplicate",
            "source_name": "Operator",
        },
        headers=origin_hdr,
        follow_redirects=False,
    )
    assert add_off_2.status_code == 303

    off_1 = seeded_session.exec(select(Official).where(Official.normalized_name == "tunde balogun")).one()
    off_2 = seeded_session.exec(select(Official).where(Official.normalized_name == "tunde balogun duplicate")).one()

    add_rel = client.post(
        "/admin/relations/add",
        data={
            "official_a_slug": off_1.slug,
            "official_b_slug": sample.slug,
            "relation": "party_ally",
            "context_label": "Senate APC Caucus",
            "source_url": "https://nass.gov.ng/caucus",
        },
        headers=origin_hdr,
        follow_redirects=False,
    )
    assert add_rel.status_code == 303
    assert len(list(seeded_session.exec(select(OfficialRelation)))) == 1

    add_act = client.post(
        "/admin/activities/add",
        data={
            "official_slug": off_1.slug,
            "kind": "hearing",
            "status": "ongoing",
            "title": "Public procurement oversight hearing",
            "event_date": "2026-12-10",
            "source_name": "Senate Committee",
            "source_url": "https://nass.gov.ng/hearing",
        },
        headers=origin_hdr,
        follow_redirects=False,
    )
    assert add_act.status_code == 303
    assert (
        seeded_session.exec(select(ActivityEvent).where(ActivityEvent.official_id == off_1.id)).first()
        is not None
    )

    merge_resp = client.post(
        "/admin/officials/merge",
        data={"source_slug": off_2.slug, "target_slug": off_1.slug},
        headers=origin_hdr,
        follow_redirects=False,
    )
    assert merge_resp.status_code == 303
    seeded_session.expire_all()
    merged_src = seeded_session.exec(select(Official).where(Official.slug == off_2.slug)).one()
    assert merged_src.publication_status == "merged"
    assert merged_src.merged_into_id == off_1.id

    csv_resp = client.post(
        "/admin/import/csv",
        data={
            "csv_text": (
                "name,state,title,institution,branch,mandate_kind,source_url\n"
                "Dr. Maryam Danjuma,Kano,Minister of Health,Federal Ministry of Health and Social Welfare,executive,appointed,https://statehouse.gov.ng/danjuma\n"
            ),
            "default_source_name": "Official Gazette",
        },
        headers=origin_hdr,
        follow_redirects=False,
    )
    assert csv_resp.status_code == 303
    assert seeded_session.exec(select(Official).where(Official.normalized_name == "maryam danjuma")).first() is not None
