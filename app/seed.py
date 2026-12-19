"""Nigeria reference data seeder (6 zones, 36 states + FCT, 774 LGAs, courts, ministries, agencies, schools, sources)."""
from __future__ import annotations

import json
import logging
from pathlib import Path

from sqlmodel import Session, select

from app.database import engine, init_db
from app.models import AdminRegion, Country, Institution, OfficeSeat, Source, SourceType
from app.people.normalize import normalize_name, slugify

log = logging.getLogger("gov_insights.seed")

DATA_PATH = Path(__file__).resolve().parent.parent / "data" / "nigeria_lgas.json"

CORE_INSTITUTIONS: list[dict[str, str]] = [
    # Federal Executive & Legislature
    {"slug": "presidency-of-nigeria", "name": "The Presidency of Nigeria", "kind": "ministry", "website": "https://statehouse.gov.ng"},
    {"slug": "federal-executive-council", "name": "Federal Executive Council (FEC)", "kind": "ministry"},
    {"slug": "senate-of-nigeria", "name": "Senate of Nigeria", "kind": "legislature", "website": "https://nass.gov.ng"},
    {"slug": "house-of-representatives-nigeria", "name": "House of Representatives of Nigeria", "kind": "legislature", "website": "https://nass.gov.ng"},
    # Key Federal Ministries
    {"slug": "federal-ministry-of-justice", "name": "Federal Ministry of Justice", "kind": "ministry"},
    {"slug": "federal-ministry-of-finance", "name": "Federal Ministry of Finance", "kind": "ministry"},
    {"slug": "federal-ministry-of-foreign-affairs", "name": "Federal Ministry of Foreign Affairs", "kind": "ministry"},
    {"slug": "federal-ministry-of-works", "name": "Federal Ministry of Works", "kind": "ministry"},
    {"slug": "federal-ministry-of-power", "name": "Federal Ministry of Power", "kind": "ministry"},
    {"slug": "federal-ministry-of-education", "name": "Federal Ministry of Education", "kind": "ministry"},
    {"slug": "federal-ministry-of-health", "name": "Federal Ministry of Health and Social Welfare", "kind": "ministry"},
    {"slug": "federal-ministry-of-interior", "name": "Federal Ministry of Interior", "kind": "ministry"},
    {"slug": "federal-ministry-of-defence", "name": "Federal Ministry of Defence", "kind": "ministry"},
    {"slug": "federal-ministry-of-fct", "name": "Federal Capital Territory Administration (FCTA)", "kind": "ministry"},
    # Federal Judiciary (Appellate & Federal Courts)
    {"slug": "supreme-court-of-nigeria", "name": "Supreme Court of Nigeria", "kind": "judiciary", "website": "https://supremecourt.gov.ng"},
    {"slug": "court-of-appeal-nigeria", "name": "Court of Appeal of Nigeria", "kind": "judiciary", "website": "https://courtofappeal.gov.ng"},
    {"slug": "federal-high-court-nigeria", "name": "Federal High Court of Nigeria", "kind": "judiciary"},
    {"slug": "national-industrial-court-nigeria", "name": "National Industrial Court of Nigeria", "kind": "judiciary"},
    {"slug": "national-judicial-council", "name": "National Judicial Council (NJC)", "kind": "judiciary", "website": "https://njc.gov.ng"},
    # Major Federal Agencies & Commissions
    {"slug": "central-bank-of-nigeria", "name": "Central Bank of Nigeria (CBN)", "kind": "agency", "website": "https://cbn.gov.ng"},
    {"slug": "efcc-nigeria", "name": "Economic and Financial Crimes Commission (EFCC)", "kind": "agency", "website": "https://efcc.gov.ng"},
    {"slug": "icpc-nigeria", "name": "Independent Corrupt Practices Commission (ICPC)", "kind": "agency"},
    {"slug": "inec-nigeria", "name": "Independent National Electoral Commission (INEC)", "kind": "agency", "website": "https://inecnigeria.org"},
    {"slug": "nnpc-limited", "name": "Nigerian National Petroleum Company (NNPC Limited)", "kind": "agency"},
    {"slug": "firs-nigeria", "name": "Federal Inland Revenue Service (FIRS)", "kind": "agency"},
    {"slug": "ncc-nigeria", "name": "Nigerian Communications Commission (NCC)", "kind": "agency", "website": "https://ncc.gov.ng"},
    {"slug": "nerc-nigeria", "name": "Nigerian Electricity Regulatory Commission (NERC)", "kind": "agency", "website": "https://nerc.gov.ng"},
    {"slug": "bpp-nigeria", "name": "Bureau of Public Procurement (BPP)", "kind": "agency", "website": "https://www.bpp.gov.ng"},
    {"slug": "dmo-nigeria", "name": "Debt Management Office (DMO)", "kind": "agency", "website": "https://www.dmo.gov.ng"},
    {"slug": "sec-nigeria", "name": "Securities and Exchange Commission (SEC)", "kind": "agency", "website": "https://sec.gov.ng"},
    {"slug": "oaugf-nigeria", "name": "Office of the Auditor-General for the Federation", "kind": "agency"},
    {"slug": "world-bank-group", "name": "World Bank", "kind": "dfi", "website": "https://projects.worldbank.org"},
    {"slug": "nigerian-armed-forces", "name": "Nigerian Armed Forces (Defence Headquarters)", "kind": "agency"},
    # Political Parties
    {"slug": "all-progressives-congress", "name": "All Progressives Congress (APC)", "kind": "political_party"},
    {"slug": "peoples-democratic-party", "name": "Peoples Democratic Party (PDP)", "kind": "political_party"},
    {"slug": "labour-party-nigeria", "name": "Labour Party (LP)", "kind": "political_party"},
    {"slug": "new-nigeria-peoples-party", "name": "New Nigeria Peoples Party (NNPP)", "kind": "political_party"},
    {"slug": "all-progressives-grand-alliance", "name": "All Progressives Grand Alliance (APGA)", "kind": "political_party"},
    {"slug": "social-democratic-party-nigeria", "name": "Social Democratic Party (SDP)", "kind": "political_party"},
    # Key Schools, Law School, Universities & Academies
    {"slug": "nigerian-law-school", "name": "Nigerian Law School", "kind": "law_school"},
    {"slug": "university-of-ibadan", "name": "University of Ibadan", "kind": "university"},
    {"slug": "ahmadu-bello-university", "name": "Ahmadu Bello University (ABU Zaria)", "kind": "university"},
    {"slug": "university-of-lagos", "name": "University of Lagos (UNILAG)", "kind": "university"},
    {"slug": "obafemi-awolowo-university", "name": "Obafemi Awolowo University (OAU Ile-Ife)", "kind": "university"},
    {"slug": "university-of-nigeria-nsukka", "name": "University of Nigeria, Nsukka (UNN)", "kind": "university"},
    {"slug": "university-of-benin", "name": "University of Benin (UNIBEN)", "kind": "university"},
    {"slug": "bayero-university-kano", "name": "Bayero University, Kano (BUK)", "kind": "university"},
    {"slug": "university-of-abuja", "name": "University of Abuja", "kind": "university"},
    {"slug": "university-of-ilorin", "name": "University of Ilorin (UNILORIN)", "kind": "university"},
    {"slug": "university-of-port-harcourt", "name": "University of Port Harcourt (UNIPORT)", "kind": "university"},
    {"slug": "kings-college-lagos", "name": "King's College, Lagos", "kind": "school"},
    {"slug": "barewa-college-zaria", "name": "Barewa College, Zaria", "kind": "school"},
    {"slug": "government-college-ibadan", "name": "Government College, Ibadan", "kind": "school"},
    {"slug": "government-college-umuahia", "name": "Government College, Umuahia", "kind": "school"},
    {"slug": "nigerian-defence-academy", "name": "Nigerian Defence Academy (NDA)", "kind": "military_academy"},
    {"slug": "nipss-kuru", "name": "National Institute for Policy and Strategic Studies (NIPSS Kuru)", "kind": "military_academy"},
]

