"""Phase 1 P0/High remediation regression suite covering all 8 critical/high fixes."""
from __future__ import annotations

import csv
import io
import re
import zlib
from datetime import date, datetime, timezone
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from app.config import get_settings
from app.curation.career_news import process_curated_moves
from app.curation.entity_linking import link_item_to_officials
from app.curation.wikidata_officials import sync_wikidata_batch, upsert_wikidata_official
from app.models import (
    CuratedItem,
    EducationRecord,
    GeneratedReport,
    Institution,
    OfficeMove,
    OfficeSeat,
    Official,
    OfficialRelation,
    PartyMembership,
    Position,
    PositionEvidence,
    Source,
    SourceType,
)
from app.people import temporal
from app.people.succession import reconcile_seat_statuses, vacant_seats
from app.relationships.inference import reconcile_relationships, relation_key
from app.reports.generator import generate_report_pdf

_RAW_QID_RE = re.compile(r"\bQ\d+\b")


def _make_verified_official(
    session: Session,
    *,
    slug: str,
    name: str,
    publication_status: str = "verified",
    active: bool = True,
) -> Official:
    off = Official(
        slug=slug,
        name=name,
        normalized_name=name.lower(),
        publication_status=publication_status,
        active=active,
    )
    session.add(off)
    session.flush()
    return off


def _non_kg_source(session: Session) -> Source:
    src = session.exec(
        select(Source).where(Source.source_type != SourceType.WIKIDATA.value)
    ).first()
    if src is not None:
        return src
    src = Source(
        slug="test-press-rss",
        name="Channels Television",
        source_type=SourceType.RSS.value,
        url="https://example.ng/rss",
        country_code="NG",
        active=True,
    )
    session.add(src)
    session.flush()
    return src


def _extract_pdf_text(pdf_bytes: bytes) -> str:
    """Decompress FlateDecode streams from an fpdf2 PDF so rendered strings can be asserted."""
    parts: list[str] = []
    for raw_stream in re.findall(rb"stream\r?\n(.*?)\r?\nendstream", pdf_bytes, re.DOTALL):
        try:
            parts.append(zlib.decompress(raw_stream).decode("latin-1", "ignore"))
        except zlib.error:
            parts.append(raw_stream.decode("latin-1", "ignore"))
    return "\n".join(parts)


