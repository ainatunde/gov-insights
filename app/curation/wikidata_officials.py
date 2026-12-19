"""Wikidata SPARQL + entity parser for Nigerian executive, legislative, judicial, and LGA officials."""
from __future__ import annotations

import argparse
import json
import logging
import re
from datetime import date
from typing import Any
from urllib.parse import quote

import httpx
from sqlmodel import Session, select

from app.models import (
    EducationRecord,
    Institution,
    OfficeSeat,
    Official,
    OfficialRelation,
    PartyMembership,
    Position,
    utcnow,
)
from app.people.normalize import normalize_name, official_slug, slugify, strip_honorifics
from app.people.temporal import classify, mark_deceased
from app.relationships.inference import relation_key, tier_for_relation

log = logging.getLogger("curation.wikidata_officials")

WIKIDATA_SPARQL_ENDPOINT = "https://query.wikidata.org/sparql"
WIKIDATA_API_ENDPOINT = "https://www.wikidata.org/w/api.php"
WIKIDATA_SOURCE_NAME = "Wikidata"
SPARQL_MAX_PAGE = 25

# Core Wikidata QIDs for Nigerian public offices & roles:
# Q1033 Nigeria, Q82955 politician, Q16533 judge, Q500282 President of Nigeria,
# Q1358180 Governor of a Nigerian state, Q21328640 Member of Senate of Nigeria,
# Q21290866 Member of House of Representatives of Nigeria,
# Q16013254 Justice of the Supreme Court of Nigeria, Q65976988 LGA Chairman.
FAMILY_PROPERTIES: dict[str, str] = {
    "P22": "father",
    "P25": "mother",
    "P26": "spouse",
    "P40": "child",
    "P3373": "sibling",
}

_DATE_RE = re.compile(r"^[+-]?(\d{4})-(\d{2})-(\d{2})")
_YEAR_RE = re.compile(r"^[+-]?(\d{4})")
_QID_RE = re.compile(r"^Q\d+$")
_REFERENCED_CLAIM_PROPS = ("P39", "P69", "P19", "P102", "P748", "P22", "P25", "P26", "P40", "P3373")
_REFERENCED_QUALIFIER_PROPS = ("P748", "P512")


def build_wikidata_sparql(limit: int = 50, offset: int = 0) -> str:
    """Build a SPARQL query selecting Nigerian executive, legislative, judicial, and LGA officials."""
    safe_limit = max(1, min(int(limit), 500))
    safe_offset = max(0, int(offset))
    return f"""
SELECT DISTINCT ?person ?personLabel WHERE {{
  ?person wdt:P31 wd:Q5 ;
          wdt:P27 wd:Q1033 .
  {{
    ?person wdt:P39 ?position .
    ?position (wdt:P279*|wdt:P361*) ?officeClass .
    VALUES ?officeClass {{
      wd:Q500282
      wd:Q1358180
      wd:Q21328640
      wd:Q21290866
      wd:Q16013254
      wd:Q16533
      wd:Q65976988
      wd:Q4164871
    }}
  }} UNION {{
    ?person wdt:P106 ?occ .
    VALUES ?occ {{ wd:Q82955 wd:Q16533 }}
    ?person wdt:P39 ?anyPos .
  }}
  SERVICE wikibase:label {{ bd:serviceParam wikibase:language "en". }}
}}
LIMIT {safe_limit}
OFFSET {safe_offset}
""".strip()


def _parse_wb_year(value: Any) -> int | None:
    if isinstance(value, int):
        return value
    text = str(value or "").strip()
    m = _YEAR_RE.match(text)
    if not m:
        return None
    year = int(m.group(1))
    return year if 1800 <= year <= 2100 else None


def _parse_wb_date(value: Any) -> date | None:
    text = str(value or "").strip()
    m = _DATE_RE.match(text)
    if not m:
        return None
    year, month, day = int(m.group(1)), int(m.group(2)), int(m.group(3))
    if year < 1800 or year > 2100:
        return None
    month = max(1, min(12, month))
    day = max(1, min(28 if month == 2 else 30, day)) if day == 0 else day
    try:
        return date(year, month, day)
    except ValueError:
        return date(year, 1, 1)


def _snak_value(snak: dict[str, Any] | None) -> Any:
    if not isinstance(snak, dict) or snak.get("snaktype", "value") != "value":
        return None
    datavalue = snak.get("datavalue")
    if not isinstance(datavalue, dict):
        return None
    return datavalue.get("value")


