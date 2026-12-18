"""Tests for Nigerian honorific normalization, temporal classification, retirement alerts, and OfficeMove."""
from __future__ import annotations

from datetime import date

import pytest
from sqlmodel import Session, select

from app.models import Institution, Official, Position
from app.people.moves import MoveError, MoveInput, approve_move, reject_move, submit_move
from app.people.normalize import normalize_name, strip_honorifics
from app.people.temporal import judicial_retirement_alerts, mark_deceased, reconcile


@pytest.mark.parametrize(
    ("raw", "expected_clean", "expected_norm"),
    [
        (
            "Hon. Justice Kudirat Kekere-Ekun, CFR",
            "Kudirat Kekere-Ekun",
            "kudirat kekere-ekun",
        ),
        (
            "Sen. Godswill Akpabio, CON",
            "Godswill Akpabio",
            "godswill akpabio",
        ),
        (
            "Alhaji Bola Ahmed Tinubu, GCFR",
            "Bola Ahmed Tinubu",
            "bola ahmed tinubu",
        ),
        (
            "Barr. Nyesom Wike, CON",
            "Nyesom Wike",
            "nyesom wike",
        ),
    ],
)
def test_strip_honorifics_and_normalize_name(raw: str, expected_clean: str, expected_norm: str):
    clean, honorifics = strip_honorifics(raw)
    assert clean == expected_clean
    assert len(honorifics) >= 2
    assert normalize_name(raw) == expected_norm


def test_temporal_wikidata_unknown_to_corroborated_and_deceased(seeded_session: Session):
    inst = seeded_session.exec(
        select(Institution).where(Institution.slug == "federal-ministry-of-justice")
    ).one()
    official = Official(
        slug="lateef-fagbemi",
        name="Lateef Fagbemi",
        normalized_name="lateef fagbemi",
        publication_status="verified",
    )
    seeded_session.add(official)
    seeded_session.flush()

    kg_pos = Position(
        official_id=official.id,
        institution_id=inst.id,
        title="Attorney General of the Federation",
        branch="executive",
        mandate_kind="appointed",
        ended_on=None,
        temporal_status="current",  # even if initially mislabeled, reconcile fixes KG-only
        source_name="Wikidata",
        source_url="https://www.wikidata.org/wiki/Q12345",
    )
    seeded_session.add(kg_pos)
    seeded_session.commit()

    reconcile(seeded_session)
    seeded_session.refresh(kg_pos)
    assert kg_pos.temporal_status == "unknown"
    assert kg_pos.temporal_basis == "knowledge_graph_only"

    # Corroborate same (official_id, institution_id) with a live non-KG source
    news_pos = Position(
        official_id=official.id,
        institution_id=inst.id,
        title="Minister of Justice",
        branch="executive",
        mandate_kind="appointed",
        ended_on=None,
        source_name="Premium Times Nigeria",
        source_url="https://www.premiumtimesng.com/news/1",
    )
    seeded_session.add(news_pos)
    seeded_session.commit()

    reconcile(seeded_session)
    seeded_session.refresh(kg_pos)
    seeded_session.refresh(news_pos)
    assert kg_pos.temporal_status == "current"
    assert kg_pos.temporal_basis == "corroborated"
    assert news_pos.temporal_status == "current"

    # Mark deceased -> open positions become historical / deceased
    official.death_year = 2026
    seeded_session.add(official)
    updated = mark_deceased(seeded_session, official.id)
    seeded_session.commit()
    seeded_session.refresh(kg_pos)
    seeded_session.refresh(news_pos)
    assert updated == 2
    assert kg_pos.temporal_status == "historical"
    assert kg_pos.temporal_basis == "deceased"
    assert news_pos.temporal_status == "historical"
    assert news_pos.temporal_basis == "deceased"


