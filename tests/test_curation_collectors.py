"""Offline fixture tests for Google News, GDELT GKG, Wikidata, and career_news collectors."""
from __future__ import annotations

import io
import zipfile
from datetime import UTC, datetime

from sqlmodel import Session, select

from app.curation.career_news import (
    extract_move_deterministic,
    process_curated_moves,
    validate_verbatim_move,
)
from app.curation.gdelt_gkg import (
    COL_DATE,
    COL_DOMAIN,
    COL_EXTRAS,
    COL_ID,
    COL_LOCATIONS,
    COL_ORGANIZATIONS,
    COL_PERSONS,
    COL_THEMES,
    COL_TONE,
    COL_URL,
    LAST_UPDATE,
    ingest_gdelt_latest,
    is_nigeria_relevant,
    parse_gkg_line,
)
from app.curation.google_news import (
    ingest_google_news_beats,
    parse_google_news_rss,
    strip_publisher_suffix,
)
from app.curation.wikidata_officials import parse_wikidata_entity, upsert_wikidata_official
from app.models import (
    CuratedItem,
    EducationRecord,
    GkgArticle,
    Institution,
    OfficeMove,
    Official,
    OfficialRelation,
    Position,
    Source,
    SourceType,
)


def _sample_google_news_rss(items: list[tuple[str, str, str, str]]) -> bytes:
    xml_items = []
    for title, link, pub_url, pub_name in items:
        xml_items.append(
            f"""
            <item>
              <title>{title}</title>
              <link>{link}</link>
              <pubDate>Thu, 17 Dec 2026 09:00:00 GMT</pubDate>
              <description>&lt;p&gt;Governance update in Abuja.&lt;/p&gt;</description>
              <source url="{pub_url}">{pub_name}</source>
            </item>
            """
        )
    return f'<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel>{"".join(xml_items)}</channel></rss>'.encode()


def test_google_news_parsing_and_72h_dedup(session: Session):
    assert (
        strip_publisher_suffix(
            "President Tinubu appoints new minister - Premium Times Nigeria",
            "Premium Times Nigeria",
        )
        == "President Tinubu appoints new minister"
    )
    assert (
        strip_publisher_suffix("Senate confirms judicial nominees in Abuja - TheCable")
        == "Senate confirms judicial nominees in Abuja"
    )

    rss_xml = _sample_google_news_rss(
        [
            (
                "Senate confirms new EFCC chair - Premium Times Nigeria",
                "https://news.google.com/rss/articles/CBMi111",
                "https://www.premiumtimesng.com",
                "Premium Times Nigeria",
            ),
            (
                "Lagos assembly passes local government autonomy bill - TheCable",
                "https://news.google.com/rss/articles/CBMi222",
                "https://www.thecable.ng",
                "TheCable",
            ),
        ]
    )
    parsed = parse_google_news_rss(rss_xml)
    assert len(parsed) == 2
    assert parsed[0]["title"] == "Senate confirms new EFCC chair"
    assert parsed[0]["publisher_domain"] == "premiumtimesng.com"
    assert parsed[1]["publisher_domain"] == "thecable.ng"

    # Cross-source / 72h dedup: second feed repeats exact same headline + domain with a new Google wrapper URL
    repeat_xml = _sample_google_news_rss(
        [
            (
                "Senate confirms new EFCC chair - Premium Times Nigeria",
                "https://news.google.com/rss/articles/CBMi999",
                "https://www.premiumtimesng.com",
                "Premium Times Nigeria",
            )
        ]
    )
    call_count = 0

    def fake_fetcher(_url: str) -> bytes:
        nonlocal call_count
        call_count += 1
        return rss_xml if call_count == 1 else repeat_xml

    summary = ingest_google_news_beats(session, fetcher=fake_fetcher, max_feeds=2, delay_seconds=0.0)
    assert summary["status"] == "ok"
    assert summary["feeds"] == 2
    assert summary["fetched"] == 3
    assert summary["stored"] == 2

    stored_items = list(session.exec(select(CuratedItem)))
    assert len(stored_items) == 2


def _make_gkg_line(
    *,
    record_id: str,
    stamp: str,
    domain: str,
    url: str,
    locations: str,
    persons: str = "",
    orgs: str = "",
    title: str = "Nigerian governance update",
) -> str:
    cells = [""] * (COL_EXTRAS + 1)
    cells[COL_ID] = record_id
    cells[COL_DATE] = stamp
    cells[COL_DOMAIN] = domain
    cells[COL_URL] = url
    cells[COL_THEMES] = "GOV_LOCALGOV,10;WB_696_PUBLIC_SECTOR_MANAGEMENT,20"
    cells[COL_LOCATIONS] = locations
    cells[COL_PERSONS] = persons
    cells[COL_ORGANIZATIONS] = orgs
    cells[COL_TONE] = "-1.2,1.0,2.2,3.2,10.0,0.0,250"
    cells[COL_EXTRAS] = f"<PAGE_TITLE>{title}</PAGE_TITLE>"
    return "\t".join(cells)


