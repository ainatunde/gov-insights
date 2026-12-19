"""Duplicate official merging with full foreign-key and relation-key reconciliation."""
from __future__ import annotations

import json
from typing import Any

from sqlmodel import Session, select

from app.models import (
    ActivityEvent,
    AlertSubscription,
    Correction,
    CuratedItemOfficial,
    DiplomaticEngagement,
    EducationRecord,
    ElectionResult,
    GkgArticleOfficial,
    GovernmentDecision,
    GovernmentProject,
    JudicialCase,
    LegislativeBill,
    OfficeMove,
    Official,
    OfficialRelation,
    PartyMembership,
    Position,
    ProcurementAward,
    ProjectOfficialAttribution,
    utcnow,
)
from app.relationships.inference import relation_key


class MergeError(ValueError):
    """Raised when an official merge request violates merge invariants."""


_FILLABLE_FIELDS: tuple[str, ...] = (
    "wikidata_qid",
    "wikipedia_title",
    "portrait_url",
    "portrait_path",
    "birth_year",
    "death_year",
    "hometown",
    "state_region_id",
    "lga_region_id",
    "bar_call_year",
    "party_slug",
    "summary",
)


def _parse_aliases(raw: str | None) -> list[str]:
    if not raw:
        return []
    try:
        loaded = json.loads(raw)
    except (ValueError, TypeError):
        return []
    if not isinstance(loaded, list):
        return []
    return [str(item).strip() for item in loaded if isinstance(item, str) and item.strip()]


def _merge_aliases(target: Official, source: Official) -> str:
    merged: list[str] = []
    seen: set[str] = set()
    target_norm = (target.name or "").strip().casefold()

    def add(candidate: str) -> None:
        cleaned = candidate.strip()
        if not cleaned:
            return
        key = cleaned.casefold()
        if key == target_norm or key in seen:
            return
        seen.add(key)
        merged.append(cleaned)

    for alias in _parse_aliases(target.aliases_json):
        add(alias)
    if source.name:
        add(source.name)
    for alias in _parse_aliases(source.aliases_json):
        add(alias)
    return json.dumps(merged, ensure_ascii=False)


def _transfer_simple(
    session: Session,
    model: type[Any],
    source_id: int,
    target_id: int,
    field_name: str = "official_id",
) -> int:
    col = getattr(model, field_name)
    rows = list(session.exec(select(model).where(col == source_id)))
    for row in rows:
        setattr(row, field_name, target_id)
        session.add(row)
    return len(rows)