def test_1_wikidata_raw_qid_batched_resolution_without_inline_labels(seeded_session: Session):
    """Unmodified Wikidata wbgetentities payloads (no inline 'label') must resolve via batched QID lookup."""
    request_log: list[tuple[str, str]] = []

    person_payload = {
        "entities": {
            "Q5001": {
                "type": "item",
                "id": "Q5001",
                "labels": {"en": {"language": "en", "value": "Amina Bello"}},
                "sitelinks": {"enwiki": {"site": "enwiki", "title": "Amina Bello"}},
                "claims": {
                    "P569": [
                        {
                            "mainsnak": {
                                "snaktype": "value",
                                "property": "P569",
                                "datavalue": {
                                    "value": {"time": "+1965-05-12T00:00:00Z"},
                                    "type": "time",
                                },
                            }
                        }
                    ],
                    "P19": [
                        {
                            "mainsnak": {
                                "snaktype": "value",
                                "property": "P19",
                                "datavalue": {
                                    "value": {"entity-type": "item", "numeric-id": 20003, "id": "Q20003"},
                                    "type": "wikibase-entityid",
                                },
                            }
                        }
                    ],
                    "P102": [
                        {
                            "mainsnak": {
                                "snaktype": "value",
                                "property": "P102",
                                "datavalue": {
                                    "value": {"entity-type": "item", "numeric-id": 20004, "id": "Q20004"},
                                    "type": "wikibase-entityid",
                                },
                            }
                        }
                    ],
                    "P69": [
                        {
                            "id": "Q5001$edu-1",
                            "mainsnak": {
                                "snaktype": "value",
                                "property": "P69",
                                "datavalue": {
                                    "value": {"entity-type": "item", "numeric-id": 20002, "id": "Q20002"},
                                    "type": "wikibase-entityid",
                                },
                            },
                            "qualifiers": {
                                "P580": [
                                    {
                                        "snaktype": "value",
                                        "property": "P580",
                                        "datavalue": {
                                            "value": {"time": "+1983-09-01T00:00:00Z"},
                                            "type": "time",
                                        },
                                    }
                                ],
                                "P582": [
                                    {
                                        "snaktype": "value",
                                        "property": "P582",
                                        "datavalue": {
                                            "value": {"time": "+1987-06-01T00:00:00Z"},
                                            "type": "time",
                                        },
                                    }
                                ],
                            },
                        }
                    ],
                    "P39": [
                        {
                            "id": "Q5001$pos-1",
                            "mainsnak": {
                                "snaktype": "value",
                                "property": "P39",
                                "datavalue": {
                                    "value": {"entity-type": "item", "numeric-id": 20001, "id": "Q20001"},
                                    "type": "wikibase-entityid",
                                },
                            },
                            "qualifiers": {
                                "P580": [
                                    {
                                        "snaktype": "value",
                                        "property": "P580",
                                        "datavalue": {
                                            "value": {"time": "+2023-08-21T00:00:00Z"},
                                            "type": "time",
                                        },
                                    }
                                ]
                            },
                        },
                        {
                            "id": "Q5001$pos-unresolved",
                            "mainsnak": {
                                "snaktype": "value",
                                "property": "P39",
                                "datavalue": {
                                    "value": {"entity-type": "item", "numeric-id": 9999999, "id": "Q9999999"},
                                    "type": "wikibase-entityid",
                                },
                            },
                        },
                    ],
                },
            }
        }
    }

    label_batch_payload = {
        "entities": {
            "Q20001": {"id": "Q20001", "labels": {"en": {"language": "en", "value": "Minister of Finance"}}},
            "Q20002": {"id": "Q20002", "labels": {"en": {"language": "en", "value": "University of Lagos"}}},
            "Q20003": {"id": "Q20003", "labels": {"en": {"language": "en", "value": "Kano"}}},
            "Q20004": {"id": "Q20004", "labels": {"en": {"language": "en", "value": "All Progressives Congress"}}},
            "Q9999999": {"id": "Q9999999", "missing": ""},
        }
    }

    def handler(request: httpx.Request) -> httpx.Response:
        host = request.url.host or ""
        props = request.url.params.get("props", "")
        request_log.append((host, props))
        if "query.wikidata.org" in host:
            return httpx.Response(
                200,
                json={"results": {"bindings": [{"person": {"value": "http://www.wikidata.org/entity/Q5001"}}]}},
            )
        if "claims" in props:
            return httpx.Response(200, json=person_payload)
        if props == "labels":
            ids_param = set((request.url.params.get("ids") or "").split("|"))
            assert {"Q20001", "Q20002", "Q20003", "Q20004", "Q9999999"}.issubset(ids_param)
            return httpx.Response(200, json=label_batch_payload)
        raise AssertionError(f"Unexpected Wikidata request: {request.url}")

    with httpx.Client(transport=httpx.MockTransport(handler)) as mock_client:
        summary = sync_wikidata_batch(seeded_session, limit=5, client=mock_client)

    assert summary["status"] == "ok"
    assert summary["upserted"] == 1
    assert [props for host, props in request_log if "www.wikidata.org" in host] == [
        "labels|claims|sitelinks",
        "labels",
    ]

    official = seeded_session.exec(select(Official).where(Official.wikidata_qid == "Q5001")).one()
    assert official.name == "Amina Bello"
    assert official.birth_place == "Kano"
    assert not _RAW_QID_RE.search(official.birth_place or "")

    positions = list(seeded_session.exec(select(Position).where(Position.official_id == official.id)))
    assert len(positions) == 1
    assert positions[0].title == "Minister of Finance"
    assert not _RAW_QID_RE.search(positions[0].title)

    inst = seeded_session.get(Institution, positions[0].institution_id)
    assert inst is not None
    assert inst.name == "Ministry of Finance"
    assert not _RAW_QID_RE.search(inst.name)

    parties = list(seeded_session.exec(select(PartyMembership).where(PartyMembership.official_id == official.id)))
    assert len(parties) == 1
    assert parties[0].party_slug == "all-progressives-congress"
    assert not _RAW_QID_RE.search(parties[0].party_slug)

    edus = list(seeded_session.exec(select(EducationRecord).where(EducationRecord.official_id == official.id)))
    assert len(edus) == 1
    school = seeded_session.get(Institution, edus[0].institution_id)
    assert school is not None
    assert school.name == "University of Lagos"
    assert not _RAW_QID_RE.search(school.name)

    all_titles = [p.title for p in seeded_session.exec(select(Position))]
    all_inst_names = [i.name for i in seeded_session.exec(select(Institution))]
    assert "Q9999999" not in all_titles
    assert "Q9999999" not in all_inst_names


