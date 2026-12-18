"""Tests for Nigeria reference data seeding, models, and Guardian integrity checks."""
from __future__ import annotations

from sqlmodel import Session, func, select

from app.guardian.checks import run_all_checks
from app.models import AdminRegion, Country, Institution, Source
from app.seed import CORE_SOURCES, seed


def test_seed_creates_nigeria_hierarchy_courts_and_sources(session: Session):
    summary = seed(session)

    assert session.get(Country, "NG") is not None

    zones = list(session.exec(select(AdminRegion).where(AdminRegion.kind == "zone")))
    states = list(session.exec(select(AdminRegion).where(AdminRegion.kind == "state")))
    lgas = list(session.exec(select(AdminRegion).where(AdminRegion.kind == "lga")))

    assert len(zones) == 6
    assert len(states) == 37  # 36 states + FCT
    assert len(lgas) == 774
    assert len({r.slug for r in lgas}) == 774
    assert summary["total_lgas"] == 774

    lga_councils = list(session.exec(select(Institution).where(Institution.kind == "local_government")))
    assert len(lga_councils) == 774

    judiciary_slugs = {
        inst.slug
        for inst in session.exec(select(Institution).where(Institution.kind == "judiciary"))
    }
    for required_slug in (
        "supreme-court-of-nigeria",
        "court-of-appeal-nigeria",
        "federal-high-court-nigeria",
        "national-judicial-council",
    ):
        assert required_slug in judiciary_slugs

    state_high_courts = {f"{s.slug}-high-court" for s in states}
    assert state_high_courts.issubset(judiciary_slugs)
    assert len(state_high_courts) == 37

    sources = {s.slug for s in session.exec(select(Source))}
    assert {s["slug"] for s in CORE_SOURCES}.issubset(sources)


def test_seed_is_idempotent(session: Session):
    first = seed(session)
    assert first["zones_added"] == 6
    assert first["states_added"] == 37
    assert first["lgas_added"] == 774

    second = seed(session)
    assert second["zones_added"] == 0
    assert second["states_added"] == 0
    assert second["lgas_added"] == 0
    assert second["institutions_added"] == 0
    assert second["sources_added"] == 0
    assert second["seats_added"] == 0
    assert second["total_lgas"] == 774
    assert second["total_seats"] >= 817
    total_lgas = session.exec(select(func.count(AdminRegion.id)).where(AdminRegion.kind == "lga")).one()
    assert total_lgas == 774


def test_guardian_reports_nigeria_lgas_complete_on_seeded_db(seeded_session: Session):
    report = run_all_checks(seeded_session)
    by_id = {c["id"]: c for c in report["checks"]}

    assert by_id["nigeria_lgas_complete"]["status"] == "pass"
    assert "774/774 LGAs" in by_id["nigeria_lgas_complete"]["detail"]
    assert by_id["temporal_knowledge_graph_purity"]["status"] == "pass"
    assert by_id["deceased_official_purity"]["status"] == "pass"