def test_gdelt_gkg_filtering_and_ingest_idempotency(session: Session):
    # Pure passing mention (1 NI among 4 total, foreign domain, no tracked entity) -> rejected
    assert not is_nigeria_relevant(
        "bbc.co.uk",
        "1#London#UK#0#0;1#Washington#US#0#0;1#Paris#FR#0#0;1#Abuja#NI#0#0",
        ["John Smith"],
        ["World Bank"],
        set(),
    )
    # Heavy NI mentions (>=3 and >=40%) -> accepted
    assert is_nigeria_relevant(
        "reuters.com",
        "1#Abuja#NI#0#0;1#Lagos#NI#0#0;1#Kano#NI#0#0;1#London#UK#0#0",
        [],
        [],
        set(),
    )
    # .ng domain -> accepted
    assert is_nigeria_relevant("thecable.ng", "", [], [], set())

    now = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)
    stamp = "20261217114500"
    ng_line = _make_gkg_line(
        record_id="20261217114500-1",
        stamp=stamp,
        domain="reuters.com",
        url="https://www.reuters.com/world/africa/nigeria-judiciary-reform-2026",
        locations="1#Abuja#NI#0#0;1#Lagos#NI#0#0;1#Ikeja#NI#0#0",
        persons="Kudirat Kekere Ekun,12",
        orgs="Supreme Court of Nigeria,18",
        title="Nigeria Supreme Court backs judicial autonomy",
    )
    passing_line = _make_gkg_line(
        record_id="20261217114500-2",
        stamp=stamp,
        domain="nytimes.com",
        url="https://www.nytimes.com/2026/12/17/world/global-summit.html",
        locations="1#New York#US#0#0;1#Tokyo#JA#0#0;1#Berlin#GM#0#0;1#Abuja#NI#0#0",
        title="Global climate summit concludes",
    )

    assert parse_gkg_line(ng_line, set(), now=now) is not None
    assert parse_gkg_line(passing_line, set(), now=now) is None

    zip_buf = io.BytesIO()
    with zipfile.ZipFile(zip_buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(f"{stamp}.gkg.csv", f"{ng_line}\n{passing_line}\n")
    zip_bytes = zip_buf.getvalue()

    def fake_fetch(url: str, _max_bytes: int) -> bytes | None:
        if url == LAST_UPDATE:
            return f"12345 abc http://data.gdeltproject.org/gdeltv2/{stamp}.gkg.csv.zip\n".encode()
        if url.endswith(f"{stamp}.gkg.csv.zip"):
            return zip_bytes
        return None

    res1 = ingest_gdelt_latest(session, fetcher=fake_fetch, now=now)
    assert res1["status"] == "ok"
    assert res1["rows"] == 2
    assert res1["kept"] == 1
    assert res1["stored"] == 1

    res2 = ingest_gdelt_latest(session, fetcher=fake_fetch, now=now)
    assert res2["status"] == "already_processed"
    assert len(list(session.exec(select(GkgArticle)))) == 1


def _snak_time(iso_str: str) -> dict:
    return {"snaktype": "value", "datavalue": {"value": {"time": iso_str}}}


def _snak_entity(qid: str, label: str) -> dict:
    return {"snaktype": "value", "datavalue": {"value": {"id": qid, "label": label}}}


def test_wikidata_entity_parse_and_upsert(session: Session):
    # Pre-seed relative for P26 spouse link
    spouse = Official(
        slug="remi-tinubu",
        name="Oluremi Tinubu",
        normalized_name="oluremi tinubu",
        wikidata_qid="Q7088800",
    )
    session.add(spouse)
    session.commit()

    living_entity = {
        "id": "Q331144",
        "labels": {"en": {"value": "Bola Tinubu"}},
        "sitelinks": {"enwiki": {"title": "Bola Tinubu"}},
        "claims": {
            "P569": [{"mainsnak": _snak_time("+1952-03-29T00:00:00Z")}],
            "P19": [{"mainsnak": _snak_entity("Q8673", "Lagos")}],
            "P102": [{"mainsnak": _snak_entity("Q160000", "All Progressives Congress")}],
            "P39": [
                {
                    "id": "Q331144$pos1",
                    "mainsnak": _snak_entity("Q500282", "President of Nigeria"),
                    "qualifiers": {"P580": [_snak_time("+2023-05-29T00:00:00Z")]},
                }
            ],
            "P69": [
                {
                    "id": "Q331144$edu1",
                    "mainsnak": _snak_entity("Q1048554", "Chicago State University"),
                    "qualifiers": {
                        "P580": [_snak_time("+1977-01-01T00:00:00Z")],
                        "P582": [_snak_time("+1979-01-01T00:00:00Z")],
                        "P512": [_snak_entity("Q163727", "Bachelor of Science")],
                    },
                }
            ],
            "P26": [{"mainsnak": _snak_entity("Q7088800", "Oluremi Tinubu")}],
            "P40": [{"mainsnak": _snak_entity("Q999001", "Seyi Tinubu")}],
        },
    }

    parsed = parse_wikidata_entity(living_entity)
    assert parsed["qid"] == "Q331144"
    assert parsed["birth_year"] == 1952
    assert parsed["death_year"] is None
    assert parsed["birth_place"] == "Lagos"
    assert len(parsed["positions"]) == 1
    assert parsed["positions"][0]["ended_on"] is None
    assert len(parsed["educations"]) == 1
    assert parsed["educations"][0]["degree"] == "Bachelor of Science"
    assert len(parsed["family_links"]) == 2

    official = upsert_wikidata_official(session, parsed)
    session.commit()

    pos = session.exec(select(Position).where(Position.official_id == official.id)).one()
    assert pos.temporal_status == "unknown"
    assert pos.temporal_basis == "knowledge_graph_only"

    edu = session.exec(select(EducationRecord).where(EducationRecord.official_id == official.id)).one()
    assert edu.start_year == 1977
    assert edu.end_year == 1979

    fam_rel = session.exec(
        select(OfficialRelation).where(OfficialRelation.relation == "family_of")
    ).one()
    assert fam_rel.status == "shown"

    # Deceased Wikidata entity -> open P39 position marked historical/deceased
    dead_entity = {
        "id": "Q57429",
        "labels": {"en": {"value": "Umaru Musa Yar'Adua"}},
        "claims": {
            "P569": [{"mainsnak": _snak_time("+1951-08-16T00:00:00Z")}],
            "P570": [{"mainsnak": _snak_time("+2010-05-05T00:00:00Z")}],
            "P39": [{"mainsnak": _snak_entity("Q500282", "President of Nigeria")}],
        },
    }
    dead_parsed = parse_wikidata_entity(dead_entity)
    dead_official = upsert_wikidata_official(session, dead_parsed)
    session.commit()
    dead_pos = session.exec(select(Position).where(Position.official_id == dead_official.id)).one()
    assert dead_pos.temporal_status == "historical"
    assert dead_pos.temporal_basis == "deceased"


def test_career_news_deterministic_extraction_and_processing(seeded_session: Session):
    m1 = extract_move_deterministic("President appoints Olufemi Olatunji as Minister of Justice")
    assert m1 is not None
    assert m1["person_name"] == "Olufemi Olatunji"
    assert m1["move_kind"] == "appointment"

    m2 = extract_move_deterministic("Senate confirms Justice Kudirat Kekere-Ekun as Chief Justice of Nigeria")
    assert m2 is not None
    assert m2["person_name"] == "Justice Kudirat Kekere-Ekun"
    assert m2["move_kind"] == "confirmation"
    assert m2["branch"] == "judicial"

    m3 = extract_move_deterministic("Akeem Dauda elected Chairman of Ikeja Local Government")
    assert m3 is not None
    assert m3["person_name"] == "Akeem Dauda"
    assert m3["move_kind"] == "election"
    assert m3["branch"] == "local_government"
    assert m3["institution_hint"] == "Ikeja Local Government"

    m4 = extract_move_deterministic("Justice Musa Dattijo retires from Supreme Court of Nigeria")
    assert m4 is not None
    assert m4["person_name"] == "Justice Musa Dattijo"
    assert m4["move_kind"] == "retirement"
    assert m4["branch"] == "judicial"

    text = "Senate confirms Justice Kudirat Kekere-Ekun as Chief Justice of Nigeria at Supreme Court of Nigeria"
    assert validate_verbatim_move(
        "Justice Kudirat Kekere-Ekun",
        "Chief Justice of Nigeria",
        "Supreme Court of Nigeria",
        text,
    )
    assert not validate_verbatim_move(
        "Hallucinated Politician",
        "Chief Justice of Nigeria",
        "Supreme Court of Nigeria",
        text,
    )

    # process_curated_moves creates OfficeMove rows (auto-approved when verified + verbatim)
    kekere = Official(
        slug="kudirat-kekere-ekun",
        name="Kudirat Kekere-Ekun",
        normalized_name="kudirat kekere-ekun",
        publication_status="verified",
    )
    seeded_session.add(kekere)
    src = seeded_session.exec(select(Source)).first()
    assert src is not None
    seeded_session.flush()

    item = CuratedItem(
        source_id=src.id,
        title="Senate confirms Justice Kudirat Kekere-Ekun as Chief Justice of Nigeria",
        url="https://www.premiumtimesng.com/news/kekere-ekun-confirmed",
        publisher_domain="premiumtimesng.com",
        summary="The Senate confirmed Justice Kudirat Kekere-Ekun to lead the Supreme Court of Nigeria.",
        published_at=datetime(2026, 12, 10, 10, 0, tzinfo=UTC),
        country_code="NG",
        category="judiciary",
    )
    seeded_session.add(item)
    seeded_session.commit()

    res = process_curated_moves(seeded_session, items=[item])
    assert res["extracted"] == 1
    assert res["auto_approved"] == 1

    moves = list(seeded_session.exec(select(OfficeMove)))
    assert len(moves) == 1
    assert moves[0].status == "approved"
    assert moves[0].resulting_position_id is not None

    supreme = seeded_session.exec(
        select(Institution).where(Institution.slug == "supreme-court-of-nigeria")
    ).one()
    assert moves[0].to_institution_id == supreme.id
    assert src.source_type in {t.value for t in SourceType}
