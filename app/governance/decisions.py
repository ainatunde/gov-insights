"""Permanent registry, extraction, and follow-up tracking for Nigerian executive/cabinet decisions."""
from __future__ import annotations

import logging
import re
from datetime import date, timedelta
from typing import Any

from sqlmodel import Session, select

from app.governance._helpers import (
    classify_governance_sector,
    clean_whitespace,
    match_institution,
    next_prefixed_uid,
    normalize_title_key,
    unique_slug,
)
from app.models import (
    DECISION_IMPLEMENTATION_STATUSES,
    DECISION_KINDS,
    PROJECT_VERIFICATION_STATUSES,
    CuratedItem,
    GovernmentDecision,
    Institution,
    PublicDocument,
    Source,
    utcnow,
)
from app.people.normalize import fold_ascii, slugify

log = logging.getLogger("governance.decisions")

_DECISION_UID_PREFIX = "GI-DEC"
_VALID_DECISION_KINDS = frozenset(DECISION_KINDS)
_VALID_IMPLEMENTATION_STATUSES = frozenset(DECISION_IMPLEMENTATION_STATUSES)
_VALID_VERIFICATION_STATUSES = frozenset(PROJECT_VERIFICATION_STATUSES)

_DECISION_CLASSIFICATION_RULES: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    (
        "executive_order",
        "The Presidency",
        re.compile(r"\b(?:executive\s+orders?|presidential\s+orders?)\b", re.IGNORECASE),
    ),
    (
        "presidential_directive",
        "The Presidency",
        re.compile(
            r"\b(?:presidential\s+directives?|president\s+(?:has\s+)?direct(?:s|ed))\b",
            re.IGNORECASE,
        ),
    ),
    (
        "nec_resolution",
        "National Economic Council",
        re.compile(
            r"\b(?:national\s+economic\s+council|nec\s+(?:resolv(?:es|ed)|resolution|approv(?:es|ed)|endors(?:es|ed)|direct(?:s|ed)))\b",
            re.IGNORECASE,
        ),
    ),
    (
        "sec_approval",
        "State Executive Council",
        re.compile(
            r"\b(?:state\s+executive\s+council|state\s+exec(?:utive)?\s+council\s+(?:approv(?:es|ed)|ratifi(?:es|ed)))\b",
            re.IGNORECASE,
        ),
    ),
    (
        "fec_approval",
        "Federal Executive Council",
        re.compile(
            r"\b(?:federal\s+executive\s+council|fec\s+(?:approv(?:es|ed)|approval|clears?|cleared|ratifi(?:es|ed)|gives?\s+nod))\b",
            re.IGNORECASE,
        ),
    ),
)

_AUTHORITY_BY_KIND: dict[str, str] = {
    "fec_approval": "Federal Executive Council",
    "sec_approval": "State Executive Council",
    "nec_resolution": "National Economic Council",
    "presidential_directive": "The Presidency",
    "executive_order": "The Presidency",
    "legislative_resolution": "National Assembly",
    "circular": "Federal Government",
    "regulatory_ruling": "Regulatory Authority",
}

_STATUS_INFERENCE_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("reversed", re.compile(r"\b(?:revers(?:es|ed)|rescind(?:s|ed)|revok(?:es|ed)|repeal(?:s|ed))\b", re.IGNORECASE)),
    ("suspended", re.compile(r"\b(?:suspend(?:s|ed)|halted|put\s+on\s+hold|frozen)\b", re.IGNORECASE)),
    ("amended", re.compile(r"\b(?:amend(?:s|ed)|modifi(?:es|ed)|revis(?:es|ed))\b", re.IGNORECASE)),
    ("implemented", re.compile(r"\b(?:fully\s+implemented|completed\s+implementation|operationali[sz]ed)\b", re.IGNORECASE)),
    ("in_implementation", re.compile(r"\b(?:implementation\s+(?:underway|begins?|commenced)|now\s+in\s+effect)\b", re.IGNORECASE)),
    ("directive_issued", re.compile(r"\b(?:directive\s+issued|executive\s+order\s+(?:signed|issued)|gazetted)\b", re.IGNORECASE)),
)


def generate_decision_uid(session: Session, year: int | None = None) -> str:
    """Allocate the next unique canonical decision UID (``GI-DEC-{year}-{seq:04d}``)."""
    return next_prefixed_uid(session, GovernmentDecision, _DECISION_UID_PREFIX, year=year)