def test_2_same_name_identity_disambiguation_across_distinct_qids(seeded_session: Session):
    """Two distinct Wikidata QIDs sharing identical name 'John Musa' must never conflate."""
    off_a = upsert_wikidata_official(
        seeded_session,
        {"qid": "Q1001", "name": "John Musa", "birth_year": 1960, "birth_place": "Kaduna"},
    )
    off_b = upsert_wikidata_official(
        seeded_session,
        {"qid": "Q1002", "name": "John Musa", "birth_year": 1978, "birth_place": "Jos"},
    )
    seeded_session.commit()

    rows = list(
        seeded_session.exec(
            select(Official).where(Official.wikidata_qid.in_(["Q1001", "Q1002"])).order_by(Official.wikidata_qid)
        )
    )
    assert len(rows) == 2
    assert off_a.id != off_b.id
    assert off_a.slug != off_b.slug
    assert {r.wikidata_qid for r in rows} == {"Q1001", "Q1002"}
    assert {r.name for r in rows} == {"John Musa"}
    assert rows[0].birth_place == "Kaduna"
    assert rows[1].birth_place == "Jos"


def test_3_temporal_corroboration_and_durable_position_evidence(seeded_session: Session):
    """Disqualified headlines must not corroborate; affirmative press creates durable PositionEvidence."""
    min_finance = seeded_session.exec(
        select(Institution).where(Institution.slug == "federal-ministry-of-finance")
    ).one()
    source = _non_kg_source(seeded_session)
    john = _make_verified_official(seeded_session, slug="john-doe-remed", name="John Doe")
    pos = Position(
        official_id=john.id,
        institution_id=min_finance.id,
        title="Minister of Finance",
        branch="executive",
        mandate_kind="appointed",
        temporal_status="unknown",
        temporal_basis="knowledge_graph_only",
        source_name="Wikidata",
    )
    seeded_session.add(pos)
    seeded_session.commit()
    seeded_session.refresh(pos)

    former_item = CuratedItem(
        source_id=source.id,
        title="Former Minister of Finance John Doe criticizes Federal Ministry of Finance",
        url="https://example.ng/news/former-finance-criticizes",
        publisher_domain="example.ng",
        published_at=datetime(2026, 11, 5, 10, 0, tzinfo=timezone.utc),
    )
    seeded_session.add(former_item)
    seeded_session.flush()
    link_item_to_officials(seeded_session, former_item)
    seeded_session.commit()
    seeded_session.refresh(pos)

    assert pos.temporal_status == "unknown"
    assert list(seeded_session.exec(select(PositionEvidence).where(PositionEvidence.position_id == pos.id))) == []

    current_item = CuratedItem(
        source_id=source.id,
        title="Minister of Finance John Doe briefs press at Federal Ministry of Finance",
        url="https://example.ng/news/finance-briefs-press",
        publisher_domain="example.ng",
        published_at=datetime(2026, 11, 10, 12, 0, tzinfo=timezone.utc),
    )
    seeded_session.add(current_item)
    seeded_session.flush()
    link_item_to_officials(seeded_session, current_item)
    seeded_session.commit()
    seeded_session.refresh(pos)

    evidence_rows = list(
        seeded_session.exec(select(PositionEvidence).where(PositionEvidence.position_id == pos.id))
    )
    assert len(evidence_rows) == 1
    assert evidence_rows[0].stance == "corroborates_current"
    assert pos.temporal_status == "current"
    assert pos.temporal_basis == "corroborated"

    temporal.reconcile(seeded_session)
    seeded_session.refresh(pos)
    assert pos.temporal_status == "current"
    assert pos.temporal_basis == "corroborated"