CORE_SOURCES: list[dict[str, object]] = [
    {"slug": "premium-times-ng", "name": "Premium Times Nigeria", "source_type": SourceType.RSS.value, "url": "https://www.premiumtimesng.com/feed", "weight": 1.3},
    {"slug": "thecable-ng", "name": "TheCable", "source_type": SourceType.RSS.value, "url": "https://www.thecable.ng/feed", "weight": 1.25},
    {"slug": "channels-tv-ng", "name": "Channels Television", "source_type": SourceType.RSS.value, "url": "https://www.channelstv.com/feed/", "weight": 1.2},
    {"slug": "punch-ng", "name": "Punch Nigeria", "source_type": SourceType.RSS.value, "url": "https://punchng.com/feed/", "weight": 1.15},
    {"slug": "daily-trust-ng", "name": "Daily Trust", "source_type": SourceType.RSS.value, "url": "https://dailytrust.com/feed/", "weight": 1.15},
    {"slug": "vanguard-ng", "name": "Vanguard Nigeria", "source_type": SourceType.RSS.value, "url": "https://www.vanguardngr.com/feed/", "weight": 1.1},
    {"slug": "thisday-ng", "name": "THISDAYLIVE", "source_type": SourceType.RSS.value, "url": "https://www.thisdaylive.com/index.php/feed/", "weight": 1.1},
    {"slug": "arise-news-ng", "name": "Arise News", "source_type": SourceType.RSS.value, "url": "https://www.arise.tv/feed/", "weight": 1.1},
    {"slug": "google-news-beats", "name": "Google News (Nigeria Governance)", "source_type": SourceType.GOOGLE_NEWS.value, "url": "https://news.google.com/rss", "weight": 1.0},
    {"slug": "targeted-news-google", "name": "Google News (Targeted Officials)", "source_type": SourceType.GOOGLE_NEWS.value, "url": "https://news.google.com/rss", "weight": 1.0},
    {"slug": "gdelt-gkg-ng", "name": "GDELT Global Knowledge Graph (Nigeria)", "source_type": SourceType.GDELT.value, "url": "https://data.gdeltproject.org/gdeltv2/lastupdate.txt", "weight": 1.0, "trust_tier": "media"},
    {"slug": "wikidata-ng", "name": "Wikidata / Wikipedia", "source_type": SourceType.WIKIDATA.value, "url": "https://www.wikidata.org/w/api.php", "weight": 0.8, "trust_tier": "civic_open_data"},
    {"slug": "statehouse-rss", "name": "State House Abuja (Official RSS)", "source_type": SourceType.OFFICIAL.value, "url": "https://statehouse.gov.ng/feed/", "weight": 1.5, "trust_tier": "primary_official"},
    {"slug": "bpp-rss", "name": "Bureau of Public Procurement (Official RSS)", "source_type": SourceType.OFFICIAL.value, "url": "https://www.bpp.gov.ng/feed/", "weight": 1.45, "trust_tier": "primary_official"},
    {"slug": "nerc-rss", "name": "Nigerian Electricity Regulatory Commission (Official RSS)", "source_type": SourceType.OFFICIAL.value, "url": "https://nerc.gov.ng/feed/", "weight": 1.45, "trust_tier": "primary_official"},
    {"slug": "worldbank-projects-ng", "name": "World Bank Projects API v2 (Nigeria)", "source_type": SourceType.OFFICIAL.value, "url": "https://search.worldbank.org/api/v2/projects?format=json&countrycode_exact=NG&rows=25", "weight": 1.6, "trust_tier": "multilateral"},
    {"slug": "worldbank-indicators-ng", "name": "World Bank Indicators API v2 (Nigeria)", "source_type": SourceType.OFFICIAL.value, "url": "https://api.worldbank.org/v2/country/NGA/indicator/NY.GDP.MKTP.CD?format=json", "weight": 1.6, "trust_tier": "multilateral"},
]

