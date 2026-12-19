"""Permanent registry, extraction, and regulatory change monitoring for policies and regulations."""
from __future__ import annotations

import logging
import re
from collections import Counter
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
    POLICY_KINDS,
    POLICY_STATUSES,
    PROJECT_VERIFICATION_STATUSES,
    CuratedItem,
    Institution,
    PolicyRegulation,
    PublicDocument,
    Source,
    utcnow,
)
from app.people.normalize import fold_ascii, slugify

log = logging.getLogger("governance.policies")

_POLICY_UID_PREFIX = "GI-POL"
_VALID_POLICY_KINDS = frozenset(POLICY_KINDS)
_VALID_POLICY_STATUSES = frozenset(POLICY_STATUSES)
_VALID_VERIFICATION_STATUSES = frozenset(PROJECT_VERIFICATION_STATUSES)

_POLICY_DOC_KINDS = frozenset({"circular", "regulatory_notice", "consultation", "gazette"})

_REGULATOR_CUE_RE = re.compile(
    r"\b(?:cbn|central\s+bank\s+of\s+nigeria|nerc|nigerian\s+electricity\s+regulatory\s+commission|"
    r"ncc|nigerian\s+communications\s+commission|firs|federal\s+inland\s+revenue\s+service|"
    r"nafdac|securities\s+and\s+exchange\s+commission|sec\s+nigeria|pencom|naicom|ndic|"
    r"nmdpra|nuprc|fccpc|nitda|ndpc|nimasa|ncaa|son|bpp|dmo)\b",
    re.IGNORECASE,
)

_POLICY_SIGNAL_RE = re.compile(
    r"\b(?:circulars?|regulatory\s+orders?|tariff\s+orders?|tariffs?|pricing\s+rules?|"
    r"licensing\s+(?:rules?|frameworks?|guidelines?|requirements?)|guidelines?|exposure\s+drafts?|"
    r"public\s+consultations?|stakeholder\s+consultations?|tax\s+(?:policy|policies|circulars?|reforms?|orders?)|"
    r"fiscal\s+policy|monetary\s+policy|policy\s+(?:directives?|frameworks?|guidelines?|reforms?)|"
    r"national\s+policy|executive\s+policy|regulatory\s+(?:notices?|directives?|frameworks?|rules?)|"
    r"statutory\s+instruments?|gazetted\s+regulations?|capital\s+requirements?|cash\s+reserve\s+ratio|"
    r"withholding\s+tax|value\s+added\s+tax|\bmpr\b|\bcrr\b|\bmyto\b)\b",
    re.IGNORECASE,
)