def test_4_safe_departure_move_does_not_close_unrelated_open_position(seeded_session: Session):
    """Resigning from an unrelated committee must stay pending with from_position_id=None."""
    source = _non_kg_source(seeded_session)
    lagos_gov = Institution(
        slug="lagos-state-government-remed",
        name="Lagos State Government",
        normalized_name="lagos state government",
        kind="state_government",
        country_code="NG",
        active=True,
    )
    seeded_session.add(lagos_gov)
    seeded_session.flush()

    jane = _make_verified_official(seeded_session, slug="jane-doe-remed", name="Jane Doe")
    gov_pos = Position(
        official_id=jane.id,
        institution_id=lagos_gov.id,
        title="Governor of Lagos State",
        branch="executive",
        mandate_kind="elected",
        started_on=date(2023, 5, 29),
        temporal_status="current",
        temporal_basis="source",
        source_name="INEC",
    )
    seeded_session.add(gov_pos)
    seeded_session.flush()

    resign_item = CuratedItem(
        source_id=source.id,
        title="Jane Doe resigns as Chairperson of Sports Committee",
        url="https://example.ng/news/jane-doe-resigns-sports",
        publisher_domain="example.ng",
        published_at=datetime(2026, 11, 12, 9, 0, tzinfo=timezone.utc),
    )
    seeded_session.add(resign_item)
    seeded_session.commit()

    summary = process_curated_moves(seeded_session, items=[resign_item])
    assert summary["extracted"] == 1
    assert summary["pending"] == 1

    move = seeded_session.exec(
        select(OfficeMove).where(OfficeMove.source_url == resign_item.url)
    ).one()
    assert move.from_position_id is None
    assert move.status == "pending"

    seeded_session.refresh(gov_pos)
    assert gov_pos.temporal_status == "current"
    assert gov_pos.ended_on is None