CORE_SEATS: list[dict[str, str]] = [
    {
        "slug": "president-of-nigeria",
        "title": "President of Nigeria",
        "institution_slug": "presidency-of-nigeria",
        "branch": "executive",
        "mandate_kind": "elected",
    },
    {
        "slug": "vice-president-of-nigeria",
        "title": "Vice President of Nigeria",
        "institution_slug": "presidency-of-nigeria",
        "branch": "executive",
        "mandate_kind": "elected",
    },
    {
        "slug": "chief-justice-of-nigeria",
        "title": "Chief Justice of Nigeria",
        "institution_slug": "supreme-court-of-nigeria",
        "branch": "judicial",
        "mandate_kind": "appointed",
    },
    {
        "slug": "president-of-the-court-of-appeal",
        "title": "President of the Court of Appeal",
        "institution_slug": "court-of-appeal-nigeria",
        "branch": "judicial",
        "mandate_kind": "appointed",
    },
    {
        "slug": "senate-president-of-nigeria",
        "title": "President of the Senate",
        "institution_slug": "senate-of-nigeria",
        "branch": "legislative",
        "mandate_kind": "elected",
    },
    {
        "slug": "speaker-house-of-representatives-nigeria",
        "title": "Speaker of the House of Representatives",
        "institution_slug": "house-of-representatives-nigeria",
        "branch": "legislative",
        "mandate_kind": "elected",
    },
]