def _extract_entity_label(entity: dict[str, Any]) -> str:
    """Extract the English (or fallback) non-QID label from a Wikidata entity payload."""
    labels = entity.get("labels") or {}
    if not isinstance(labels, dict):
        return ""
    raw = ""
    if isinstance(labels.get("en"), dict):
        raw = str(labels["en"].get("value") or "").strip()
    elif labels:
        first_label = next(iter(labels.values()), {})
        if isinstance(first_label, dict):
            raw = str(first_label.get("value") or "").strip()
    if raw and _QID_RE.fullmatch(raw):
        return ""
    return raw


def _qid_needing_label(val: Any) -> str | None:
    """Return a valid QID if ``val`` references an item without a resolved non-QID inline label."""
    if isinstance(val, str):
        s = val.strip()
        return s if _QID_RE.fullmatch(s) else None
    if isinstance(val, dict):
        raw_qid = val.get("id")
        qid = str(raw_qid).strip() if raw_qid else ""
        if not _QID_RE.fullmatch(qid):
            return None
        inline = str(val.get("label") or val.get("name") or "").strip()
        if inline and not _QID_RE.fullmatch(inline):
            return None
        return qid
    return None


def collect_referenced_qids(entities: list[dict[str, Any]]) -> set[str]:
    """Gather referenced P39/P69/P19/P102/P748/P22/P25/P26/P40/P3373/P512 QIDs needing labels."""
    qids: set[str] = set()
    for entity in entities:
        if not isinstance(entity, dict):
            continue
        claims = entity.get("claims") or {}
        if not isinstance(claims, dict):
            continue
        for prop in _REFERENCED_CLAIM_PROPS:
            for claim in claims.get(prop) or []:
                if not isinstance(claim, dict):
                    continue
                qid = _qid_needing_label(_snak_value(claim.get("mainsnak")))
                if qid:
                    qids.add(qid)
                for qprop in _REFERENCED_QUALIFIER_PROPS:
                    for qval in _qualifier_values(claim, qprop):
                        qqid = _qid_needing_label(qval)
                        if qqid:
                            qids.add(qqid)
    return qids


def resolve_qids(qids: set[str], *, client: httpx.Client | None = None) -> dict[str, str]:
    """Resolve Wikidata QIDs to English labels via ``wbgetentities`` in batches of 50."""
    valid_qids = sorted(
        {str(q).strip() for q in qids if isinstance(q, str) and _QID_RE.fullmatch(q.strip())}
    )
    if not valid_qids:
        return {}

    own_client = client is None
    if own_client:
        client = httpx.Client(
            timeout=30.0,
            headers={"User-Agent": "gov-insights/0.1 (https://github.com/ainatunde/gov-insights; ops@gov-insights.ng)"},
            follow_redirects=True,
        )

    resolved: dict[str, str] = {}
    try:
        for start in range(0, len(valid_qids), 50):
            chunk = valid_qids[start : start + 50]
            try:
                resp = client.get(  # type: ignore[union-attr]
                    WIKIDATA_API_ENDPOINT,
                    params={
                        "action": "wbgetentities",
                        "ids": "|".join(chunk),
                        "props": "labels",
                        "languages": "en",
                        "format": "json",
                    },
                )
                resp.raise_for_status()
                entities = resp.json().get("entities") or {}
            except Exception as exc:  # noqa: BLE001
                log.warning(
                    "Wikidata QID resolution batch failed (%d QIDs): %s",
                    len(chunk),
                    f"{type(exc).__name__}: {exc}"[:200],
                )
                continue

            if not isinstance(entities, dict):
                continue
            for ent_qid, ent in entities.items():
                if not isinstance(ent, dict) or ent.get("missing") is not None:
                    continue
                label = _extract_entity_label(ent)
                if not label:
                    continue
                canonical_qid = str(ent.get("id") or ent_qid).strip()
                if _QID_RE.fullmatch(canonical_qid):
                    resolved[canonical_qid] = label
                req_qid = str(ent_qid).strip()
                if _QID_RE.fullmatch(req_qid):
                    resolved[req_qid] = label
    finally:
        if own_client and client is not None:
            client.close()
    return resolved


def _extract_entity_ref(val: Any, label_map: dict[str, str] | None = None) -> tuple[str | None, str]:
    """Return ``(qid, resolved_label)`` from a Wikibase entity datavalue or plain string."""
    if isinstance(val, str):
        text = val.strip()
        if _QID_RE.fullmatch(text):
            mapped = str((label_map or {}).get(text) or "").strip()
            return text, ("" if _QID_RE.fullmatch(mapped) else mapped)
        return None, text
    if isinstance(val, dict):
        raw_qid = val.get("id")
        qid = str(raw_qid).strip() if raw_qid else None
        inline = str(val.get("label") or val.get("name") or "").strip()
        if inline and not _QID_RE.fullmatch(inline):
            return qid, inline
        if qid and label_map:
            mapped = str(label_map.get(qid) or "").strip()
            if mapped and not _QID_RE.fullmatch(mapped):
                return qid, mapped
        return qid, ""
    return None, ""