def upsert_government_decision(
    session: Session,
    *,
    title: str,
    decision_kind: str = "fec_approval",
    announcing_authority: str = "Federal Executive Council",
    institution_id: int | None = None,
    region_id: int | None = None,
    official_id: int | None = None,
    document_id: int | None = None,
    project_id: int | None = None,
    sector: str = "governance",
    decision_date: date | None = None,
    effective_on: date | None = None,
    implementation_status: str = "announced",
    implementation_requirements: str | None = None,
    summary: str | None = None,
    administration_label: str | None = None,
    verification_status: str = "official_claim",
    source_name: str = "Official Record",
    source_url: str | None = None,
    followup_days: int = 30,
) -> tuple[GovernmentDecision, bool]:
    """Create or idempotently update a ``GovernmentDecision`` by slug or ``(normalized_title, decision_date)``."""
    clean_title = clean_whitespace(title)
    if not clean_title:
        raise ValueError("Decision title must not be empty.")

    norm_kind = (decision_kind or "fec_approval").strip().lower()
    if norm_kind not in _VALID_DECISION_KINDS:
        raise ValueError(f"Unsupported decision_kind: {decision_kind!r}")

    norm_status = (implementation_status or "announced").strip().lower()
    if norm_status not in _VALID_IMPLEMENTATION_STATUSES:
        raise ValueError(f"Unsupported implementation_status: {implementation_status!r}")

    norm_verification = (verification_status or "official_claim").strip().lower()
    if norm_verification not in _VALID_VERIFICATION_STATUSES:
        raise ValueError(f"Unsupported verification_status: {verification_status!r}")

    clean_authority = clean_whitespace(announcing_authority) or _AUTHORITY_BY_KIND.get(
        norm_kind, "Federal Executive Council"
    )
    clean_sector = (sector or "governance").strip().lower() or "governance"
    clean_source_name = clean_whitespace(source_name) or "Official Record"
    clean_source_url = source_url.strip() if isinstance(source_url, str) and source_url.strip() else None
    clean_reqs = (
        implementation_requirements.strip()
        if isinstance(implementation_requirements, str) and implementation_requirements.strip()
        else None
    )
    clean_summary = summary.strip() if isinstance(summary, str) and summary.strip() else None
    clean_admin = (
        administration_label.strip()
        if isinstance(administration_label, str) and administration_label.strip()
        else None
    )

    target_slug = slugify(clean_title)[:120].strip("-") or "decision"
    existing = session.exec(
        select(GovernmentDecision).where(GovernmentDecision.slug == target_slug)
    ).first()

    if existing is None:
        norm_title = normalize_title_key(clean_title)
        date_stmt = select(GovernmentDecision).where(
            GovernmentDecision.decision_date.is_(None)
            if decision_date is None
            else GovernmentDecision.decision_date == decision_date
        )
        for cand in session.exec(date_stmt):
            if normalize_title_key(cand.title) == norm_title:
                existing = cand
                break

    now = utcnow()
    safe_followup_days = max(1, int(followup_days))

    if existing is not None:
        if not existing.canonical_uid:
            uid_year = (
                existing.decision_date.year
                if existing.decision_date is not None
                else (decision_date.year if decision_date is not None else now.year)
            )
            existing.canonical_uid = generate_decision_uid(session, year=uid_year)

        fillable: dict[str, Any] = {
            "institution_id": institution_id,
            "region_id": region_id,
            "official_id": official_id,
            "document_id": document_id,
            "project_id": project_id,
            "decision_date": decision_date,
            "effective_on": effective_on,
            "implementation_requirements": clean_reqs,
            "summary": clean_summary,
            "administration_label": clean_admin,
            "source_url": clean_source_url,
        }
        for field_name, incoming_val in fillable.items():
            if incoming_val in (None, ""):
                continue
            if getattr(existing, field_name) in (None, ""):
                setattr(existing, field_name, incoming_val)

        if existing.source_name == "Official Record" and clean_source_name != "Official Record":
            existing.source_name = clean_source_name
        if existing.next_followup_at is None:
            existing.next_followup_at = now + timedelta(days=safe_followup_days)
        if existing.last_verified_at is None:
            existing.last_verified_at = now
        existing.updated_at = now
        session.add(existing)
        session.flush()
        return existing, False

    uid_year = decision_date.year if decision_date is not None else now.year
    decision = GovernmentDecision(
        canonical_uid=generate_decision_uid(session, year=uid_year),
        slug=unique_slug(session, GovernmentDecision, clean_title, fallback="decision"),
        title=clean_title,
        decision_kind=norm_kind,
        announcing_authority=clean_authority,
        institution_id=institution_id,
        region_id=region_id,
        official_id=official_id,
        document_id=document_id,
        project_id=project_id,
        sector=clean_sector,
        decision_date=decision_date,
        effective_on=effective_on,
        implementation_status=norm_status,
        implementation_requirements=clean_reqs,
        summary=clean_summary,
        administration_label=clean_admin,
        verification_status=norm_verification,
        publication_status="verified",
        source_name=clean_source_name,
        source_url=clean_source_url,
        last_verified_at=now,
        next_followup_at=now + timedelta(days=safe_followup_days),
        created_at=now,
        updated_at=now,
    )
    session.add(decision)
    session.flush()
    return decision, True