def test_5_relationship_preservation_exact_date_overlap_and_principal_deputy_direction(
    seeded_session: Session,
):
    """Preserve Wikidata family_of edges, require exact date overlap, and enforce principal->deputy direction."""
    fam_a = _make_verified_official(seeded_session, slug="rel-fam-a", name="Sadiq Abubakar")
    fam_b = _make_verified_official(seeded_session, slug="rel-fam-b", name="Zainab Abubakar")
    fam_key = relation_key(fam_a.id, fam_b.id, "family_of", "source", None)
    lo, hi = sorted((fam_a.id, fam_b.id))
    seeded_session.add(
        OfficialRelation(
            relation_key=fam_key,
            official_a_id=lo,
            official_b_id=hi,
            relation="family_of",
            evidence_tier="documented",
            context_kind="source",
            context_label="Wikidata sibling (P3373)",
            temporal_status="historical",
            evidence='{"kind": "wikidata_family"}',
            source_url="https://www.wikidata.org/wiki/Q1",
            method="wikidata",
            confidence=0.9,
            status="shown",
        )
    )

    non_overlap_inst = Institution(
        slug="remed-non-overlap-agency",
        name="Nigerian Maritime Agency",
        normalized_name="nigerian maritime agency",
        kind="agency",
        country_code="NG",
        active=True,
    )
    state_inst = Institution(
        slug="remed-oyo-state-government",
        name="Oyo State Government",
        normalized_name="oyo state government",
        kind="state_government",
        country_code="NG",
        active=True,
    )
    seeded_session.add_all([non_overlap_inst, state_inst])
    seeded_session.flush()

    off_1 = _make_verified_official(seeded_session, slug="rel-non-ov-1", name="Kolawole Ade")
    off_2 = _make_verified_official(seeded_session, slug="rel-non-ov-2", name="Nnamdi Eze")
    seeded_session.add_all(
        [
            Position(
                official_id=off_1.id,
                institution_id=non_overlap_inst.id,
                title="Director General",
                branch="agency",
                started_on=date(2023, 1, 1),
                ended_on=date(2023, 4, 1),
                temporal_status="former",
                temporal_basis="end_date",
                source_name="Official Gazette",
            ),
            Position(
                official_id=off_2.id,
                institution_id=non_overlap_inst.id,
                title="Director General",
                branch="agency",
                started_on=date(2023, 6, 1),
                ended_on=date(2023, 12, 1),
                temporal_status="former",
                temporal_basis="end_date",
                source_name="Official Gazette",
            ),
        ]
    )

    dep_1 = _make_verified_official(seeded_session, slug="rel-dep-1", name="Bayo Ogunleye")
    dep_2 = _make_verified_official(seeded_session, slug="rel-dep-2", name="Chidi Nwosu")
    seeded_session.add_all(
        [
            Position(
                official_id=dep_1.id,
                institution_id=state_inst.id,
                title="Deputy Governor of Oyo State",
                branch="executive",
                mandate_kind="elected",
                started_on=date(2019, 5, 29),
                ended_on=date(2023, 5, 29),
                temporal_status="former",
                temporal_basis="end_date",
                source_name="INEC",
            ),
            Position(
                official_id=dep_2.id,
                institution_id=state_inst.id,
                title="Deputy Governor of Oyo State",
                branch="executive",
                mandate_kind="elected",
                started_on=date(2019, 5, 29),
                ended_on=date(2023, 5, 29),
                temporal_status="former",
                temporal_basis="end_date",
                source_name="INEC",
            ),
        ]
    )
    seeded_session.commit()

    reconcile_relationships(seeded_session)

    fam_edge = seeded_session.exec(
        select(OfficialRelation).where(OfficialRelation.relation_key == fam_key)
    ).one()
    assert fam_edge.status == "shown"

    lo_no, hi_no = sorted((off_1.id, off_2.id))
    non_ov_edges = list(
        seeded_session.exec(
            select(OfficialRelation).where(
                OfficialRelation.official_a_id == lo_no,
                OfficialRelation.official_b_id == hi_no,
                OfficialRelation.relation.in_(["worked_together", "served_in_same_cabinet"]),
                OfficialRelation.status == "shown",
            )
        )
    )
    assert non_ov_edges == []

    lo_dep, hi_dep = sorted((dep_1.id, dep_2.id))
    dep_dep_edges = list(
        seeded_session.exec(
            select(OfficialRelation).where(
                OfficialRelation.official_a_id == lo_dep,
                OfficialRelation.official_b_id == hi_dep,
                OfficialRelation.relation == "deputy_to",
                OfficialRelation.status == "shown",
            )
        )
    )
    assert dep_dep_edges == []

    governor = _make_verified_official(seeded_session, slug="rel-gov-oyo", name="Seyi Makinde Test")
    seeded_session.add(
        Position(
            official_id=governor.id,
            institution_id=state_inst.id,
            title="Governor of Oyo State",
            branch="executive",
            mandate_kind="elected",
            started_on=date(2019, 5, 29),
            ended_on=date(2023, 5, 29),
            temporal_status="former",
            temporal_basis="end_date",
            source_name="INEC",
        )
    )
    seeded_session.commit()

    reconcile_relationships(seeded_session)

    lo_gd, hi_gd = sorted((governor.id, dep_1.id))
    deputy_edge = seeded_session.exec(
        select(OfficialRelation).where(
            OfficialRelation.official_a_id == lo_gd,
            OfficialRelation.official_b_id == hi_gd,
            OfficialRelation.relation == "deputy_to",
            OfficialRelation.status == "shown",
        )
    ).one()
    assert deputy_edge.is_directed is True
    assert deputy_edge.direction_source_id == governor.id