def _qualifier_values(claim: dict[str, Any], prop: str) -> list[Any]:
    qualifiers = claim.get("qualifiers") or {}
    snaks = qualifiers.get(prop) or []
    out: list[Any] = []
    for snak in snaks:
        val = _snak_value(snak)
        if val is not None:
            out.append(val)
    return out


def _first_claim_value(claims: dict[str, Any], prop: str) -> Any:
    for claim in claims.get(prop) or []:
        val = _snak_value(claim.get("mainsnak"))
        if val is not None:
            return val
    return None


def parse_wikidata_entity(
    entity: dict[str, Any],
    *,
    label_map: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Parse a Wikidata entity JSON payload into structured biographical, role, education, and family fields."""
    qid = str(entity.get("id") or "").strip()
    name = _extract_entity_label(entity)
    if not name and qid and label_map:
        mapped_name = str(label_map.get(qid) or "").strip()
        if mapped_name and not _QID_RE.fullmatch(mapped_name):
            name = mapped_name

    sitelinks = entity.get("sitelinks") or {}
    enwiki = sitelinks.get("enwiki") or {}
    wikipedia_title = str(enwiki.get("title") or "").strip() or None

    claims = entity.get("claims") or {}

    birth_raw = _first_claim_value(claims, "P569")
    birth_year = _parse_wb_year(birth_raw.get("time") if isinstance(birth_raw, dict) else birth_raw)

    death_raw = _first_claim_value(claims, "P570")
    death_year = _parse_wb_year(death_raw.get("time") if isinstance(death_raw, dict) else death_raw)

    _, birth_place = _extract_entity_ref(_first_claim_value(claims, "P19"), label_map)
    parties: list[dict[str, Any]] = []
    for claim in claims.get("P102") or []:
        val = _snak_value(claim.get("mainsnak"))
        if val is None:
            continue
        party_qid, party_label = _extract_entity_ref(val, label_map)
        if not party_label:
            continue
        start_vals = _qualifier_values(claim, "P580")
        end_vals = _qualifier_values(claim, "P582")
        started_on = (
            _parse_wb_date(start_vals[0].get("time") if isinstance(start_vals[0], dict) else start_vals[0])
            if start_vals
            else None
        )
        ended_on = (
            _parse_wb_date(end_vals[0].get("time") if isinstance(end_vals[0], dict) else end_vals[0])
            if end_vals
            else None
        )
        parties.append(
            {
                "qid": party_qid,
                "name": party_label,
                "started_on": started_on,
                "ended_on": ended_on,
            }
        )
    party = parties[0]["name"] if parties else ""
    portrait_raw = _first_claim_value(claims, "P18")
    portrait_filename = str(portrait_raw).strip() if portrait_raw else None

    positions: list[dict[str, Any]] = []
    for claim in claims.get("P39") or []:
        val = _snak_value(claim.get("mainsnak"))
        if val is None:
            continue
        pos_qid, pos_label = _extract_entity_ref(val, label_map)
        if not pos_label:
            continue

        start_vals = _qualifier_values(claim, "P580")
        end_vals = _qualifier_values(claim, "P582")
        started_on = _parse_wb_date(start_vals[0].get("time") if isinstance(start_vals[0], dict) else start_vals[0]) if start_vals else None
        ended_on = _parse_wb_date(end_vals[0].get("time") if isinstance(end_vals[0], dict) else end_vals[0]) if end_vals else None

        app_vals = _qualifier_values(claim, "P748")
        appointed_by: dict[str, str | None] | None = None
        if app_vals:
            app_qid, app_label = _extract_entity_ref(app_vals[0], label_map)
            if app_qid or app_label:
                appointed_by = {"qid": app_qid, "name": app_label or None}

        positions.append(
            {
                "qid": pos_qid,
                "title": pos_label,
                "started_on": started_on,
                "ended_on": ended_on,
                "appointed_by": appointed_by,
                "claim_id": claim.get("id"),
            }
        )

    educations: list[dict[str, Any]] = []
    for claim in claims.get("P69") or []:
        val = _snak_value(claim.get("mainsnak"))
        if val is None:
            continue
        inst_qid, inst_name = _extract_entity_ref(val, label_map)
        if not inst_name:
            continue
        start_vals = _qualifier_values(claim, "P580")
        end_vals = _qualifier_values(claim, "P582")
        deg_vals = _qualifier_values(claim, "P512")

        start_year = _parse_wb_year(start_vals[0].get("time") if isinstance(start_vals[0], dict) else start_vals[0]) if start_vals else None
        end_year = _parse_wb_year(end_vals[0].get("time") if isinstance(end_vals[0], dict) else end_vals[0]) if end_vals else None
        degree = _extract_entity_ref(deg_vals[0], label_map)[1] if deg_vals else None

        educations.append(
            {
                "institution_qid": inst_qid,
                "institution_name": inst_name,
                "start_year": start_year,
                "end_year": end_year,
                "degree": degree or None,
                "claim_id": claim.get("id"),
            }
        )

    family_links: list[dict[str, Any]] = []
    for prop, rel_label in FAMILY_PROPERTIES.items():
        for claim in claims.get(prop) or []:
            val = _snak_value(claim.get("mainsnak"))
            if val is None:
                continue
            target_qid, target_name = _extract_entity_ref(val, label_map)
            if target_qid or target_name:
                family_links.append(
                    {
                        "property": prop,
                        "relation_label": rel_label,
                        "target_qid": target_qid,
                        "target_name": target_name or None,
                    }
                )

    return {
        "qid": qid,
        "name": name,
        "wikipedia_title": wikipedia_title,
        "birth_year": birth_year,
        "death_year": death_year,
        "birth_place": birth_place or None,
        "party": party or None,
        "parties": parties,
        "portrait_filename": portrait_filename,
        "positions": positions,
        "educations": educations,
        "family_links": family_links,
    }


def _infer_position_institution_and_branch(title: str) -> tuple[str, str, str, str]:
    """Infer ``(institution_name, inst_kind, branch, mandate_kind)`` from a Wikidata P39 position label."""
    low = (title or "").lower()
    if "supreme court" in low:
        return "Supreme Court of Nigeria", "judiciary", "judicial", "appointed"
    if "court of appeal" in low:
        return "Court of Appeal", "judiciary", "judicial", "appointed"
    if "federal high court" in low:
        return "Federal High Court", "judiciary", "judicial", "appointed"
    if "national industrial court" in low:
        return "National Industrial Court of Nigeria", "judiciary", "judicial", "appointed"
    if "high court" in low or "chief judge" in low or "justice" in low or "judge" in low:
        return title, "judiciary", "judicial", "appointed"
    if "senate" in low or "senator" in low:
        return "Senate of Nigeria", "legislature", "legislative", "elected"
    if "house of representatives" in low:
        return "House of Representatives Nigeria", "legislature", "legislative", "elected"
    if "house of assembly" in low:
        return title, "legislature", "legislative", "elected"
    if "local government" in low or "lga" in low or "area council" in low:
        return title, "local_government", "local_government", "elected"
    if "governor of" in low:
        state_part = re.sub(r"^(?:deputy\s+)?governor\s+of\s+", "", title, flags=re.IGNORECASE).strip()
        return f"{state_part} Government" if state_part else title, "state_government", "executive", "elected"
    if "president of nigeria" in low or "vice president of nigeria" in low:
        return "Presidency of Nigeria", "ministry", "executive", "elected"
    if "minister of" in low:
        subject = re.sub(r"^minister\s+of\s+", "", title, flags=re.IGNORECASE).strip()
        return f"Ministry of {subject}" if subject else title, "ministry", "executive", "appointed"
    return title, "other", "executive", "appointed"


def _get_or_create_institution(
    session: Session,
    name: str,
    *,
    kind: str,
    qid: str | None = None,
) -> Institution:
    if qid:
        by_qid = session.exec(select(Institution).where(Institution.wikidata_qid == qid)).first()
        if by_qid is not None:
            return by_qid

    norm = normalize_name(name) or slugify(name)
    by_norm = session.exec(select(Institution).where(Institution.normalized_name == norm)).first()
    if by_norm is not None:
        if qid and not by_norm.wikidata_qid:
            by_norm.wikidata_qid = qid
            session.add(by_norm)
        return by_norm

    base_slug = slugify(name)
    candidate = base_slug
    idx = 2
    while session.exec(select(Institution.id).where(Institution.slug == candidate)).first() is not None:
        candidate = f"{base_slug}-{idx}"
        idx += 1

    inst = Institution(
        slug=candidate,
        name=name[:160],
        normalized_name=norm,
        kind=kind,
        country_code="NG",
        wikidata_qid=qid,
        active=True,
    )
    session.add(inst)
    session.flush()
    return inst


def _record_relation(
    session: Session,
    official_a: int,
    official_b: int,
    *,
    relation: str,
    context_kind: str,
    context_id: int | None,
    context_label: str,
    evidence: dict[str, Any],
    source_url: str,
    evidence_tier: str | None = None,
    is_directed: bool = False,
    direction_source_id: int | None = None,
) -> None:
    if official_a == official_b:
        return
    lo, hi = sorted((official_a, official_b))
    key = relation_key(lo, hi, relation, context_kind, context_id)
    if session.exec(select(OfficialRelation.id).where(OfficialRelation.relation_key == key)).first() is not None:
        return
    session.add(
        OfficialRelation(
            relation_key=key,
            official_a_id=lo,
            official_b_id=hi,
            relation=relation,
            evidence_tier=evidence_tier or tier_for_relation(relation, method="wikidata"),
            is_directed=is_directed,
            direction_source_id=direction_source_id if is_directed else None,
            context_kind=context_kind,
            context_id=context_id,
            context_label=context_label[:200],
            temporal_status="historical",
            evidence=json.dumps(evidence, ensure_ascii=False),
            source_url=source_url,
            method="wikidata",
            confidence=0.9,
            status="shown",
        )
    )


def _find_target_official(session: Session, qid: str | None, name: str | None) -> Official | None:
    if qid:
        row = session.exec(select(Official).where(Official.wikidata_qid == qid)).first()
        if row is not None:
            return row
    if name:
        norm = normalize_name(name)
        if norm:
            if qid:
                return session.exec(
                    select(Official).where(
                        Official.normalized_name == norm,
                        Official.wikidata_qid.is_(None),  # type: ignore[union-attr]
                    )
                ).first()
            return session.exec(select(Official).where(Official.normalized_name == norm)).first()
    return None


def _find_matching_seat(session: Session, institution_id: int, title: str) -> OfficeSeat | None:
    clean_title = title.strip()
    if not clean_title:
        return None
    seat = session.exec(
        select(OfficeSeat).where(
            OfficeSeat.institution_id == institution_id,
            OfficeSeat.title == clean_title,
        )
    ).first()
    if seat is not None:
        return seat
    low_title = clean_title.lower()
    for candidate in session.exec(select(OfficeSeat).where(OfficeSeat.institution_id == institution_id)):
        if candidate.title.strip().lower() == low_title:
            return candidate
    seat = session.exec(select(OfficeSeat).where(OfficeSeat.title == clean_title)).first()
    if seat is not None:
        return seat
    for candidate in session.exec(select(OfficeSeat)):
        if candidate.title.strip().lower() == low_title:
            return candidate
    return None


def upsert_wikidata_official(
    session: Session,
    parsed: dict[str, Any],
    *,
    wikipedia_summary: str | None = None,
) -> Official:
    """Create or update an ``Official``, positions, education records, and known relations from Wikidata."""
    qid = str(parsed.get("qid") or "").strip() or None
    raw_name = str(parsed.get("name") or qid or "").strip()
    clean_name, honorifics = strip_honorifics(raw_name)
    norm = normalize_name(raw_name) or slugify(raw_name)

    official: Official | None = None
    if qid:
        official = session.exec(select(Official).where(Official.wikidata_qid == qid)).first()
    if official is None and norm:
        official = session.exec(
            select(Official).where(
                Official.normalized_name == norm,
                Official.wikidata_qid.is_(None),  # type: ignore[union-attr]
            )
        ).first()

    portrait_file = parsed.get("portrait_filename")
    portrait_url = (
        f"https://commons.wikimedia.org/wiki/Special:FilePath/{quote(str(portrait_file))}"
        if portrait_file
        else None
    )

    if official is None:
        base_slug = official_slug(raw_name)
        slug = base_slug
        idx = 2
        while session.exec(select(Official.id).where(Official.slug == slug)).first() is not None:
            slug = f"{base_slug}-{idx}"
            idx += 1
        official = Official(
            slug=slug,
            name=clean_name or raw_name,
            normalized_name=norm,
            honorifics=", ".join(honorifics) if honorifics else None,
            wikidata_qid=qid,
            wikipedia_title=parsed.get("wikipedia_title"),
            portrait_url=portrait_url,
            birth_year=parsed.get("birth_year"),
            death_year=parsed.get("death_year"),
            birth_place=parsed.get("birth_place"),
            party_slug=slugify(parsed["party"]) if parsed.get("party") else None,
            summary=wikipedia_summary,
            publication_status="verified",
            active=True,
        )
        session.add(official)
        session.flush()
    else:
        if qid and not official.wikidata_qid:
            official.wikidata_qid = qid
        if parsed.get("wikipedia_title") and not official.wikipedia_title:
            official.wikipedia_title = parsed["wikipedia_title"]
        if portrait_url and not official.portrait_url:
            official.portrait_url = portrait_url
        if parsed.get("birth_year") and not official.birth_year:
            official.birth_year = parsed["birth_year"]
        if parsed.get("death_year") and not official.death_year:
            official.death_year = parsed["death_year"]
        if parsed.get("birth_place") and not official.birth_place:
            official.birth_place = parsed["birth_place"]
        if parsed.get("party") and not official.party_slug:
            official.party_slug = slugify(parsed["party"])
        if wikipedia_summary and not official.summary:
            official.summary = wikipedia_summary
        official.updated_at = utcnow()
        session.add(official)
        session.flush()

    source_url = f"https://www.wikidata.org/wiki/{qid}" if qid else "https://www.wikidata.org/"
    deceased = official.death_year is not None

    # Positions (P39)
    for pos_data in parsed.get("positions") or []:
        title = str(pos_data.get("title") or "").strip()
        if not title or official.id is None:
            continue
        inst_name, inst_kind, branch, mandate_kind = _infer_position_institution_and_branch(title)
        inst = _get_or_create_institution(session, inst_name, kind=inst_kind)
        if inst.id is None:
            continue

        existing_pos = session.exec(
            select(Position).where(
                Position.official_id == official.id,
                Position.institution_id == inst.id,
                Position.title == title,
            )
        ).first()

        seat = _find_matching_seat(session, inst.id, title)
        if existing_pos is None:
            pos = Position(
                official_id=official.id,
                institution_id=inst.id,
                seat_id=seat.id if seat is not None else None,
                seat_slug=seat.slug if seat is not None else None,
                title=title[:160],
                branch=branch,
                mandate_kind=mandate_kind,
                started_on=pos_data.get("started_on"),
                ended_on=pos_data.get("ended_on"),
                source_name=WIKIDATA_SOURCE_NAME,
                source_url=source_url,
            )
            t_status, t_basis = classify(pos, corroborated=False, deceased=deceased)
            pos.temporal_status = t_status
            pos.temporal_basis = t_basis
            session.add(pos)
            session.flush()
        else:
            if seat is not None and existing_pos.seat_id is None:
                existing_pos.seat_id = seat.id
                existing_pos.seat_slug = seat.slug
            if pos_data.get("ended_on") and not existing_pos.ended_on:
                existing_pos.ended_on = pos_data["ended_on"]
            if pos_data.get("started_on") and not existing_pos.started_on:
                existing_pos.started_on = pos_data["started_on"]
            if deceased and existing_pos.ended_on is None and existing_pos.temporal_basis != "owner":
                existing_pos.temporal_status = "historical"
                existing_pos.temporal_basis = "deceased"
            elif existing_pos.ended_on is not None:
                existing_pos.temporal_status = "former"
                existing_pos.temporal_basis = "end_date"
            session.add(existing_pos)

        app_by = pos_data.get("appointed_by")
        if isinstance(app_by, dict) and official.id is not None:
            appointer = _find_target_official(session, app_by.get("qid"), app_by.get("name"))
            if appointer is not None and appointer.id is not None:
                _record_relation(
                    session,
                    official.id,
                    appointer.id,
                    relation="appointed_by",
                    context_kind="institution",
                    context_id=inst.id,
                    context_label=f"{title} ({inst.name})",
                    evidence={"kind": "wikidata_p748", "position": title, "qid": qid},
                    source_url=source_url,
                    evidence_tier="documented",
                    is_directed=True,
                    direction_source_id=official.id,
                )

    if deceased and official.id is not None:
        mark_deceased(session, official.id)

    # Education records (P69)
    for edu_data in parsed.get("educations") or []:
        if official.id is None:
            continue
        school_name = str(edu_data.get("institution_name") or "").strip()
        if not school_name:
            continue
        low = school_name.lower()
        school_kind = (
            "law_school"
            if "law school" in low
            else "military_academy"
            if ("defence academy" in low or "military" in low)
            else "university"
            if ("university" in low or "polytechnic" in low or "college" in low)
            else "school"
        )
        school = _get_or_create_institution(
            session,
            school_name,
            kind=school_kind,
            qid=edu_data.get("institution_qid"),
        )
        if school.id is None:
            continue

        degree = edu_data.get("degree")
        start_year = edu_data.get("start_year")
        dup = session.exec(
            select(EducationRecord.id).where(
                EducationRecord.official_id == official.id,
                EducationRecord.institution_id == school.id,
                EducationRecord.degree == degree,
                EducationRecord.start_year == start_year,
            )
        ).first()
        if dup is None:
            session.add(
                EducationRecord(
                    official_id=official.id,
                    institution_id=school.id,
                    degree=degree,
                    start_year=start_year,
                    end_year=edu_data.get("end_year"),
                    source_name=WIKIDATA_SOURCE_NAME,
                    source_url=source_url,
                    wikidata_claim_id=edu_data.get("claim_id"),
                )
            )

    # Party memberships (P102)
    party_entries = list(parsed.get("parties") or [])
    if not party_entries and parsed.get("party"):
        party_entries = [{"qid": None, "name": parsed["party"], "started_on": None, "ended_on": None}]
    for party_data in party_entries:
        if official.id is None:
            continue
        party_name = str(party_data.get("name") or "").strip()
        if not party_name:
            continue
        p_slug = slugify(party_name)
        started_on = party_data.get("started_on")
        ended_on = party_data.get("ended_on")
        dup_party = session.exec(
            select(PartyMembership.id).where(
                PartyMembership.official_id == official.id,
                PartyMembership.party_slug == p_slug,
                PartyMembership.started_on.is_(None) if started_on is None else PartyMembership.started_on == started_on,
                PartyMembership.ended_on.is_(None) if ended_on is None else PartyMembership.ended_on == ended_on,
            )
        ).first()
        if dup_party is None:
            party_qid = party_data.get("qid")
            party_inst: Institution | None = None
            if party_qid:
                party_inst = session.exec(select(Institution).where(Institution.wikidata_qid == party_qid)).first()
            if party_inst is None:
                party_inst = session.exec(
                    select(Institution).where(Institution.kind == "political_party", Institution.slug == p_slug)
                ).first()
            if party_inst is None:
                party_norm = normalize_name(party_name)
                if party_norm:
                    party_inst = session.exec(
                        select(Institution).where(
                            Institution.kind == "political_party", Institution.normalized_name == party_norm
                        )
                    ).first()
            session.add(
                PartyMembership(
                    official_id=official.id,
                    party_slug=p_slug,
                    party_institution_id=party_inst.id if party_inst else None,
                    started_on=started_on,
                    ended_on=ended_on,
                    source_name=WIKIDATA_SOURCE_NAME,
                    source_url=source_url,
                )
            )

    # Family links (P22, P25, P26, P40, P3373)
    for fam in parsed.get("family_links") or []:
        if official.id is None:
            continue
        relative = _find_target_official(session, fam.get("target_qid"), fam.get("target_name"))
        if relative is not None and relative.id is not None:
            _record_relation(
                session,
                official.id,
                relative.id,
                relation="family_of",
                context_kind="source",
                context_id=None,
                context_label=f"Wikidata {fam.get('relation_label', 'family')} ({fam.get('property')})",
                evidence={"kind": "wikidata_family", "property": fam.get("property"), "role": fam.get("relation_label")},
                source_url=source_url,
            )

    session.flush()
    return official


def _new_wikidata_client() -> httpx.Client:
    return httpx.Client(
        timeout=30.0,
        headers={"User-Agent": "gov-insights/0.1 (https://github.com/ainatunde/gov-insights; ops@gov-insights.ng)"},
        follow_redirects=True,
    )


def _is_retryable_sparql_error(exc: Exception) -> bool:
    if isinstance(exc, httpx.ReadTimeout):
        return True
    if isinstance(exc, httpx.HTTPStatusError) and exc.response is not None:
        return exc.response.status_code in (429, 504)
    return False


def _official_exists_for_parsed(session: Session, parsed: dict[str, Any]) -> bool:
    qid = str(parsed.get("qid") or "").strip() or None
    raw_name = str(parsed.get("name") or qid or "").strip()
    norm = normalize_name(raw_name) or slugify(raw_name)
    if qid and session.exec(select(Official.id).where(Official.wikidata_qid == qid)).first() is not None:
        return True
    if norm:
        return (
            session.exec(
                select(Official.id).where(
                    Official.normalized_name == norm,
                    Official.wikidata_qid.is_(None),  # type: ignore[union-attr]
                )
            ).first()
            is not None
        )
    return False


def _fetch_and_upsert_qid_chunk(
    session: Session,
    chunk: list[str],
    *,
    client: httpx.Client,
) -> tuple[int, int, int]:
    """Fetch a chunk of QIDs via ``wbgetentities``, resolve references, and upsert officials."""
    ent_resp = client.get(
        WIKIDATA_API_ENDPOINT,
        params={
            "action": "wbgetentities",
            "ids": "|".join(chunk),
            "props": "labels|claims|sitelinks",
            "languages": "en",
            "format": "json",
        },
    )
    ent_resp.raise_for_status()
    entities = ent_resp.json().get("entities") or {}
    valid_entities = [
        entity
        for entity in entities.values()
        if isinstance(entity, dict) and entity.get("missing") is None
    ]
    label_map = resolve_qids(collect_referenced_qids(valid_entities), client=client)
    created = 0
    updated = 0
    for entity in valid_entities:
        parsed = parse_wikidata_entity(entity, label_map=label_map)
        if not parsed.get("name"):
            continue
        existed = _official_exists_for_parsed(session, parsed)
        upsert_wikidata_official(session, parsed)
        if existed:
            updated += 1
        else:
            created += 1
    session.commit()
    return len(valid_entities), created, updated


def sync_wikidata_qids(
    session: Session,
    qids: list[str],
    *,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Fetch and upsert specific Wikidata QIDs directly via ``wbgetentities`` in chunks of 25."""
    clean_qids = list(
        dict.fromkeys(
            q.strip()
            for q in qids
            if isinstance(q, str) and _QID_RE.fullmatch(q.strip())
        )
    )
    summary: dict[str, Any] = {
        "requested": len(clean_qids),
        "fetched": 0,
        "created": 0,
        "updated": 0,
        "errors": [],
    }
    if not clean_qids:
        return summary

    own_client = client is None
    if own_client:
        client = _new_wikidata_client()
    assert client is not None

    try:
        for start in range(0, len(clean_qids), SPARQL_MAX_PAGE):
            chunk = clean_qids[start : start + SPARQL_MAX_PAGE]
            try:
                fetched, created, updated = _fetch_and_upsert_qid_chunk(
                    session, chunk, client=client
                )
                summary["fetched"] += fetched
                summary["created"] += created
                summary["updated"] += updated
            except Exception as exc:  # noqa: BLE001
                session.rollback()
                msg = f"{type(exc).__name__}: {exc}"[:200]
                summary["errors"].append(msg)
                log.warning("Wikidata direct QID chunk sync failed (%d QIDs): %s", len(chunk), msg)
    finally:
        if own_client:
            client.close()
    return summary


def sync_wikidata_batch(
    session: Session,
    *,
    limit: int = 50,
    offset: int = 0,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Fetch a batch of Nigerian officials from Wikidata SPARQL + wbgetentities and upsert them."""
    own_client = client is None
    if own_client:
        client = _new_wikidata_client()
    assert client is not None

    summary: dict[str, Any] = {"status": "ok", "qids": 0, "upserted": 0, "errors": []}
    try:
        remaining = max(0, int(limit))
        current_offset = max(0, int(offset))
        qids: list[str] = []

        while remaining > 0:
            page_size = min(SPARQL_MAX_PAGE, remaining)
            actual_size = page_size
            sparql = build_wikidata_sparql(limit=page_size, offset=current_offset)
            try:
                resp = client.get(
                    WIKIDATA_SPARQL_ENDPOINT,
                    params={"query": sparql, "format": "json"},
                )
                resp.raise_for_status()
            except Exception as exc:  # noqa: BLE001
                if not _is_retryable_sparql_error(exc):
                    raise
                actual_size = max(1, page_size // 2)
                retry_sparql = build_wikidata_sparql(limit=actual_size, offset=current_offset)
                resp = client.get(
                    WIKIDATA_SPARQL_ENDPOINT,
                    params={"query": retry_sparql, "format": "json"},
                )
                resp.raise_for_status()

            bindings = (resp.json().get("results") or {}).get("bindings") or []
            for row in bindings:
                uri = str((row.get("person") or {}).get("value") or "")
                qid = uri.rsplit("/", 1)[-1]
                if qid.startswith("Q") and qid not in qids:
                    qids.append(qid)

            if not bindings or len(bindings) < actual_size:
                break
            current_offset += actual_size
            remaining -= actual_size

        summary["qids"] = len(qids)
        for start in range(0, len(qids), SPARQL_MAX_PAGE):
            chunk = qids[start : start + SPARQL_MAX_PAGE]
            _, created, updated = _fetch_and_upsert_qid_chunk(session, chunk, client=client)
            summary["upserted"] += created + updated
    except Exception as exc:  # noqa: BLE001
        session.rollback()
        summary["status"] = "error"
        summary["errors"].append(f"{type(exc).__name__}: {exc}"[:200])
        log.warning("Wikidata batch sync failed: %s", summary["errors"][-1])
    finally:
        if own_client:
            client.close()
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Sync Nigerian officials from Wikidata.")
    parser.add_argument("--limit", type=int, default=50, help="Maximum number of Wikidata QIDs to fetch")
    parser.add_argument("--offset", type=int, default=0, help="SPARQL offset for pagination")
    args = parser.parse_args(argv)

    from app.database import engine, init_db

    init_db()
    with Session(engine) as session:
        summary = sync_wikidata_batch(session, limit=args.limit, offset=args.offset)
    print(json.dumps(summary))
    return 0 if summary.get("status") == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(main())