def _ensure_seat(
    session: Session,
    existing_seats: dict[str, OfficeSeat],
    *,
    slug: str,
    title: str,
    institution_id: int,
    region_id: int | None,
    branch: str,
    mandate_kind: str,
) -> int:
    if slug in existing_seats:
        return 0
    seat = OfficeSeat(
        slug=slug,
        title=title,
        institution_id=institution_id,
        region_id=region_id,
        branch=branch,
        mandate_kind=mandate_kind,
        expected_occupants=1,
        occupancy_status="incumbent_unknown",
    )
    session.add(seat)
    existing_seats[slug] = seat
    return 1


def _upsert_institution(session: Session, *, slug: str, name: str, kind: str, region_id: int | None = None, website: str | None = None) -> Institution:
    existing = session.exec(select(Institution).where(Institution.slug == slug)).first()
    if existing:
        return existing
    inst = Institution(
        slug=slug,
        name=name,
        normalized_name=normalize_name(name),
        kind=kind,
        country_code="NG",
        region_id=region_id,
        website=website,
        active=True,
    )
    session.add(inst)
    return inst


def seed(session: Session) -> dict[str, int]:
    """Idempotently seed Nigeria reference geography (6 zones, 37 states/FCT, 774 LGAs), institutions, seats, and sources."""
    if not session.get(Country, "NG"):
        session.add(Country(code="NG", name="Nigeria", timezone="Africa/Lagos", active=True))
        session.flush()

    raw = json.loads(DATA_PATH.read_text(encoding="utf-8"))
    existing_regions = {r.slug: r for r in session.exec(select(AdminRegion))}
    existing_insts = {i.slug: i for i in session.exec(select(Institution))}
    existing_sources = {s.slug: s for s in session.exec(select(Source))}
    existing_seats = {s.slug: s for s in session.exec(select(OfficeSeat))}

    zones_added = states_added = lgas_added = insts_added = sources_added = seats_added = 0

    for zone_data in raw["zones"]:
        z_slug = zone_data["slug"]
        zone_obj = existing_regions.get(z_slug)
        if zone_obj is None:
            zone_obj = AdminRegion(slug=z_slug, name=zone_data["name"], kind="zone", country_code="NG")
            session.add(zone_obj)
            session.flush()
            existing_regions[z_slug] = zone_obj
            zones_added += 1

        for st_data in zone_data["states"]:
            s_slug = st_data["slug"]
            state_obj = existing_regions.get(s_slug)
            if state_obj is None:
                state_obj = AdminRegion(
                    slug=s_slug,
                    name=st_data["name"],
                    kind="state",
                    code=st_data.get("code"),
                    country_code="NG",
                    parent_id=zone_obj.id,
                    capital=st_data.get("capital"),
                )
                session.add(state_obj)
                session.flush()
                existing_regions[s_slug] = state_obj
                states_added += 1

            # Each state has a State Government + State High Court institution
            gov_slug = f"{s_slug}-state-government"
            gov_inst = existing_insts.get(gov_slug)
            if gov_inst is None:
                gov_name = "Federal Capital Territory Administration" if s_slug == "fct" else f"{st_data['name']} State Government"
                gov_inst = Institution(
                    slug=gov_slug,
                    name=gov_name,
                    normalized_name=normalize_name(gov_name),
                    kind="state_government",
                    country_code="NG",
                    region_id=state_obj.id,
                )
                session.add(gov_inst)
                session.flush()
                existing_insts[gov_slug] = gov_inst
                insts_added += 1

            if gov_inst.id is not None:
                if s_slug == "fct":
                    seats_added += _ensure_seat(
                        session,
                        existing_seats,
                        slug="minister-of-fct",
                        title="Minister of the Federal Capital Territory",
                        institution_id=gov_inst.id,
                        region_id=state_obj.id,
                        branch="executive",
                        mandate_kind="appointed",
                    )
                else:
                    seats_added += _ensure_seat(
                        session,
                        existing_seats,
                        slug=f"governor-{s_slug}",
                        title=f"Governor of {st_data['name']} State",
                        institution_id=gov_inst.id,
                        region_id=state_obj.id,
                        branch="executive",
                        mandate_kind="elected",
                    )

            hc_slug = f"{s_slug}-high-court"
            if hc_slug not in existing_insts:
                hc_name = "High Court of the Federal Capital Territory" if s_slug == "fct" else f"{st_data['name']} State High Court"
                inst = Institution(
                    slug=hc_slug,
                    name=hc_name,
                    normalized_name=normalize_name(hc_name),
                    kind="judiciary",
                    country_code="NG",
                    region_id=state_obj.id,
                )
                session.add(inst)
                existing_insts[hc_slug] = inst
                insts_added += 1

            for lga_data in st_data["lgas"]:
                l_slug = lga_data["slug"]
                lga_obj = existing_regions.get(l_slug)
                if lga_obj is None:
                    lga_obj = AdminRegion(
                        slug=l_slug,
                        name=lga_data["name"],
                        kind="lga",
                        country_code="NG",
                        parent_id=state_obj.id,
                    )
                    session.add(lga_obj)
                    session.flush()
                    existing_regions[l_slug] = lga_obj
                    lgas_added += 1

                council_slug = f"{l_slug}-lga-council"
                council_inst = existing_insts.get(council_slug)
                if council_inst is None:
                    c_name = (
                        f"{lga_data['name']} Area Council"
                        if s_slug == "fct"
                        else f"{lga_data['name']} Local Government Council ({st_data['name']})"
                    )
                    council_inst = Institution(
                        slug=council_slug,
                        name=c_name,
                        normalized_name=normalize_name(c_name) or slugify(council_slug),
                        kind="local_government",
                        country_code="NG",
                        region_id=lga_obj.id,
                    )
                    session.add(council_inst)
                    session.flush()
                    existing_insts[council_slug] = council_inst
                    insts_added += 1

                if council_inst.id is not None:
                    c_title = (
                        f"Chairman, {lga_data['name']} Area Council"
                        if s_slug == "fct"
                        else f"Chairman, {lga_data['name']} LGA ({st_data['name']})"
                    )
                    seats_added += _ensure_seat(
                        session,
                        existing_seats,
                        slug=f"chairman-{l_slug}",
                        title=c_title,
                        institution_id=council_inst.id,
                        region_id=lga_obj.id,
                        branch="local_government",
                        mandate_kind="elected",
                    )

    for row in CORE_INSTITUTIONS:
        if row["slug"] not in existing_insts:
            inst = _upsert_institution(
                session,
                slug=row["slug"],
                name=row["name"],
                kind=row["kind"],
                website=row.get("website"),
            )
            session.flush()
            existing_insts[row["slug"]] = inst
            insts_added += 1

    for seat_row in CORE_SEATS:
        inst_obj = existing_insts.get(seat_row["institution_slug"])
        if inst_obj is not None and inst_obj.id is not None:
            seats_added += _ensure_seat(
                session,
                existing_seats,
                slug=seat_row["slug"],
                title=seat_row["title"],
                institution_id=inst_obj.id,
                region_id=None,
                branch=seat_row["branch"],
                mandate_kind=seat_row["mandate_kind"],
            )

    for src in CORE_SOURCES:
        if src["slug"] not in existing_sources:
            s_obj = Source(
                slug=str(src["slug"]),
                name=str(src["name"]),
                source_type=str(src["source_type"]),
                trust_tier=str(src.get("trust_tier", "media")),
                url=str(src["url"]),
                country_code="NG",
                weight=float(src["weight"]),
                active=True,
            )
            session.add(s_obj)
            existing_sources[s_obj.slug] = s_obj
            sources_added += 1

    session.commit()
    return {
        "zones_added": zones_added,
        "states_added": states_added,
        "lgas_added": lgas_added,
        "institutions_added": insts_added,
        "sources_added": sources_added,
        "seats_added": seats_added,
        "total_lgas": sum(1 for r in existing_regions.values() if r.kind == "lga"),
        "total_seats": len(existing_seats),
    }


def main() -> None:
    init_db()
    with Session(engine) as session:
        summary = seed(session)
    print("Seed complete:", json.dumps(summary))


if __name__ == "__main__":
    main()