def test_6_national_office_registry_unknown_vs_confirmed_vacant_and_coverage_api(
    seeded_session: Session,
    client: TestClient,
):
    """Seeded seats start at incumbent_unknown (0 vacancies); former tenure marks confirmed_vacant."""
    seats = list(seeded_session.exec(select(OfficeSeat)))
    assert len(seats) >= 817
    assert all(s.occupancy_status == "incumbent_unknown" for s in seats)

    lga_seats = [s for s in seats if s.branch == "local_government" or s.slug.startswith("chairman-")]
    assert len(lga_seats) == 774

    assert vacant_seats(seeded_session) == []

    cov_resp = client.get("/api/v1/seats/coverage")
    assert cov_resp.status_code == 200
    cov = cov_resp.json()
    assert cov["incumbent_unknown"] >= 817
    assert cov["confirmed_vacant"] == 0
    assert cov["lga_chairmanships"]["total"] == 774

    pres_seat = seeded_session.exec(
        select(OfficeSeat).where(OfficeSeat.slug == "president-of-nigeria")
    ).one()
    former_pres = _make_verified_official(seeded_session, slug="remed-former-pres", name="Former President Test")
    seeded_session.add(
        Position(
            official_id=former_pres.id,
            institution_id=pres_seat.institution_id,
            seat_id=pres_seat.id,
            seat_slug=pres_seat.slug,
            title=pres_seat.title,
            branch="executive",
            mandate_kind="elected",
            started_on=date(2015, 5, 29),
            ended_on=date(2023, 5, 29),
            temporal_status="former",
            temporal_basis="end_date",
            source_name="State House",
        )
    )
    seeded_session.commit()

    reconcile_seat_statuses(seeded_session)
    seeded_session.refresh(pres_seat)
    assert pres_seat.occupancy_status == "confirmed_vacant"

    vacancies = vacant_seats(seeded_session)
    assert [v["seat_slug"] for v in vacancies] == ["president-of-nigeria"]

    cov_after = client.get("/api/v1/seats/coverage").json()
    assert cov_after["confirmed_vacant"] == 1


def test_7_strict_publication_status_verified_gate(
    seeded_session: Session,
    client: TestClient,
):
    """Non-verified officials (pending_review, rejected, merged) must 404 everywhere and omit from CSV."""
    verified_off = _make_verified_official(
        seeded_session,
        slug="gate-verified-official",
        name="Verified Public Official",
        publication_status="verified",
    )
    non_verified = [
        _make_verified_official(
            seeded_session,
            slug="gate-pending-official",
            name="Pending Review Official",
            publication_status="pending_review",
        ),
        _make_verified_official(
            seeded_session,
            slug="gate-rejected-official",
            name="Rejected Draft Official",
            publication_status="rejected",
        ),
        _make_verified_official(
            seeded_session,
            slug="gate-merged-official",
            name="Merged Duplicate Official",
            publication_status="merged",
        ),
    ]
    seeded_session.commit()

    for off in non_verified:
        assert client.get(f"/officials/{off.slug}").status_code == 404
        assert client.get(f"/api/v1/officials/{off.slug}").status_code == 404
        assert client.get(f"/api/v1/officials/{off.slug}/relationships").status_code == 404
        assert (
            client.get(
                "/api/v1/connections/path",
                params={"a": verified_off.slug, "b": off.slug},
            ).status_code
            == 404
        )
        assert (
            client.get(
                "/api/v1/connections/shared",
                params={"a": verified_off.slug, "b": off.slug},
            ).status_code
            == 404
        )

    csv_resp = client.get("/export/officials.csv")
    assert csv_resp.status_code == 200
    parsed_rows = list(csv.DictReader(io.StringIO(csv_resp.text)))
    exported_slugs = {row["slug"] for row in parsed_rows}
    assert verified_off.slug in exported_slugs
    for off in non_verified:
        assert off.slug not in exported_slugs