def merge_officials(session: Session, source_id: int, target_id: int) -> dict[str, Any]:
    """Merge ``source_id`` into ``target_id``, transferring all linked records and re-keying relations."""
    if source_id == target_id:
        raise MergeError("Cannot merge an official into itself.")

    source = session.get(Official, source_id)
    if source is None:
        raise MergeError(f"Source official {source_id} not found.")
    target = session.get(Official, target_id)
    if target is None:
        raise MergeError(f"Target official {target_id} not found.")

    if source.publication_status == "merged":
        raise MergeError(f"Source official {source_id} is already merged.")
    if target.publication_status == "merged":
        raise MergeError(f"Target official {target_id} is already merged.")

    now = utcnow()

    target.aliases_json = _merge_aliases(target, source)
    for field in _FILLABLE_FIELDS:
        current = getattr(target, field)
        incoming = getattr(source, field)
        if current in (None, "") and incoming not in (None, ""):
            setattr(target, field, incoming)
    target.updated_at = now
    session.add(target)

    positions_count = _transfer_simple(session, Position, source_id, target_id)
    moves_count = _transfer_simple(session, OfficeMove, source_id, target_id)
    party_count = _transfer_simple(session, PartyMembership, source_id, target_id)
    activity_count = _transfer_simple(session, ActivityEvent, source_id, target_id)
    corrections_count = _transfer_simple(session, Correction, source_id, target_id)
    alerts_count = _transfer_simple(session, AlertSubscription, source_id, target_id)
    projects_count = _transfer_simple(
        session, GovernmentProject, source_id, target_id, field_name="overseeing_official_id"
    )
    awards_count = _transfer_simple(
        session, ProcurementAward, source_id, target_id, field_name="approving_official_id"
    )
    election_results_count = _transfer_simple(session, ElectionResult, source_id, target_id)
    decisions_count = _transfer_simple(session, GovernmentDecision, source_id, target_id)
    legislative_bills_count = _transfer_simple(
        session, LegislativeBill, source_id, target_id, field_name="sponsor_official_id"
    )
    judicial_cases_count = _transfer_simple(
        session, JudicialCase, source_id, target_id, field_name="presiding_judge_id"
    )
    diplomatic_engagements_count = _transfer_simple(
        session, DiplomaticEngagement, source_id, target_id, field_name="lead_official_id"
    )

    # Deduplicated unique-constrained tables
    existing_edus = {
        (r.institution_id, r.degree, r.start_year)
        for r in session.exec(select(EducationRecord).where(EducationRecord.official_id == target_id))
    }
    edu_transferred = 0
    edu_deduped = 0
    for edu in session.exec(select(EducationRecord).where(EducationRecord.official_id == source_id)):
        key = (edu.institution_id, edu.degree, edu.start_year)
        if key in existing_edus:
            session.delete(edu)
            edu_deduped += 1
        else:
            edu.official_id = target_id
            session.add(edu)
            existing_edus.add(key)
            edu_transferred += 1

    existing_items = {
        r.item_id
        for r in session.exec(select(CuratedItemOfficial).where(CuratedItemOfficial.official_id == target_id))
    }
    items_transferred = 0
    items_deduped = 0
    for link in session.exec(select(CuratedItemOfficial).where(CuratedItemOfficial.official_id == source_id)):
        if link.item_id in existing_items:
            session.delete(link)
            items_deduped += 1
        else:
            link.official_id = target_id
            session.add(link)
            existing_items.add(link.item_id)
            items_transferred += 1

    existing_articles = {
        r.article_id
        for r in session.exec(select(GkgArticleOfficial).where(GkgArticleOfficial.official_id == target_id))
    }
    articles_transferred = 0
    articles_deduped = 0
    for gkg_link in session.exec(select(GkgArticleOfficial).where(GkgArticleOfficial.official_id == source_id)):
        if gkg_link.article_id in existing_articles:
            session.delete(gkg_link)
            articles_deduped += 1
        else:
            gkg_link.official_id = target_id
            session.add(gkg_link)
            existing_articles.add(gkg_link.article_id)
            articles_transferred += 1

    existing_attributions = {
        (r.project_id, r.role)
        for r in session.exec(
            select(ProjectOfficialAttribution).where(ProjectOfficialAttribution.official_id == target_id)
        )
    }
    attributions_transferred = 0
    attributions_deduped = 0
    for attr in session.exec(
        select(ProjectOfficialAttribution).where(ProjectOfficialAttribution.official_id == source_id)
    ):
        key = (attr.project_id, attr.role)
        if key in existing_attributions:
            session.delete(attr)
            attributions_deduped += 1
        else:
            attr.official_id = target_id
            session.add(attr)
            existing_attributions.add(key)
            attributions_transferred += 1

    # Flush deletions on unique-constrained tables before re-keying relations.
    session.flush()

    known_relation_keys = set(session.exec(select(OfficialRelation.relation_key)))
    source_relations = list(
        session.exec(
            select(OfficialRelation).where(
                (OfficialRelation.official_a_id == source_id) | (OfficialRelation.official_b_id == source_id)
            )
        )
    )
    relations_rekeyed = 0
    relations_withdrawn = 0
    for rel in source_relations:
        other_id = rel.official_b_id if rel.official_a_id == source_id else rel.official_a_id
        if other_id == target_id:
            rel.status = "withdrawn"
            rel.reason = rel.reason or "Withdrawn self-loop after official merge"
            rel.decided_at = now
            session.add(rel)
            relations_withdrawn += 1
            continue

        lo, hi = sorted((target_id, other_id))
        new_key = relation_key(lo, hi, rel.relation, rel.context_kind, rel.context_id)
        if new_key in known_relation_keys:
            rel.status = "withdrawn"
            rel.reason = rel.reason or "Withdrawn duplicate relation after official merge"
            rel.decided_at = now
            session.add(rel)
            relations_withdrawn += 1
            continue

        known_relation_keys.discard(rel.relation_key)
        rel.official_a_id = lo
        rel.official_b_id = hi
        rel.relation_key = new_key
        known_relation_keys.add(new_key)
        session.add(rel)
        relations_rekeyed += 1

    source.publication_status = "merged"
    source.merged_into_id = target_id
    source.active = False
    source.updated_at = now
    session.add(source)
    session.commit()

    return {
        "source_id": source_id,
        "target_id": target_id,
        "positions": positions_count,
        "office_moves": moves_count,
        "party_memberships": party_count,
        "activity_events": activity_count,
        "corrections": corrections_count,
        "alert_subscriptions": alerts_count,
        "education_records": edu_transferred,
        "education_deduped": edu_deduped,
        "curated_items": items_transferred,
        "curated_items_deduped": items_deduped,
        "gkg_articles": articles_transferred,
        "gkg_articles_deduped": articles_deduped,
        "government_projects": projects_count,
        "procurement_awards": awards_count,
        "election_results": election_results_count,
        "government_decisions": decisions_count,
        "legislative_bills": legislative_bills_count,
        "judicial_cases": judicial_cases_count,
        "diplomatic_engagements": diplomatic_engagements_count,
        "project_attributions": attributions_transferred,
        "project_attributions_deduped": attributions_deduped,
        "relations_rekeyed": relations_rekeyed,
        "relations_withdrawn": relations_withdrawn,
    }