def _classify_decision(text: str) -> tuple[str, str] | None:
    hay = fold_ascii(text or "")
    for kind, authority, pattern in _DECISION_CLASSIFICATION_RULES:
        if pattern.search(hay):
            return kind, authority
    return None


def _infer_decision_status(text: str, decision_kind: str) -> str:
    hay = fold_ascii(text or "")
    for status, pattern in _STATUS_INFERENCE_RULES:
        if pattern.search(hay):
            return status
    if decision_kind in {"executive_order", "presidential_directive"}:
        return "directive_issued"
    return "announced"


def _match_decision_institution(
    institutions: list[Institution],
    text: str,
    *,
    source_name: str = "",
    fallback_institution_id: int | None = None,
) -> int | None:
    hay_lower = fold_ascii(text or "").lower()
    exclude = frozenset({"SEC"}) if "state executive council" in hay_lower else frozenset()
    matched = match_institution(
        institutions,
        text,
        source_name=source_name,
        exclude_acronyms=exclude,
    )
    if matched is not None and matched.id is not None:
        return matched.id
    return fallback_institution_id


def extract_decisions_from_documents_and_items(
    session: Session,
    *,
    limit: int = 100,
) -> dict[str, Any]:
    """Deterministically scan verified PublicDocuments and CuratedItems for executive/cabinet decisions."""
    if limit <= 0:
        return {"scanned": 0, "created": 0, "skipped": 0}

    institutions = sorted(
        list(session.exec(select(Institution).where(Institution.active == True))),  # noqa: E712
        key=lambda inst: len(inst.name or ""),
        reverse=True,
    )
    sources_by_id = {
        src.id: src
        for src in session.exec(select(Source))
        if src.id is not None
    }

    existing_decisions = list(session.exec(select(GovernmentDecision)))
    existing_doc_ids = {d.document_id for d in existing_decisions if d.document_id is not None}
    existing_urls = {
        d.source_url.strip()
        for d in existing_decisions
        if isinstance(d.source_url, str) and d.source_url.strip()
    }

    docs = list(
        session.exec(
            select(PublicDocument)
            .where(PublicDocument.publication_status == "verified")
            .order_by(
                PublicDocument.published_on.desc(),  # type: ignore[union-attr]
                PublicDocument.created_at.desc(),  # type: ignore[union-attr]
                PublicDocument.id.desc(),  # type: ignore[union-attr]
            )
            .limit(limit)
        )
    )
    item_rows = list(
        session.exec(
            select(CuratedItem, Source)
            .join(Source, CuratedItem.source_id == Source.id)
            .order_by(
                CuratedItem.published_at.desc(),  # type: ignore[union-attr]
                CuratedItem.fetched_at.desc(),  # type: ignore[union-attr]
                CuratedItem.id.desc(),  # type: ignore[union-attr]
            )
            .limit(limit)
        )
    )

    scanned = 0
    created = 0
    skipped = 0

    for doc in docs:
        scanned += 1
        title = clean_whitespace(doc.title)[:300]
        body_snippet = clean_whitespace(doc.summary or doc.raw_text or "")[:1500]
        full_text = f"{title} {body_snippet}".strip()
        classified = _classify_decision(full_text)
        if classified is None:
            continue

        clean_url = (doc.url or "").strip() or None
        if (doc.id is not None and doc.id in existing_doc_ids) or (
            clean_url is not None and clean_url in existing_urls
        ):
            skipped += 1
            continue

        decision_kind, authority = classified
        src = sources_by_id.get(doc.source_id) if doc.source_id is not None else None
        source_name = src.name if src is not None else "Official Record"
        inst_id = _match_decision_institution(
            institutions,
            full_text,
            source_name=source_name,
            fallback_institution_id=doc.institution_id,
        )
        sector = classify_governance_sector(full_text, default="governance")
        status = _infer_decision_status(full_text, decision_kind)

        dec, was_created = upsert_government_decision(
            session,
            title=title,
            decision_kind=decision_kind,
            announcing_authority=authority,
            institution_id=inst_id,
            region_id=doc.region_id,
            document_id=doc.id,
            sector=sector,
            decision_date=doc.published_on,
            effective_on=doc.effective_on,
            implementation_status=status,
            summary=(doc.summary or body_snippet[:400]) or None,
            verification_status="verified_documentary",
            source_name=source_name,
            source_url=clean_url,
            followup_days=30,
        )
        if dec.document_id is not None:
            existing_doc_ids.add(dec.document_id)
        if dec.source_url:
            existing_urls.add(dec.source_url)

        if was_created:
            created += 1
        else:
            skipped += 1

    for item, source in item_rows:
        scanned += 1
        title = clean_whitespace(item.title)[:300]
        summary_text = clean_whitespace(item.summary or "")[:1200]
        full_text = f"{title} {summary_text}".strip()
        classified = _classify_decision(full_text)
        if classified is None:
            continue

        clean_url = (item.url or "").strip() or None
        if clean_url is not None and clean_url in existing_urls:
            skipped += 1
            continue

        decision_kind, authority = classified
        inst_id = _match_decision_institution(
            institutions,
            full_text,
            source_name=source.name,
        )
        sector = classify_governance_sector(full_text, default="governance")
        status = _infer_decision_status(full_text, decision_kind)
        event_dt = item.published_at or item.fetched_at
        decision_date = event_dt.date() if event_dt is not None else None

        dec, was_created = upsert_government_decision(
            session,
            title=title,
            decision_kind=decision_kind,
            announcing_authority=authority,
            institution_id=inst_id,
            sector=sector,
            decision_date=decision_date,
            implementation_status=status,
            summary=summary_text[:400] or None,
            verification_status="official_claim",
            source_name=source.name,
            source_url=clean_url,
            followup_days=30,
        )
        if dec.source_url:
            existing_urls.add(dec.source_url)

        if was_created:
            created += 1
        else:
            skipped += 1

    session.commit()
    return {"scanned": scanned, "created": created, "skipped": skipped}