def test_judicial_retirement_alerts(seeded_session: Session):
    supreme = seeded_session.exec(
        select(Institution).where(Institution.slug == "supreme-court-of-nigeria")
    ).one()
    appeal = seeded_session.exec(
        select(Institution).where(Institution.slug == "court-of-appeal-nigeria")
    ).one()
    lagos_hc = seeded_session.exec(
        select(Institution).where(Institution.slug == "lagos-high-court")
    ).one()

    def _add_judge(slug: str, name: str, birth_year: int, inst: Institution, title: str):
        off = Official(slug=slug, name=name, normalized_name=name.lower(), birth_year=birth_year)
        seeded_session.add(off)
        seeded_session.flush()
        seeded_session.add(
            Position(
                official_id=off.id,
                institution_id=inst.id,
                title=title,
                branch="judicial",
                temporal_status="current",
                temporal_basis="source",
                source_name="NJC",
            )
        )
        return off

    sc_old = _add_judge("sc-old", "Justice Old Supreme", 1955, supreme, "Justice of the Supreme Court")
    ca_old = _add_judge("ca-old", "Justice Old Appeal", 1956, appeal, "Justice of the Court of Appeal")
    ca_mid = _add_judge("ca-mid", "Justice Mid Appeal", 1959, appeal, "Justice of the Court of Appeal")
    hc_old = _add_judge("hc-old", "Justice Old High", 1955, lagos_hc, "Judge of Lagos High Court")
    hc_65 = _add_judge("hc-65", "Justice SixtyFive High", 1961, lagos_hc, "Judge of Lagos High Court")
    hc_young = _add_judge("hc-young", "Justice Young High", 1970, lagos_hc, "Judge of Lagos High Court")
    seeded_session.commit()

    alerts = judicial_retirement_alerts(seeded_session, as_of_year=2026)
    flagged_ids = {a["official_id"]: a for a in alerts}

    assert sc_old.id in flagged_ids
    assert flagged_ids[sc_old.id]["statutory_limit"] == 70
    assert "Fifth Alteration" in flagged_ids[sc_old.id]["statutory_basis"]
    assert ca_old.id in flagged_ids
    assert flagged_ids[ca_old.id]["statutory_limit"] == 70
    assert "Fifth Alteration" in flagged_ids[ca_old.id]["statutory_basis"]
    assert hc_old.id in flagged_ids
    assert flagged_ids[hc_old.id]["statutory_limit"] == 70
    assert "Fifth Alteration" in flagged_ids[hc_old.id]["statutory_basis"]

    assert ca_mid.id not in flagged_ids  # age 67 < 70 harmonized limit
    assert hc_65.id not in flagged_ids  # age 65 < 70 under Fifth Alteration Act, 2023
    assert hc_young.id not in flagged_ids  # age 56 < 70 harmonized limit


def test_submit_approve_and_reject_move(seeded_session: Session):
    appeal = seeded_session.exec(
        select(Institution).where(Institution.slug == "court-of-appeal-nigeria")
    ).one()
    supreme = seeded_session.exec(
        select(Institution).where(Institution.slug == "supreme-court-of-nigeria")
    ).one()
    official = Official(
        slug="amina-augie",
        name="Amina Augie",
        normalized_name="amina augie",
        publication_status="verified",
    )
    seeded_session.add(official)
    seeded_session.flush()

    old_pos = Position(
        official_id=official.id,
        institution_id=appeal.id,
        title="Justice of the Court of Appeal",
        branch="judicial",
        started_on=date(2002, 1, 1),
        temporal_status="current",
        temporal_basis="source",
        source_name="NJC",
    )
    seeded_session.add(old_pos)
    seeded_session.commit()

    move = submit_move(
        seeded_session,
        MoveInput(
            official_id=official.id,
            from_position_id=old_pos.id,
            to_institution_id=supreme.id,
            to_title="Justice of the Supreme Court",
            to_branch="judicial",
            move_kind="appointment",
            effective_on=date(2024, 5, 1),
            source_name="Premium Times Nigeria",
            source_url="https://www.premiumtimesng.com/sc-appointment",
            source_excerpt="Amina Augie appointed Justice of the Supreme Court",
            origin="operator",
        ),
    )
    assert move.status == "pending"

    approved = approve_move(seeded_session, move.id, note="Verified by NJC gazette")
    seeded_session.refresh(old_pos)
    assert approved.status == "approved"
    assert approved.resulting_position_id is not None
    assert old_pos.ended_on == date(2024, 5, 1)
    assert old_pos.temporal_status == "former"

    new_pos = seeded_session.get(Position, approved.resulting_position_id)
    assert new_pos is not None
    assert new_pos.institution_id == supreme.id
    assert new_pos.temporal_status == "current"

    with pytest.raises(MoveError):
        approve_move(seeded_session, move.id)

    # Rejecting a move leaves Positions untouched
    move2 = submit_move(
        seeded_session,
        MoveInput(
            official_id=official.id,
            to_institution_id=appeal.id,
            to_title="Acting President",
            to_branch="judicial",
            source_name="Rumour Blog",
        ),
    )
    rejected = reject_move(seeded_session, move2.id, note="Unsubstantiated")
    assert rejected.status == "rejected"
    assert rejected.resulting_position_id is None