def test_8_period_filtered_immutable_pdf_reports_and_zero_url_secret_pro_key_creation(
    seeded_session: Session,
    client: TestClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """Period-filtered reports are immutable & cached by period; Pro key creation never leaks secrets in URLs."""
    monkeypatch.setenv("EVIDENCE_VAULT_ROOT", str(tmp_path / "vault"))
    get_settings.cache_clear()

    min_finance = seeded_session.exec(
        select(Institution).where(Institution.slug == "federal-ministry-of-finance")
    ).one()
    off = _make_verified_official(seeded_session, slug="remed-report-off", name="Halima Yusuf")

    nov_move = OfficeMove(
        official_id=off.id,
        to_institution_id=min_finance.id,
        to_title="November Appointee Role",
        to_branch="executive",
        move_kind="appointment",
        effective_on=date(2026, 11, 15),
        source_name="State House Gazette",
        source_excerpt="November 2026 appointment notice.",
        status="approved",
    )
    dec_move = OfficeMove(
        official_id=off.id,
        to_institution_id=min_finance.id,
        to_title="December Appointee Role",
        to_branch="executive",
        move_kind="appointment",
        effective_on=date(2026, 12, 10),
        source_name="State House Gazette",
        source_excerpt="December 2026 appointment notice.",
        status="approved",
    )
    seeded_session.add_all([nov_move, dec_move])
    seeded_session.commit()

    pdf_1, rep_1 = generate_report_pdf(
        seeded_session,
        "appointments-tracker",
        period_start=date(2026, 11, 1),
        period_end=date(2026, 11, 30),
        persist=True,
    )
    pdf_2, rep_2 = generate_report_pdf(
        seeded_session,
        "appointments-tracker",
        period_start=date(2026, 11, 1),
        period_end=date(2026, 11, 30),
        persist=True,
    )

    assert rep_1 is not None and rep_2 is not None
    assert rep_2.id == rep_1.id
    assert pdf_1 == pdf_2
    assert (
        len(
            list(
                seeded_session.exec(
                    select(GeneratedReport).where(GeneratedReport.report_type == "appointments-tracker")
                )
            )
        )
        == 1
    )

    pdf_text = _extract_pdf_text(pdf_1)
    assert "November Appointee Role" in pdf_text
    assert "December Appointee Role" not in pdf_text

    resp = client.post(
        "/admin/pro/keys/create",
        data={
            "org_name": "Punch Media",
            "org_type": "media",
            "email": "desk@punch.example.ng",
            "plan_tier": "pro",
        },
        headers={"Origin": "http://testserver"},
        follow_redirects=False,
    )
    assert resp.status_code == 200
    assert "location" not in {k.lower() for k in resp.headers}
    assert "gi_pro_" in resp.text
    assert not re.search(r'(?:href|src|action)=["\'][^"\']*gi_pro_', resp.text, re.IGNORECASE)
    assert not re.search(r"https?://[^\s\"'<>]*gi_pro_", resp.text, re.IGNORECASE)
    assert not re.search(r"\?[^\s\"'<>]*gi_pro_", resp.text, re.IGNORECASE)