_POLICY_KIND_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "consultation",
        re.compile(
            r"\b(?:exposure\s+drafts?|public\s+consultations?|stakeholder\s+consultations?|"
            r"call\s+for\s+comments?|draft\s+regulations?)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "tariff_pricing",
        re.compile(
            r"\b(?:tariffs?|myto|band\s+a|electricity\s+pricing|pricing\s+(?:rules?|orders?|reviews?|caps?)|"
            r"tariff\s+(?:orders?|hikes?|reviews?|adjustments?))\b",
            re.IGNORECASE,
        ),
    ),
    (
        "tax_fiscal",
        re.compile(
            r"\b(?:firs|tax\s+(?:policy|policies|circulars?|reforms?|exemptions?|orders?|rules?)|"
            r"fiscal\s+policy|withholding\s+tax|value\s+added\s+tax|\bvat\b|finance\s+act|"
            r"customs\s+duty|excise\s+duty)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "licensing_rule",
        re.compile(
            r"\b(?:licensing\s+(?:rules?|frameworks?|guidelines?|requirements?|regimes?)|"
            r"operating\s+licen[cs]es?|licen[cs]ing\s+of|spectrum\s+licen[cs]e|"
            r"imto\s+licen[cs]ing|mini[- ]grid\s+permit)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "monetary_circular",
        re.compile(
            r"\b(?:monetary\s+policy|monetary\s+circular|\bmpr\b|\bcrr\b|cash\s+reserve\s+ratio|"
            r"cbn\s+circular|forex\s+(?:circular|directive|rules?)|foreign\s+exchange\s+circular|"
            r"bureau\s+de\s+change|bdc\s+guidelines?|bank\s+recapitali[sz]ation)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "guideline",
        re.compile(
            r"\b(?:guidelines?|compliance\s+frameworks?|operational\s+standards?|code\s+of\s+conduct)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "national_policy",
        re.compile(
            r"\b(?:national\s+policy|national\s+strategy|national\s+framework)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "executive_policy",
        re.compile(
            r"\b(?:executive\s+policy|presidential\s+policy|federal\s+policy\s+directive)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "regulatory_order",
        re.compile(
            r"\b(?:regulatory\s+orders?|regulatory\s+notices?|regulatory\s+directives?|"
            r"statutory\s+orders?|circulars?|orders?\s+no\.?)\b",
            re.IGNORECASE,
        ),
    ),
)

_REF_CODE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b((?:CBN|FPR|BSD|TED|OFISD|NERC|NCC|SEC|FIRS|NAFDAC|PENCOM|FCCPC)/[A-Z0-9/.-]{3,35})\b"),
    re.compile(r"\b(?:Circular|Order|Directive|Ref\.?)\s*(?:No\.?|Code)?\s*[:#]?\s*([A-Z0-9]{2,}[/-][A-Z0-9/.-]{2,30})\b"),
)

_POLICY_STATUS_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("repealed", re.compile(r"\b(?:repeal(?:s|ed)|rescind(?:s|ed)|revok(?:es|ed))\b", re.IGNORECASE)),
    ("withdrawn", re.compile(r"\b(?:withdrawn|withdraws?)\b", re.IGNORECASE)),
    ("suspended", re.compile(r"\b(?:suspend(?:s|ed)|on\s+hold|stay\s+of\s+execution)\b", re.IGNORECASE)),
    ("amended", re.compile(r"\b(?:amend(?:s|ed)|revis(?:es|ed)|modifi(?:es|ed)|supersed(?:es|ed))\b", re.IGNORECASE)),
    ("consultation", re.compile(r"\b(?:exposure\s+draft|public\s+consultation|call\s+for\s+comments?|draft\s+for\s+comments?)\b", re.IGNORECASE)),
    ("effective", re.compile(r"\b(?:takes?\s+effect|effective\s+immediately|comes?\s+into\s+(?:effect|force)|now\s+in\s+force|issued\s+(?:a\s+)?circular)\b", re.IGNORECASE)),
    ("approved", re.compile(r"\b(?:approv(?:es|ed)|gazetted|enacted)\b", re.IGNORECASE)),
)

_STAKEHOLDER_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("Commercial banks, fintechs, BDCs, and payment service operators", re.compile(r"\b(?:banks?|banking|fintech|imto|bdc|payment\s+service|microfinance|cbn)\b", re.IGNORECASE)),
    ("Electricity distribution/generation companies (DisCos/GenCos) and power consumers", re.compile(r"\b(?:nerc|disco|genco|electricity|tariff|band\s+a|power\s+consumers?|mini[- ]grid)\b", re.IGNORECASE)),
    ("Telecommunications operators, licensees, and subscribers", re.compile(r"\b(?:ncc|telecom|mno|isp|spectrum|subscribers?|broadband)\b", re.IGNORECASE)),
    ("Taxpayers, corporate entities, SMEs, and revenue authorities", re.compile(r"\b(?:firs|taxpayers?|withholding\s+tax|vat|corporates?|smes?|businesses)\b", re.IGNORECASE)),
    ("Capital market operators, listed companies, and investors", re.compile(r"\b(?:securities\s+and\s+exchange|capital\s+market|brokers?|issuers?|investors?)\b", re.IGNORECASE)),
    ("Pharmaceutical/food manufacturers, importers, and consumers", re.compile(r"\b(?:nafdac|pharma|drug|food|manufacturers?|importers?)\b", re.IGNORECASE)),
    ("Petroleum/gas licensees, marketers, and energy consumers", re.compile(r"\b(?:nmdpra|nuprc|petroleum|oil\s+and\s+gas|marketers?|pms)\b", re.IGNORECASE)),
)

_WHY_IT_MATTERS_BY_KIND: dict[str, str] = {
    "monetary_circular": "Adjusts monetary, liquidity, or foreign-exchange rules governing Nigeria's financial system.",
    "tariff_pricing": "Alters regulated tariff structures, pricing benchmarks, or cost-recovery rules for consumers and operators.",
    "tax_fiscal": "Modifies tax compliance obligations, statutory rates, or public revenue administration.",
    "licensing_rule": "Updates market entry criteria, licensing eligibility, or statutory operating permit conditions.",
    "guideline": "Establishes operational compliance standards and supervisory expectations for regulated entities.",
    "consultation": "Opens a formal public consultation period allowing stakeholders to shape final regulatory rules.",
    "national_policy": "Sets a national policy framework guiding federal/state institutions and sector participants.",
    "executive_policy": "Issues an executive policy mandate directing implementation across government agencies.",
    "regulatory_order": "Enforces binding regulatory obligations and compliance rules within the sector.",
}

_WHO_FALLBACK_BY_SECTOR: dict[str, str] = {
    "finance": "Regulated financial institutions, corporate borrowers, and financial service users.",
    "energy_power": "Power and energy licensees, industrial off-takers, and end-user consumers.",
    "technology_digital": "Telecommunications/digital operators, licensees, and subscribers.",
    "education_health": "Healthcare, pharmaceutical, education providers, and consumers.",
    "transport": "Transport/aviation/maritime operators and passengers.",
    "trade": "Importers, exporters, manufacturers, and consumers.",
}

_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")
_CHANGE_VERB_RE = re.compile(
    r"\b(?:approv|direct|order|introduc|amend|increas|reduc|requir|mandat|revis|ban|suspend|licen|establish|cap|adjust|exempt)\w*\b",
    re.IGNORECASE,
)


def generate_policy_uid(session: Session, year: int | None = None) -> str:
    """Allocate the next unique canonical policy UID (``GI-POL-{year}-{seq:04d}``)."""
    return next_prefixed_uid(session, PolicyRegulation, _POLICY_UID_PREFIX, year=year)


def upsert_policy_regulation(
    session: Session,
    *,
    title: str,
    policy_kind: str = "regulatory_order",
    regulator_institution_id: int | None = None,
    region_id: int | None = None,
    document_id: int | None = None,
    replaces_policy_id: int | None = None,
    sector: str = "general",
    reference_code: str | None = None,
    status: str = "proposed",
    announced_on: date | None = None,
    effective_on: date | None = None,
    what_changed: str | None = None,
    why_it_matters: str | None = None,
    who_is_affected: str | None = None,
    outstanding_requirements: str | None = None,
    summary: str | None = None,
    verification_status: str = "official_claim",
    source_name: str = "Official Regulator",
    source_url: str | None = None,
    followup_days: int = 30,
) -> tuple[PolicyRegulation, bool]:
    """Create or idempotently update a ``PolicyRegulation`` by slug, reference_code, or ``(normalized_title, announced_on)``."""
    clean_title = clean_whitespace(title)
    if not clean_title:
        raise ValueError("Policy title must not be empty.")

    norm_kind = (policy_kind or "regulatory_order").strip().lower()
    if norm_kind not in _VALID_POLICY_KINDS:
        raise ValueError(f"Unsupported policy_kind: {policy_kind!r}")

    norm_status = (status or "proposed").strip().lower()
    if norm_status not in _VALID_POLICY_STATUSES:
        raise ValueError(f"Unsupported policy status: {status!r}")

    norm_verification = (verification_status or "official_claim").strip().lower()
    if norm_verification not in _VALID_VERIFICATION_STATUSES:
        raise ValueError(f"Unsupported verification_status: {verification_status!r}")

    clean_sector = (sector or "general").strip().lower() or "general"
    clean_ref = clean_whitespace(reference_code) or None
    clean_source_name = clean_whitespace(source_name) or "Official Regulator"
    clean_source_url = source_url.strip() if isinstance(source_url, str) and source_url.strip() else None
    clean_what = what_changed.strip() if isinstance(what_changed, str) and what_changed.strip() else None
    clean_why = why_it_matters.strip() if isinstance(why_it_matters, str) and why_it_matters.strip() else None
    clean_who = who_is_affected.strip() if isinstance(who_is_affected, str) and who_is_affected.strip() else None
    clean_outstanding = (
        outstanding_requirements.strip()
        if isinstance(outstanding_requirements, str) and outstanding_requirements.strip()
        else None
    )
    clean_summary = summary.strip() if isinstance(summary, str) and summary.strip() else None

    target_slug = slugify(clean_title)[:120].strip("-") or "policy"
    existing = session.exec(
        select(PolicyRegulation).where(PolicyRegulation.slug == target_slug)
    ).first()

    if existing is None and clean_ref is not None:
        ref_stmt = select(PolicyRegulation).where(PolicyRegulation.reference_code == clean_ref)
        if regulator_institution_id is not None:
            ref_stmt = ref_stmt.where(
                PolicyRegulation.regulator_institution_id == regulator_institution_id
            )
        existing = session.exec(ref_stmt).first()

    if existing is None:
        norm_title = normalize_title_key(clean_title)
        date_stmt = select(PolicyRegulation).where(
            PolicyRegulation.announced_on.is_(None)
            if announced_on is None
            else PolicyRegulation.announced_on == announced_on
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
                existing.announced_on.year
                if existing.announced_on is not None
                else (announced_on.year if announced_on is not None else now.year)
            )
            existing.canonical_uid = generate_policy_uid(session, year=uid_year)

        fillable: dict[str, Any] = {
            "regulator_institution_id": regulator_institution_id,
            "region_id": region_id,
            "document_id": document_id,
            "replaces_policy_id": replaces_policy_id,
            "reference_code": clean_ref,
            "announced_on": announced_on,
            "effective_on": effective_on,
            "what_changed": clean_what,
            "why_it_matters": clean_why,
            "who_is_affected": clean_who,
            "outstanding_requirements": clean_outstanding,
            "summary": clean_summary,
            "source_url": clean_source_url,
        }
        for field_name, incoming_val in fillable.items():
            if incoming_val in (None, ""):
                continue
            if getattr(existing, field_name) in (None, ""):
                setattr(existing, field_name, incoming_val)

        if existing.source_name == "Official Regulator" and clean_source_name != "Official Regulator":
            existing.source_name = clean_source_name
        if existing.next_followup_at is None:
            existing.next_followup_at = now + timedelta(days=safe_followup_days)
        if existing.last_verified_at is None:
            existing.last_verified_at = now
        existing.updated_at = now
        session.add(existing)
        session.flush()
        return existing, False

    uid_year = announced_on.year if announced_on is not None else now.year
    policy = PolicyRegulation(
        canonical_uid=generate_policy_uid(session, year=uid_year),
        slug=unique_slug(session, PolicyRegulation, clean_title, fallback="policy"),
        title=clean_title,
        policy_kind=norm_kind,
        regulator_institution_id=regulator_institution_id,
        region_id=region_id,
        document_id=document_id,
        replaces_policy_id=replaces_policy_id,
        sector=clean_sector,
        reference_code=clean_ref,
        status=norm_status,
        announced_on=announced_on,
        effective_on=effective_on,
        what_changed=clean_what,
        why_it_matters=clean_why,
        who_is_affected=clean_who,
        outstanding_requirements=clean_outstanding,
        summary=clean_summary,
        verification_status=norm_verification,
        publication_status="verified",
        source_name=clean_source_name,
        source_url=clean_source_url,
        last_verified_at=now,
        next_followup_at=now + timedelta(days=safe_followup_days),
        created_at=now,
        updated_at=now,
    )
    session.add(policy)
    session.flush()
    return policy, True


def _classify_policy_kind(text: str, *, doc_kind: str | None = None) -> str | None:
    hay = fold_ascii(text or "")
    has_signal = bool(_POLICY_SIGNAL_RE.search(hay))
    has_regulator = bool(_REGULATOR_CUE_RE.search(hay))
    if not has_signal and doc_kind not in _POLICY_DOC_KINDS:
        return None
    if not has_signal and doc_kind in _POLICY_DOC_KINDS and not has_regulator:
        # Official circular/regulatory_notice/consultation documents still qualify even without explicit acronym
        if doc_kind == "consultation":
            return "consultation"
        if doc_kind in {"circular", "regulatory_notice"}:
            return "regulatory_order"
        return None

    for kind, pattern in _POLICY_KIND_RULES:
        if pattern.search(hay):
            return kind
    if doc_kind == "consultation":
        return "consultation"
    if doc_kind in {"circular", "regulatory_notice"}:
        return "regulatory_order"
    return "regulatory_order" if (has_signal and has_regulator) else None


def _extract_reference_code(text: str) -> str | None:
    for pattern in _REF_CODE_PATTERNS:
        match = pattern.search(text or "")
        if match:
            return match.group(1).strip()
    return None


def _infer_policy_status(text: str, policy_kind: str) -> str:
    hay = fold_ascii(text or "")
    for status, pattern in _POLICY_STATUS_RULES:
        if pattern.search(hay):
            return status
    if policy_kind == "consultation":
        return "consultation"
    if policy_kind in {"monetary_circular", "regulatory_order", "tariff_pricing", "guideline"}:
        return "effective"
    return "proposed"


def _derive_what_changed(title: str, body: str) -> str:
    text = clean_whitespace(body)
    if text:
        for sentence in _SENTENCE_SPLIT_RE.split(text):
            sent = sentence.strip()
            if len(sent) >= 25 and _CHANGE_VERB_RE.search(sent):
                return sent[:300]
        if len(text) >= 20:
            return text[:300]
    return clean_whitespace(title)[:300]


def _derive_why_it_matters(policy_kind: str, sector: str, regulator_name: str | None) -> str:
    base = _WHY_IT_MATTERS_BY_KIND.get(
        policy_kind,
        "Establishes updated regulatory rules and compliance obligations.",
    )
    if regulator_name:
        return f"Issued by {regulator_name}. {base}"
    if sector and sector not in {"general", "governance"}:
        return f"Impacts Nigeria's {sector.replace('_', ' ')} sector. {base}"
    return base


def _derive_who_is_affected(text: str, sector: str) -> str:
    matched_groups: list[str] = []
    for label, pattern in _STAKEHOLDER_RULES:
        if pattern.search(text or ""):
            matched_groups.append(label)
    if matched_groups:
        return "; ".join(matched_groups[:2])
    return _WHO_FALLBACK_BY_SECTOR.get(
        sector,
        "Regulated sector operators, public agencies, and affected citizens.",
    )


def _match_regulator_institution(
    institutions: list[Institution],
    text: str,
    *,
    source_name: str = "",
    fallback_institution_id: int | None = None,
) -> Institution | None:
    hay_lower = fold_ascii(text or "").lower()
    exclude = (
        frozenset({"SEC"})
        if "state executive council" in hay_lower and "securities and exchange" not in hay_lower
        else frozenset()
    )
    matched = match_institution(
        institutions,
        text,
        source_name=source_name,
        exclude_acronyms=exclude,
    )
    if matched is not None:
        return matched
    if fallback_institution_id is not None:
        for inst in institutions:
            if inst.id == fallback_institution_id:
                return inst
    return None


def extract_policies_from_documents_and_items(
    session: Session,
    *,
    limit: int = 100,
) -> dict[str, Any]:
    """Deterministically extract policies, circulars, tariffs, tax, and licensing rules from documents and items."""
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

    existing_policies = list(session.exec(select(PolicyRegulation)))
    existing_doc_ids = {p.document_id for p in existing_policies if p.document_id is not None}
    existing_urls = {
        p.source_url.strip()
        for p in existing_policies
        if isinstance(p.source_url, str) and p.source_url.strip()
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
        body_snippet = clean_whitespace(doc.summary or doc.raw_text or "")[:1800]
        full_text = f"{title} {body_snippet}".strip()

        policy_kind = _classify_policy_kind(full_text, doc_kind=doc.doc_kind)
        if policy_kind is None:
            continue

        clean_url = (doc.url or "").strip() or None
        if (doc.id is not None and doc.id in existing_doc_ids) or (
            clean_url is not None and clean_url in existing_urls
        ):
            skipped += 1
            continue

        src = sources_by_id.get(doc.source_id) if doc.source_id is not None else None
        source_name = src.name if src is not None else "Official Regulator"
        regulator = _match_regulator_institution(
            institutions,
            full_text,
            source_name=source_name,
            fallback_institution_id=doc.institution_id,
        )
        sector = classify_governance_sector(full_text, default="general")
        status = _infer_policy_status(full_text, policy_kind)
        ref_code = _extract_reference_code(full_text)

        policy, was_created = upsert_policy_regulation(
            session,
            title=title,
            policy_kind=policy_kind,
            regulator_institution_id=regulator.id if regulator is not None else None,
            region_id=doc.region_id,
            document_id=doc.id,
            sector=sector,
            reference_code=ref_code,
            status=status,
            announced_on=doc.published_on,
            effective_on=doc.effective_on,
            what_changed=_derive_what_changed(title, body_snippet),
            why_it_matters=_derive_why_it_matters(
                policy_kind,
                sector,
                regulator.name if regulator is not None else None,
            ),
            who_is_affected=_derive_who_is_affected(full_text, sector),
            summary=(doc.summary or body_snippet[:400]) or None,
            verification_status="verified_documentary",
            source_name=source_name,
            source_url=clean_url,
            followup_days=30,
        )
        if policy.document_id is not None:
            existing_doc_ids.add(policy.document_id)
        if policy.source_url:
            existing_urls.add(policy.source_url)

        if was_created:
            created += 1
        else:
            skipped += 1

    for item, source in item_rows:
        scanned += 1
        title = clean_whitespace(item.title)[:300]
        summary_text = clean_whitespace(item.summary or "")[:1500]
        full_text = f"{title} {summary_text}".strip()

        policy_kind = _classify_policy_kind(full_text)
        if policy_kind is None:
            continue

        clean_url = (item.url or "").strip() or None
        if clean_url is not None and clean_url in existing_urls:
            skipped += 1
            continue

        regulator = _match_regulator_institution(
            institutions,
            full_text,
            source_name=source.name,
        )
        sector = classify_governance_sector(full_text, default="general")
        status = _infer_policy_status(full_text, policy_kind)
        ref_code = _extract_reference_code(full_text)
        event_dt = item.published_at or item.fetched_at
        announced_on = event_dt.date() if event_dt is not None else None

        policy, was_created = upsert_policy_regulation(
            session,
            title=title,
            policy_kind=policy_kind,
            regulator_institution_id=regulator.id if regulator is not None else None,
            sector=sector,
            reference_code=ref_code,
            status=status,
            announced_on=announced_on,
            what_changed=_derive_what_changed(title, summary_text),
            why_it_matters=_derive_why_it_matters(
                policy_kind,
                sector,
                regulator.name if regulator is not None else None,
            ),
            who_is_affected=_derive_who_is_affected(full_text, sector),
            summary=summary_text[:400] or None,
            verification_status="official_claim",
            source_name=source.name,
            source_url=clean_url,
            followup_days=30,
        )
        if policy.source_url:
            existing_urls.add(policy.source_url)

        if was_created:
            created += 1
        else:
            skipped += 1

    session.commit()
    return {"scanned": scanned, "created": created, "skipped": skipped}


def regulatory_change_monitor(
    session: Session,
    *,
    sector: str | None = None,
    regulator_slug: str | None = None,
    status: str | None = None,
) -> dict[str, Any]:
    """Return summary counts and verified ``PolicyRegulation`` records with regulator metadata."""
    stmt = select(PolicyRegulation).where(PolicyRegulation.publication_status == "verified")

    if sector and sector.strip():
        stmt = stmt.where(PolicyRegulation.sector == sector.strip().lower())
    if status and status.strip():
        stmt = stmt.where(PolicyRegulation.status == status.strip().lower())

    if regulator_slug and regulator_slug.strip():
        reg_inst = session.exec(
            select(Institution).where(Institution.slug == regulator_slug.strip().lower())
        ).first()
        if reg_inst is None or reg_inst.id is None:
            return {
                "total": 0,
                "by_status": {},
                "by_policy_kind": {},
                "by_sector": {},
                "policies": [],
            }
        stmt = stmt.where(PolicyRegulation.regulator_institution_id == reg_inst.id)

    policies = list(
        session.exec(
            stmt.order_by(
                PolicyRegulation.announced_on.desc(),  # type: ignore[union-attr]
                PolicyRegulation.effective_on.desc(),  # type: ignore[union-attr]
                PolicyRegulation.created_at.desc(),  # type: ignore[union-attr]
                PolicyRegulation.id.desc(),  # type: ignore[union-attr]
            )
        )
    )

    regulator_ids = {
        p.regulator_institution_id
        for p in policies
        if p.regulator_institution_id is not None
    }
    regulators_by_id: dict[int, Institution] = {}
    if regulator_ids:
        for inst in session.exec(
            select(Institution).where(Institution.id.in_(regulator_ids))  # type: ignore[union-attr]
        ):
            if inst.id is not None:
                regulators_by_id[inst.id] = inst

    status_counts = Counter(p.status for p in policies)
    kind_counts = Counter(p.policy_kind for p in policies)
    sector_counts = Counter(p.sector for p in policies)

    serialized: list[dict[str, Any]] = []
    for policy in policies:
        reg = (
            regulators_by_id.get(policy.regulator_institution_id)
            if policy.regulator_institution_id is not None
            else None
        )
        serialized.append(
            {
                "id": policy.id,
                "canonical_uid": policy.canonical_uid,
                "slug": policy.slug,
                "title": policy.title,
                "policy_kind": policy.policy_kind,
                "sector": policy.sector,
                "status": policy.status,
                "reference_code": policy.reference_code,
                "announced_on": policy.announced_on.isoformat() if policy.announced_on else None,
                "effective_on": policy.effective_on.isoformat() if policy.effective_on else None,
                "what_changed": policy.what_changed,
                "why_it_matters": policy.why_it_matters,
                "who_is_affected": policy.who_is_affected,
                "outstanding_requirements": policy.outstanding_requirements,
                "summary": policy.summary,
                "verification_status": policy.verification_status,
                "source_name": policy.source_name,
                "source_url": policy.source_url,
                "document_id": policy.document_id,
                "regulator_institution_id": policy.regulator_institution_id,
                "regulator": (
                    {
                        "id": reg.id,
                        "slug": reg.slug,
                        "name": reg.name,
                        "kind": reg.kind,
                        "website": reg.website,
                    }
                    if reg is not None
                    else None
                ),
            }
        )

    return {
        "total": len(serialized),
        "by_status": dict(sorted(status_counts.items())),
        "by_policy_kind": dict(sorted(kind_counts.items())),
        "by_sector": dict(sorted(sector_counts.items())),
        "policies": serialized,
    }