def record_decision_followup(
    session: Session,
    decision_id: int,
    *,
    new_status: str | None = None,
    note: str = "",
    source_name: str = "",
    source_url: str | None = None,
) -> GovernmentDecision:
    """Record a follow-up check on a decision without conflating silence with non-implementation."""
    decision = session.get(GovernmentDecision, decision_id)
    if decision is None:
        raise ValueError(f"GovernmentDecision {decision_id} not found.")

    if new_status is not None:
        norm_status = new_status.strip().lower()
        if norm_status:
            if norm_status not in _VALID_IMPLEMENTATION_STATUSES:
                raise ValueError(f"Unsupported implementation_status: {new_status!r}")
            decision.implementation_status = norm_status

    now = utcnow()
    decision.last_verified_at = now
    decision.next_followup_at = now + timedelta(days=30)
    decision.updated_at = now

    clean_source_name = clean_whitespace(source_name)
    if clean_source_name and decision.source_name in {"", "Official Record"}:
        decision.source_name = clean_source_name

    clean_source_url = source_url.strip() if isinstance(source_url, str) and source_url.strip() else None
    if clean_source_url and not decision.source_url:
        decision.source_url = clean_source_url

    clean_note = clean_whitespace(note)
    if clean_note:
        suffix = f" ({clean_source_name})" if clean_source_name else ""
        entry = f"[{now.date().isoformat()}] {clean_note}{suffix}"
        existing_reqs = (decision.implementation_requirements or "").strip()
        if entry not in existing_reqs:
            decision.implementation_requirements = (
                f"{existing_reqs}\n{entry}" if existing_reqs else entry
            )

    session.add(decision)
    session.flush()
    return decision
