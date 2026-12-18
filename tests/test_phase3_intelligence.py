"""Phase 3 tests: civic activities, story-deduplicated velocity, weekly changes, and citation-grounded Q&A."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

from fastapi.testclient import TestClient
from sqlmodel import Session, select

from app.analytics.intelligence import ask_gov_insights, weekly_governance_changes
from app.analytics.velocity import trending_officials
from app.curation.civic_activities import extract_civic_activities_from_items
from app.models import (
    ActivityEvent,
    AdminRegion,
    CuratedItem,
    CuratedItemOfficial,
    GkgArticle,
    GkgArticleOfficial,
    Institution,
    OfficeMove,
    OfficeSeat,
    Official,
    Position,
    Source,
    utcnow,
)


def _assert_light_theme(html: str) -> None:
    assert "bg-slate-50" in html
    assert "bg-slate-950" not in html
    assert "bg-gray-900" not in html
    assert "bg-zinc-950" not in html
    assert "dark:" not in html


def test_extract_civic_activities_roles_safeguards_and_idempotency(seeded_session: Session) -> None:
    source = seeded_session.exec(select(Source).where(Source.slug == "premium-times-ng")).one()
    senate = seeded_session.exec(select(Institution).where(Institution.slug == "senate-of-nigeria")).one()
    supreme = seeded_session.exec(select(Institution).where(Institution.slug == "supreme-court-of-nigeria")).one()
    power_min = seeded_session.exec(select(Institution).where(Institution.slug == "federal-ministry-of-power")).one()

    lawmaker = Official(
        slug="emeka-nwosu",
        name="Emeka Nwosu",
        normalized_name="emeka nwosu",
        honorifics="Senator",
        publication_status="verified",
        active=True,
    )
    judge = Official(
        slug="amina-bello",
        name="Amina Bello",
        normalized_name="amina bello",
        honorifics="Hon. Justice",
        publication_status="verified",
        active=True,
    )
    minister = Official(
        slug="tunde-balogun",
        name="Tunde Balogun",
        normalized_name="tunde balogun",
        publication_status="verified",
        active=True,
    )
    pending_official = Official(
        slug="pending-official",
        name="Pending Official",
        normalized_name="pending official",
        publication_status="pending",
        active=True,
    )
    seeded_session.add_all([lawmaker, judge, minister, pending_official])
    seeded_session.flush()

    seeded_session.add_all(
        [
            Position(
                official_id=lawmaker.id,
                institution_id=senate.id,
                title="Senator",
                branch="legislative",
                temporal_status="current",
                temporal_basis="source",
                source_name="National Assembly",
            ),
            Position(
                official_id=judge.id,
                institution_id=supreme.id,
                title="Justice of the Supreme Court",
                branch="judicial",
                temporal_status="current",
                temporal_basis="source",
                source_name="NJC",
            ),
            Position(
                official_id=minister.id,
                institution_id=power_min.id,
                title="Minister of Power",
                branch="executive",
                temporal_status="current",
                temporal_basis="source",
                source_name="State House",
            ),
        ]
    )

    now = utcnow()
    bill_item = CuratedItem(
        source_id=source.id,
        title="Electricity Sector Reform Bill sponsored by Senator Emeka Nwosu",
        url="https://example.ng/news/electricity-bill-1",
        publisher_domain="premiumtimesng.com",
        summary="The bill passed second reading in the Senate.",
        published_at=now - timedelta(hours=6),
        fetched_at=now - timedelta(hours=5),
    )
    ruling_item = CuratedItem(
        source_id=source.id,
        title="Supreme Court delivered judgment on federation revenue appeal",
        url="https://example.ng/news/supreme-ruling-1",
        publisher_domain="premiumtimesng.com",
        summary="Justice Amina Bello delivered the lead judgment upholding the appeal.",
        published_at=now - timedelta(hours=5),
        fetched_at=now - timedelta(hours=4),
    )
    probe_item = CuratedItem(
        source_id=source.id,
        title="EFCC probes former official over alleged contract diversion",
        url="https://example.ng/news/efcc-probe-1",
        publisher_domain="premiumtimesng.com",
        summary="Investigators invited Tunde Balogun over alleged procurement breaches.",
        published_at=now - timedelta(hours=4),
        fetched_at=now - timedelta(hours=3),
    )
    tribunal_item = CuratedItem(
        source_id=source.id,
        title="Election petition tribunal upholds governorship victory",
        url="https://example.ng/news/tribunal-1",
        publisher_domain="premiumtimesng.com",
        summary="The election tribunal affirmed the declaration of results.",
        published_at=now - timedelta(hours=3),
        fetched_at=now - timedelta(hours=2),
    )
    pending_item = CuratedItem(
        source_id=source.id,
        title="Election petition tribunal dismisses case against Pending Official",
        url="https://example.ng/news/pending-tribunal-1",
        publisher_domain="premiumtimesng.com",
        summary="Should never be ingested because official is unverified.",
        published_at=now - timedelta(hours=2),
        fetched_at=now - timedelta(hours=1),
    )
    seeded_session.add_all([bill_item, ruling_item, probe_item, tribunal_item, pending_item])
    seeded_session.flush()

    seeded_session.add_all(
        [
            CuratedItemOfficial(item_id=bill_item.id, official_id=lawmaker.id),
            CuratedItemOfficial(item_id=ruling_item.id, official_id=judge.id),
            CuratedItemOfficial(item_id=probe_item.id, official_id=minister.id),
            CuratedItemOfficial(item_id=tribunal_item.id, official_id=minister.id),
            CuratedItemOfficial(item_id=pending_item.id, official_id=pending_official.id),
        ]
    )
    seeded_session.commit()

    first_run = extract_civic_activities_from_items(seeded_session)
    assert first_run["created"] == 4
    assert first_run["skipped_duplicate"] == 0
    assert first_run["by_kind"] == {"bill": 1, "ruling": 1, "probe": 1, "tribunal": 1}
    assert first_run["by_role"]["sponsor"] == 1
    assert first_run["by_role"]["presiding_judge"] == 1

    events = list(seeded_session.exec(select(ActivityEvent)))
    assert len(events) == 4
    assert all(ev.official_id != pending_official.id for ev in events)

    by_kind = {ev.kind: ev for ev in events}
    assert "[Role: sponsor]" in (by_kind["bill"].summary or "")
    assert "[Role: presiding_judge]" in (by_kind["ruling"].summary or "")
    assert by_kind["probe"].status == "allegation"
    assert by_kind["probe"].status not in ("convicted", "concluded")
    assert "[Role: " in (by_kind["probe"].summary or "")
    assert "[Role: " in (by_kind["tribunal"].summary or "")

    second_run = extract_civic_activities_from_items(seeded_session)
    assert second_run["created"] == 0
    assert second_run["skipped_duplicate"] == 4
    assert len(list(seeded_session.exec(select(ActivityEvent)))) == 4


def test_velocity_story_deduplication_and_baseline_acceleration(seeded_session: Session) -> None:
    channels = seeded_session.exec(select(Source).where(Source.slug == "channels-tv-ng")).one()
    punch = seeded_session.exec(select(Source).where(Source.slug == "punch-ng")).one()
    premium = seeded_session.exec(select(Source).where(Source.slug == "premium-times-ng")).one()

    official_a = Official(
        slug="official-alpha",
        name="Alpha Adeyemi",
        normalized_name="alpha adeyemi",
        publication_status="verified",
        active=True,
    )
    official_b = Official(
        slug="official-beta",
        name="Beta Okafor",
        normalized_name="beta okafor",
        publication_status="verified",
        active=True,
    )
    seeded_session.add_all([official_a, official_b])
    seeded_session.flush()

    ref_now = datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc)

    # Official A: 3 syndicated copies of the SAME headline within 7d + 1 baseline story 14d ago.
    syn1 = CuratedItem(
        source_id=channels.id,
        title="President signs Electricity Bill - Channels TV",
        url="https://www.channelstv.com/2026/06/15/electricity-bill/",
        publisher_domain="channelstv.com",
        published_at=ref_now - timedelta(hours=8),
        fetched_at=ref_now - timedelta(hours=8),
        sentiment_score=0.4,
        sentiment_label="positive",
    )
    syn2 = CuratedItem(
        source_id=punch.id,
        title="President signs Electricity Bill | Punch",
        url="https://punchng.com/president-signs-electricity-bill/",
        publisher_domain="punchng.com",
        published_at=ref_now - timedelta(days=1),
        fetched_at=ref_now - timedelta(days=1),
        sentiment_score=0.2,
        sentiment_label="positive",
    )
    syn3_gkg = GkgArticle(
        gkg_record_id="gkg-20260614-001",
        published_at=ref_now - timedelta(days=2),
        domain="gdeltproject.org",
        url="https://news.gdeltproject.org/electricity-bill-updated",
        title="President signs Electricity Bill [Updated]",
        tone=3.0,
        nigeria_mentions=4,
        fetched_at=ref_now - timedelta(days=2),
    )
    baseline_item = CuratedItem(
        source_id=premium.id,
        title="Alpha Adeyemi inspects Lagos transmission substation",
        url="https://www.premiumtimesng.com/news/lagos-substation-14d",
        publisher_domain="premiumtimesng.com",
        published_at=ref_now - timedelta(days=14),
        fetched_at=ref_now - timedelta(days=14),
        sentiment_score=0.1,
        sentiment_label="positive",
    )

    # Official B: 2 distinct stories within 7d (fewer raw mentions than A, more unique stories).
    beta_story_1 = CuratedItem(
        source_id=premium.id,
        title="Beta Okafor presents national primary healthcare blueprint",
        url="https://www.premiumtimesng.com/news/beta-healthcare-blueprint",
        publisher_domain="premiumtimesng.com",
        published_at=ref_now - timedelta(hours=6),
        fetched_at=ref_now - timedelta(hours=6),
        sentiment_score=0.5,
        sentiment_label="positive",
    )
    beta_story_2 = CuratedItem(
        source_id=punch.id,
        title="Beta Okafor convenes state commissioners on immunization",
        url="https://punchng.com/beta-immunization-meeting/",
        publisher_domain="punchng.com",
        published_at=ref_now - timedelta(days=3),
        fetched_at=ref_now - timedelta(days=3),
        sentiment_score=0.3,
        sentiment_label="positive",
    )
    seeded_session.add_all([syn1, syn2, syn3_gkg, baseline_item, beta_story_1, beta_story_2])
    seeded_session.flush()

    seeded_session.add_all(
        [
            CuratedItemOfficial(item_id=syn1.id, official_id=official_a.id),
            CuratedItemOfficial(item_id=syn2.id, official_id=official_a.id),
            GkgArticleOfficial(article_id=syn3_gkg.id, official_id=official_a.id),
            CuratedItemOfficial(item_id=baseline_item.id, official_id=official_a.id),
            CuratedItemOfficial(item_id=beta_story_1.id, official_id=official_b.id),
            CuratedItemOfficial(item_id=beta_story_2.id, official_id=official_b.id),
        ]
    )
    seeded_session.commit()

    results = trending_officials(seeded_session, days=7, limit=10, now=ref_now)
    assert len(results) == 2

    # Official B (2 unique stories) ranks ahead of Official A (1 unique story, 3 syndicated mentions).
    assert results[0]["official"]["slug"] == "official-beta"
    assert results[1]["official"]["slug"] == "official-alpha"

    row_b, row_a = results[0], results[1]
    for row in results:
        for required_key in ("official", "mentions_7d", "mentions_24h", "avg_sentiment", "label"):
            assert required_key in row

    assert row_b["unique_stories_7d"] == 2
    assert row_b["mentions_7d"] == 2

    assert row_a["mentions_7d"] == 3
    assert row_a["unique_stories_7d"] == 1
    assert row_a["independent_publishers_7d"] >= 2
    assert row_a["baseline_weekly_avg"] > 0
    assert isinstance(row_a["velocity_ratio"], float)
    assert row_a["velocity_ratio"] > 0
    assert len(row_a["drivers"]) == 1


def test_weekly_governance_changes_and_limitations(seeded_session: Session) -> None:
    now = utcnow()
    supreme = seeded_session.exec(select(Institution).where(Institution.slug == "supreme-court-of-nigeria")).one()
    power_min = seeded_session.exec(select(Institution).where(Institution.slug == "federal-ministry-of-power")).one()

    minister = Official(
        slug="solomon-danladi",
        name="Solomon Danladi",
        normalized_name="solomon danladi",
        publication_status="verified",
        active=True,
    )
    retired_judge = Official(
        slug="justice-haruna-ibrahim",
        name="Haruna Ibrahim",
        normalized_name="haruna ibrahim",
        honorifics="Hon. Justice",
        birth_year=1950,
        publication_status="verified",
        active=True,
    )
    seeded_session.add_all([minister, retired_judge])
    seeded_session.flush()

    # Stale position (>90d) on verified minister + current position on old Supreme Court judge
    stale_pos = Position(
        official_id=minister.id,
        institution_id=power_min.id,
        title="Minister of Power",
        branch="executive",
        temporal_status="current",
        temporal_basis="source",
        source_name="Federal Gazette",
        source_url="https://example.ng/gazette/power",
        last_confirmed_at=now - timedelta(days=120),
    )
    judge_pos = Position(
        official_id=retired_judge.id,
        institution_id=supreme.id,
        title="Justice of the Supreme Court",
        branch="judicial",
        temporal_status="current",
        temporal_basis="source",
        source_name="NJC",
        source_url="https://njc.gov.ng/justices/haruna",
        last_confirmed_at=now - timedelta(days=5),
    )
    seeded_session.add_all([stale_pos, judge_pos])

    # Approved move within 7 days + pending move
    approved_move = OfficeMove(
        official_id=minister.id,
        to_institution_id=power_min.id,
        to_title="Minister of Power",
        to_branch="executive",
        move_kind="appointment",
        effective_on=(now - timedelta(days=2)).date(),
        source_name="State House Press",
        source_url="https://statehouse.gov.ng/moves/solomon",
        status="approved",
        reviewed_at=now - timedelta(days=1),
        created_at=now - timedelta(days=2),
    )
    pending_move = OfficeMove(
        official_id=minister.id,
        to_institution_id=power_min.id,
        to_title="Chair, Power Sector Taskforce",
        to_branch="executive",
        move_kind="transfer",
        effective_on=now.date(),
        source_name="Daily Trust",
        source_url="https://dailytrust.com/pending-taskforce",
        status="pending",
        created_at=now - timedelta(hours=12),
    )
    seeded_session.add_all([approved_move, pending_move])

    # Recent activity event within 7 days
    activity = ActivityEvent(
        official_id=minister.id,
        institution_id=power_min.id,
        kind="bill",
        status="passed",
        title="Grid Modernization Implementation Directive",
        summary="[Role: commentator] Presented to the Senate power committee.",
        event_date=(now - timedelta(days=1)).date(),
        source_name="Premium Times Nigeria",
        source_url="https://www.premiumtimesng.com/grid-directive",
        created_at=now - timedelta(days=1),
    )
    seeded_session.add(activity)

    # Ensure at least one unverified OfficeSeat exists
    unverified_seat = OfficeSeat(
        slug="unverified-test-commissioner-seat",
        title="Test Commissioner Seat",
        institution_id=power_min.id,
        branch="executive",
        occupancy_status="incumbent_unknown",
    )
    seeded_session.add(unverified_seat)
    seeded_session.commit()

    digest = weekly_governance_changes(seeded_session, days=7, now=now)
    what_changed = digest["what_changed"]
    attention = digest["requires_attention"]

    assert any(m["official_slug"] == "solomon-danladi" for m in what_changed["recent_appointments_and_moves"])
    assert any(a["title"] == "Grid Modernization Implementation Directive" for a in what_changed["recent_civic_activities"])

    assert attention["pending_moves_count"] >= 1
    assert any(pm["to_title"] == "Chair, Power Sector Taskforce" for pm in attention["pending_moves"])
    assert any(alert["official_slug"] == "justice-haruna-ibrahim" for alert in attention["judicial_retirement_alerts"])
    assert attention["stale_positions_count"] >= 1
    assert attention["unverified_seats_count"] >= 1

    assert len(digest["limitations"]) >= 1
    assert len(digest["citations"]) >= 1


def test_ask_gov_insights_intents_and_verified_only(seeded_session: Session) -> None:
    lagos = seeded_session.exec(select(AdminRegion).where(AdminRegion.slug == "lagos", AdminRegion.kind == "state")).one()
    ikeja = seeded_session.exec(
        select(AdminRegion).where(AdminRegion.slug == "lagos-ikeja", AdminRegion.kind == "lga")
    ).one()
    senate = seeded_session.exec(select(Institution).where(Institution.slug == "senate-of-nigeria")).one()
    supreme = seeded_session.exec(select(Institution).where(Institution.slug == "supreme-court-of-nigeria")).one()
    fec = seeded_session.exec(select(Institution).where(Institution.slug == "federal-executive-council")).one()

    lagos_gov_inst = seeded_session.exec(
        select(Institution).where(Institution.slug == "lagos-state-government")
    ).first()
    if lagos_gov_inst is None:
        lagos_gov_inst = Institution(
            slug="lagos-state-government",
            name="Lagos State Government",
            normalized_name="lagos state government",
            kind="state_government",
            region_id=lagos.id,
            website="https://lagosstate.gov.ng",
        )
        seeded_session.add(lagos_gov_inst)
        seeded_session.flush()

    ikeja_council = seeded_session.exec(
        select(Institution).where(Institution.kind == "local_government", Institution.region_id == ikeja.id)
    ).first()
    if ikeja_council is None:
        ikeja_council = Institution(
            slug="ikeja-local-government-council",
            name="Ikeja Local Government Council",
            normalized_name="ikeja local government council",
            kind="local_government",
            region_id=ikeja.id,
        )
        seeded_session.add(ikeja_council)
        seeded_session.flush()

    gov_seat = seeded_session.exec(
        select(OfficeSeat).where(OfficeSeat.slug == "governor-of-lagos-state")
    ).first()
    if gov_seat is None:
        gov_seat = OfficeSeat(
            slug="governor-of-lagos-state",
            title="Governor of Lagos State",
            institution_id=lagos_gov_inst.id,
            region_id=lagos.id,
            branch="executive",
            mandate_kind="elected",
            occupancy_status="occupied_verified",
        )
        seeded_session.add(gov_seat)
    else:
        gov_seat.occupancy_status = "occupied_verified"
        seeded_session.add(gov_seat)

    ikeja_seat = seeded_session.exec(
        select(OfficeSeat).where(OfficeSeat.slug == "chairman-lagos-ikeja")
    ).first()
    if ikeja_seat is None:
        ikeja_seat = OfficeSeat(
            slug="chairman-lagos-ikeja",
            title="Chairman, Ikeja LGA",
            institution_id=ikeja_council.id,
            region_id=ikeja.id,
            branch="local_government",
            mandate_kind="elected",
            occupancy_status="confirmed_vacant",
        )
        seeded_session.add(ikeja_seat)
    else:
        ikeja_seat.occupancy_status = "confirmed_vacant"
        seeded_session.add(ikeja_seat)
    seeded_session.flush()

    sanwo = Official(
        slug="babajide-sanwo-olu",
        name="Babajide Sanwo-Olu",
        normalized_name="babajide sanwo olu",
        state_region_id=lagos.id,
        publication_status="verified",
        active=True,
    )
    tinubu = Official(
        slug="bola-tinubu",
        name="Bola Tinubu",
        normalized_name="bola tinubu",
        state_region_id=lagos.id,
        publication_status="verified",
        active=True,
    )
    lga_chair = Official(
        slug="mojeed-balogun",
        name="Mojeed Balogun",
        normalized_name="mojeed balogun",
        state_region_id=lagos.id,
        lga_region_id=ikeja.id,
        publication_status="verified",
        active=True,
    )
    amina = Official(
        slug="amina-mohammed",
        name="Amina Mohammed",
        normalized_name="amina mohammed",
        summary="Former Minister of Environment and Deputy Secretary-General.",
        publication_status="verified",
        active=True,
    )
    pending_off = Official(
        slug="hidden-pending-governor",
        name="Hidden Pending Official",
        normalized_name="hidden pending official",
        state_region_id=lagos.id,
        publication_status="pending",
        active=True,
    )
    inactive_off = Official(
        slug="hidden-inactive-governor",
        name="Hidden Inactive Official",
        normalized_name="hidden inactive official",
        state_region_id=lagos.id,
        publication_status="verified",
        active=False,
    )
    seeded_session.add_all([sanwo, tinubu, lga_chair, amina, pending_off, inactive_off])
    seeded_session.flush()

    seeded_session.add_all(
        [
            Position(
                official_id=tinubu.id,
                institution_id=senate.id,
                title="Senator (Lagos West)",
                branch="legislative",
                started_on=date(1992, 12, 5),
                ended_on=date(1993, 11, 17),
                temporal_status="former",
                temporal_basis="end_date",
                source_name="National Assembly Archives",
                source_url="https://nass.gov.ng/archives/tinubu",
            ),
            Position(
                official_id=tinubu.id,
                institution_id=lagos_gov_inst.id,
                seat_id=gov_seat.id,
                seat_slug=gov_seat.slug,
                title="Governor of Lagos State",
                branch="executive",
                started_on=date(1999, 5, 29),
                ended_on=date(2007, 5, 29),
                temporal_status="former",
                temporal_basis="end_date",
                source_name="Lagos State Gazette",
                source_url="https://lagosstate.gov.ng/past-governors",
            ),
            Position(
                official_id=sanwo.id,
                institution_id=lagos_gov_inst.id,
                seat_id=gov_seat.id,
                seat_slug=gov_seat.slug,
                title="Governor of Lagos State",
                branch="executive",
                started_on=date(2019, 5, 29),
                temporal_status="current",
                temporal_basis="source",
                source_name="INEC Nigeria",
                source_url="https://inecnigeria.org/lagos-governor",
            ),
            Position(
                official_id=amina.id,
                institution_id=fec.id,
                title="Minister of Environment",
                branch="executive",
                started_on=date(2015, 11, 11),
                ended_on=date(2017, 2, 24),
                temporal_status="former",
                temporal_basis="end_date",
                source_name="State House Archive",
                source_url="https://statehouse.gov.ng/amina-mohammed",
            ),
            Position(
                official_id=pending_off.id,
                institution_id=lagos_gov_inst.id,
                seat_id=gov_seat.id,
                seat_slug=gov_seat.slug,
                title="Governor of Lagos State",
                branch="executive",
                started_on=date(2024, 1, 1),
                temporal_status="current",
                temporal_basis="source",
                source_name="Unverified Rumour",
            ),
            Position(
                official_id=pending_off.id,
                institution_id=senate.id,
                title="Senator",
                branch="legislative",
                temporal_status="former",
                temporal_basis="source",
                source_name="Unverified Rumour",
            ),
            Position(
                official_id=inactive_off.id,
                institution_id=lagos_gov_inst.id,
                seat_id=gov_seat.id,
                seat_slug=gov_seat.slug,
                title="Governor of Lagos State",
                branch="executive",
                started_on=date(2015, 5, 29),
                ended_on=date(2019, 5, 29),
                temporal_status="former",
                temporal_basis="end_date",
                source_name="Archived Record",
            ),
        ]
    )

    now = utcnow()
    seeded_session.add(
        OfficeMove(
            official_id=lga_chair.id,
            to_institution_id=ikeja_council.id,
            to_title="Chairman, Ikeja LGA",
            to_seat_slug=ikeja_seat.slug,
            to_branch="local_government",
            move_kind="election",
            effective_on=date(2025, 7, 25),
            source_name="LASIEC Gazette",
            source_url="https://lasiec.gov.ng/ikeja-chair",
            status="approved",
            reviewed_at=now - timedelta(days=2),
        )
    )

    seeded_session.add_all(
        [
            ActivityEvent(
                official_id=tinubu.id,
                institution_id=senate.id,
                kind="bill",
                status="passed",
                title="Electoral Act Modernization Bill",
                summary="[Role: sponsor] Passed third reading.",
                event_date=date(2026, 6, 10),
                source_name="National Assembly Journal",
                source_url="https://nass.gov.ng/bills/electoral-modernization",
            ),
            ActivityEvent(
                official_id=sanwo.id,
                institution_id=supreme.id,
                kind="ruling",
                status="concluded",
                title="Supreme Court judgment on local government fiscal autonomy",
                summary="[Role: commentator] Landmark constitutional ruling delivered.",
                event_date=date(2026, 6, 11),
                source_name="Supreme Court Law Reports",
                source_url="https://supremecourt.gov.ng/rulings/lga-autonomy",
            ),
            ActivityEvent(
                official_id=pending_off.id,
                institution_id=senate.id,
                kind="bill",
                status="introduced",
                title="Hidden Pending Bill",
                summary="Must never appear.",
                event_date=date(2026, 6, 12),
                source_name="Pending Source",
            ),
            ActivityEvent(
                official_id=inactive_off.id,
                institution_id=supreme.id,
                kind="ruling",
                status="concluded",
                title="Hidden Inactive Ruling",
                summary="Must never appear.",
                event_date=date(2026, 6, 12),
                source_name="Inactive Source",
            ),
        ]
    )
    seeded_session.commit()

    # 1. officeholder_timeline
    timeline_res = ask_gov_insights(seeded_session, "Who has served as Governor of Lagos State?")
    assert timeline_res["intent"] == "officeholder_timeline"
    timeline_titles = " ".join(f["title"] for f in timeline_res["facts"])
    assert "Babajide Sanwo-Olu" in timeline_titles
    assert "Bola Tinubu" in timeline_titles
    assert "Hidden Pending Official" not in timeline_titles
    assert "Hidden Inactive Official" not in timeline_titles
    assert len(timeline_res["citations"]) >= 1

    # 2. cross_institution_overlap
    overlap_res = ask_gov_insights(seeded_session, "Which governors have served in the Senate?")
    assert overlap_res["intent"] == "cross_institution_overlap"
    overlap_titles = [f["title"] for f in overlap_res["facts"]]
    assert "Bola Tinubu" in overlap_titles
    assert "Hidden Pending Official" not in overlap_titles
    assert "Hidden Inactive Official" not in overlap_titles

    # 3. lga_and_seats
    lga_res = ask_gov_insights(seeded_session, "Recent LGA leadership or vacancies")
    assert lga_res["intent"] == "lga_and_seats"
    assert len(lga_res["facts"]) >= 1
    lga_text = " ".join(f"{f['title']} {f['detail']}" for f in lga_res["facts"])
    assert "Mojeed Balogun" in lga_text or "Ikeja" in lga_text

    # 4. civic_activities
    act_res = ask_gov_insights(seeded_session, "Recent bills and court rulings")
    assert act_res["intent"] == "civic_activities"
    act_titles = " ".join(f["title"] for f in act_res["facts"])
    assert "Electoral Act Modernization Bill" in act_titles
    assert "Supreme Court judgment on local government fiscal autonomy" in act_titles
    assert "Hidden Pending Bill" not in act_titles
    assert "Hidden Inactive Ruling" not in act_titles

    # 5. general_lookup
    gen_res = ask_gov_insights(seeded_session, "Amina Mohammed")
    assert gen_res["intent"] == "general_lookup"
    assert any("Amina Mohammed" in f["title"] for f in gen_res["facts"])

    # Direct verified-only guard against pending & inactive officials
    assert ask_gov_insights(seeded_session, "Hidden Pending Official")["facts"] == []
    assert ask_gov_insights(seeded_session, "Hidden Inactive Official")["facts"] == []


def test_phase3_api_and_ask_web_routes(client: TestClient, seeded_session: Session) -> None:
    lagos = seeded_session.exec(select(AdminRegion).where(AdminRegion.slug == "lagos", AdminRegion.kind == "state")).one()
    fec = seeded_session.exec(select(Institution).where(Institution.slug == "federal-executive-council")).one()

    official = Official(
        slug="lagos-governor-test",
        name="Babajide Sanwo-Olu",
        normalized_name="babajide sanwo olu",
        state_region_id=lagos.id,
        publication_status="verified",
        active=True,
    )
    seeded_session.add(official)
    seeded_session.flush()

    now = utcnow()
    seeded_session.add(
        Position(
            official_id=official.id,
            institution_id=fec.id,
            title="Governor of Lagos State",
            branch="executive",
            started_on=date(2019, 5, 29),
            temporal_status="current",
            temporal_basis="source",
            source_name="INEC Nigeria",
            source_url="https://inecnigeria.org/lagos",
            last_confirmed_at=now,
        )
    )
    seeded_session.add(
        OfficeMove(
            official_id=official.id,
            to_institution_id=fec.id,
            to_title="Governor of Lagos State",
            to_branch="executive",
            move_kind="election",
            effective_on=(now - timedelta(days=2)).date(),
            source_name="INEC Gazette",
            source_url="https://inecnigeria.org/gazette/lagos",
            status="approved",
            reviewed_at=now - timedelta(days=1),
            created_at=now - timedelta(days=2),
        )
    )
    seeded_session.commit()

    changes_resp = client.get("/api/v1/intelligence/changes?days=7")
    assert changes_resp.status_code == 200
    changes_json = changes_resp.json()
    for key in ("what_changed", "requires_attention", "limitations", "citations"):
        assert key in changes_json
    assert len(changes_json["limitations"]) >= 1

    ask_api_resp = client.get("/api/v1/ask?q=Governor")
    assert ask_api_resp.status_code == 200
    ask_json = ask_api_resp.json()
    for key in ("query", "intent", "answer", "facts", "citations", "limitations"):
        assert key in ask_json
    assert ask_json["query"] == "Governor"

    ask_page_resp = client.get("/ask")
    assert ask_page_resp.status_code == 200
    _assert_light_theme(ask_page_resp.text)
    assert 'id="ask-query-input"' in ask_page_resp.text
    assert 'name="q"' in ask_page_resp.text
    assert "What Changed This Week" in ask_page_resp.text

    ask_query_resp = client.get("/ask?q=Lagos")
    assert ask_query_resp.status_code == 200
    _assert_light_theme(ask_query_resp.text)
    assert "Babajide Sanwo-Olu" in ask_query_resp.text
    assert "What Changed This Week" in ask_query_resp.text
