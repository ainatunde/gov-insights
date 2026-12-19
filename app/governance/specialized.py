"""Specialized governance registries: legislation, judiciary, audit findings, diplomacy, and indicators."""
from __future__ import annotations

import logging
import math
import re
from collections import defaultdict
from datetime import date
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
    AUDIT_FINDING_KINDS,
    AUDIT_FOLLOWUP_STATUSES,
    AUDIT_OVERSIGHT_BODIES,
    BILL_CHAMBERS,
    BILL_STAGES,
    DIPLOMATIC_ENGAGEMENT_KINDS,
    JUDICIAL_CASE_KINDS,
    JUDICIAL_DISPOSITIONS,
    PUBLICATION_STATUSES,
    AdminRegion,
    AuditFinding,
    CuratedItem,
    DiplomaticEngagement,
    Institution,
    JudicialCase,
    LegislativeBill,
    PublicDocument,
    RegionalIndicator,
    Source,
    utcnow,
)
from app.people.normalize import fold_ascii, slugify

log = logging.getLogger("governance.specialized")

_BILL_UID_PREFIX = "GI-BILL"
_CASE_UID_PREFIX = "GI-CASE"
_AUDIT_UID_PREFIX = "GI-AUD"
_DIPLOMATIC_UID_PREFIX = "GI-DIP"

_VALID_BILL_CHAMBERS = frozenset(BILL_CHAMBERS)
_VALID_BILL_STAGES = frozenset(BILL_STAGES)
_VALID_CASE_KINDS = frozenset(JUDICIAL_CASE_KINDS)
_VALID_DISPOSITIONS = frozenset(JUDICIAL_DISPOSITIONS)
_VALID_OVERSIGHT_BODIES = frozenset(AUDIT_OVERSIGHT_BODIES)
_VALID_FINDING_KINDS = frozenset(AUDIT_FINDING_KINDS)
_VALID_FOLLOWUP_STATUSES = frozenset(AUDIT_FOLLOWUP_STATUSES)
_VALID_DIPLOMATIC_KINDS = frozenset(DIPLOMATIC_ENGAGEMENT_KINDS)
_VALID_PUBLICATION_STATUSES = frozenset(PUBLICATION_STATUSES)

_BILL_ACTIVE_STAGE_ORDER: dict[str, int] = {
    stage: idx
    for idx, stage in enumerate(
        (
            "introduced",
            "first_reading",
            "second_reading",
            "committee",
            "public_hearing",
            "third_reading",
            "passed",
            "assented",
        )
    )
}

_NON_AGREEMENT_DIPLOMATIC_KINDS = frozenset(
    {"state_visit", "ministerial_meeting", "summit", "trade_delegation"}
)

# Strict judicial safeguard markers
_ALLEGATION_ONLY_RE = re.compile(
    r"\b(?:alleged(?:ly)?|arraign(?:s|ed|ment)?|charged|indicted|efcc\s+probe|suspects?)\b",
    re.IGNORECASE,
)
_JUDGMENT_CITATION_RE = re.compile(
    r"(?:\bjudgment\b|\b(?:sc|ca|fhc|nicn)/|\bappeal\s+dismissed\b|\bupheld\b|\bstruck\s+out\b)",
    re.IGNORECASE,
)

# Strict diplomatic safeguard markers
_SIGNED_TREATY_RE = re.compile(
    r"\b(?:signed\s+(?:a\s+|the\s+)?(?:bilateral\s+|multilateral\s+)?(?:treaty|agreement|pact|accord|"
    r"convention|protocol|mou|memorandum\s+of\s+understanding)|treaty\s+signed|agreement\s+signed|"
    r"ratifi(?:ed|cation)\s+(?:of\s+)?(?:the\s+)?(?:treaty|agreement|convention|protocol)|"
    r"binding\s+(?:treaty|agreement))\b",
    re.IGNORECASE,
)

# Extraction regexes
_BILL_NUMBER_RE = re.compile(
    r"\b((?:SB|HB|HR|S)\.?\s*\d{1,5}(?:\s*/\s*\d{2,4})?)\b",
    re.IGNORECASE,
)
_BILL_SIGNAL_RE = re.compile(
    r"\b(?:bill\s+for\s+an\s+act|amendment\s+bill|appropriation\s+bill|finance\s+bill|"
    r"tax\s+reform\s+bill|electoral\s+(?:act\s+)?(?:amendment\s+)?bill|first\s+reading|"
    r"second\s+reading|third\s+reading|presidential\s+assent|assented\s+to\s+by\s+(?:the\s+)?president|"
    r"scales?\s+(?:second|third)\s+reading|"
    r"(?:senate|house\s+of\s+representatives|national\s+assembly|state\s+(?:house\s+of\s+)?assembly)\s+"
    r"(?:passes?|pass|introduces?|introduced|reads?|considers?)\s+[\w\s,'-]{0,60}\bbill\b)\b",
    re.IGNORECASE,
)
_BILL_STAGE_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("assented", re.compile(r"\b(?:assented\s+to|presidential\s+assent|signed\s+into\s+law)\b", re.IGNORECASE)),
    ("withdrawn", re.compile(r"\b(?:bill\s+withdrawn|withdrawn\s+from\s+consideration)\b", re.IGNORECASE)),
    ("lapsed", re.compile(r"\b(?:bill\s+lapsed)\b", re.IGNORECASE)),
    (
        "passed",
        re.compile(
            r"\b(?:passed\s+(?:the\s+)?(?:bill|by\s+the\s+senate|by\s+the\s+house|third\s+reading)|"
            r"(?:senate|house)\s+passes)\b",
            re.IGNORECASE,
        ),
    ),
    ("third_reading", re.compile(r"\b(?:third\s+reading|3rd\s+reading)\b", re.IGNORECASE)),
    ("public_hearing", re.compile(r"\bpublic\s+hearing\b", re.IGNORECASE)),
    ("committee", re.compile(r"\b(?:referred\s+to\s+(?:the\s+)?committee|committee\s+(?:stage|report))\b", re.IGNORECASE)),
    ("second_reading", re.compile(r"\b(?:second\s+reading|2nd\s+reading|scales?\s+second\s+reading)\b", re.IGNORECASE)),
    ("first_reading", re.compile(r"\b(?:first\s+reading|1st\s+reading)\b", re.IGNORECASE)),
)

_SUIT_NUMBER_RE = re.compile(
    r"\b((?:SC|CA|FHC|NICN|CCT|FCTHC)/[A-Z0-9/.-]{2,35})\b",
    re.IGNORECASE,
)
_COURT_CUE_RE = re.compile(
    r"\b(?:supreme\s+court|court\s+of\s+appeal|federal\s+high\s+court|national\s+industrial\s+court|"
    r"election\s+petition\s+tribunal|high\s+court\s+of\s+the\s+fct)\b",
    re.IGNORECASE,
)
_JUDICIAL_OUTCOME_CUE_RE = re.compile(
    r"(?:\b(?:judgment|ruling|suit\s+no\.?|originating\s+summons|deliver(?:s|ed)\s+judgment|"
    r"appeal\s+dismissed|upheld|struck\s+out|set\s+aside|nullified)\b|\b(?:sc|ca|fhc|nicn)/)",
    re.IGNORECASE,
)

_AUDIT_SIGNAL_RE = re.compile(
    r"\b(?:auditor[- ]general|oaugf|public\s+accounts\s+committee|\bpac\b|"
    r"audit\s+(?:report|query|queries|finding|findings|indictment)|"
    r"unaccounted\s+(?:funds|expenditure|monies)|irregular\s+expenditure|virement\s+violation)\b",
    re.IGNORECASE,
)
_NGN_AMOUNT_RE = re.compile(
    r"(?:NGN|₦|\bN)\s*([0-9][0-9,]*(?:\.[0-9]+)?)\s*(trillion|billion|million|thousand)?\b",
    re.IGNORECASE,
)
_YEAR_RE = re.compile(r"\b(20[0-3]\d|199\d)\b")

_DIPLOMATIC_SIGNAL_RE = re.compile(
    r"\b(?:bilateral\s+(?:agreement|treaty|talks|summit|meeting|cooperation|pact|memorandum|mou)|"
    r"multilateral\s+(?:agreement|summit|treaty|convention|protocol)|"
    r"state\s+visit|presidential\s+visit|official\s+visit|ministerial\s+meeting|trade\s+delegation|"
    r"diplomatic\s+(?:mission|engagement|ties)|ecowas\s+summit|african\s+union\s+summit|"
    r"un\s+general\s+assembly|focac|g20\s+summit|joint\s+commission)\b",
    re.IGNORECASE,
)

_COUNTRY_CODE_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("CN", re.compile(r"\b(?:china|chinese|beijing|focac)\b", re.IGNORECASE)),
    ("US", re.compile(r"\b(?:united\s+states|u\.s\.a?\.|usa|washington|usaid)\b", re.IGNORECASE)),
    ("GB", re.compile(r"\b(?:united\s+kingdom|britain|british|london|\buk\b)\b", re.IGNORECASE)),
    ("FR", re.compile(r"\b(?:france|french|paris)\b", re.IGNORECASE)),
    ("DE", re.compile(r"\b(?:germany|german|berlin)\b", re.IGNORECASE)),
    ("IN", re.compile(r"\b(?:india|indian|new\s+delhi)\b", re.IGNORECASE)),
    ("AE", re.compile(r"\b(?:united\s+arab\s+emirates|uae|abu\s+dhabi|dubai)\b", re.IGNORECASE)),
    ("SA", re.compile(r"\b(?:saudi\s+arabia|riyadh)\b", re.IGNORECASE)),
    ("ZA", re.compile(r"\b(?:south\s+africa|pretoria|johannesburg)\b", re.IGNORECASE)),
    ("GH", re.compile(r"\b(?:ghana|accra)\b", re.IGNORECASE)),
    ("BR", re.compile(r"\b(?:brazil|brasilia)\b", re.IGNORECASE)),
    ("JP", re.compile(r"\b(?:japan|japanese|tokyo|jica)\b", re.IGNORECASE)),
    ("TR", re.compile(r"\b(?:turkey|turkiye|ankara)\b", re.IGNORECASE)),
    ("QA", re.compile(r"\b(?:qatar|doha)\b", re.IGNORECASE)),
    ("KE", re.compile(r"\b(?:kenya|nairobi)\b", re.IGNORECASE)),
    ("MA", re.compile(r"\b(?:morocco|rabat)\b", re.IGNORECASE)),
    ("RU", re.compile(r"\b(?:russia|russian|moscow)\b", re.IGNORECASE)),
)


def generate_bill_uid(session: Session, year: int | None = None) -> str:
    """Allocate the next unique canonical legislative bill UID (``GI-BILL-YYYY-NNNN``)."""
    return next_prefixed_uid(session, LegislativeBill, _BILL_UID_PREFIX, year=year)


def generate_case_uid(session: Session, year: int | None = None) -> str:
    """Allocate the next unique canonical judicial case UID (``GI-CASE-YYYY-NNNN``)."""
    return next_prefixed_uid(session, JudicialCase, _CASE_UID_PREFIX, year=year)


def generate_audit_uid(session: Session, year: int | None = None) -> str:
    """Allocate the next unique canonical audit finding UID (``GI-AUD-YYYY-NNNN``)."""
    return next_prefixed_uid(session, AuditFinding, _AUDIT_UID_PREFIX, year=year)


def generate_diplomatic_uid(session: Session, year: int | None = None) -> str:
    """Allocate the next unique canonical diplomatic engagement UID (``GI-DIP-YYYY-NNNN``)."""
    return next_prefixed_uid(session, DiplomaticEngagement, _DIPLOMATIC_UID_PREFIX, year=year)


def _validate_enum(value: str | None, default: str, allowed: frozenset[str], field_name: str) -> str:
    norm = (value or default).strip().lower()
    if norm not in allowed:
        raise ValueError(f"Unsupported {field_name}: {value!r}")
    return norm


def _clean_optional_str(value: str | None) -> str | None:
    if isinstance(value, str):
        cleaned = value.strip()
        return cleaned or None
    return None


def _fill_missing_fields(existing: Any, fillable: dict[str, Any]) -> None:
    for field_name, incoming_val in fillable.items():
        if incoming_val in (None, ""):
            continue
        if getattr(existing, field_name) in (None, ""):
            setattr(existing, field_name, incoming_val)


def _find_by_title_and_date(
    session: Session,
    model: type[Any],
    norm_title: str,
    date_col: Any,
    target_date: date | None,
) -> Any | None:
    stmt = select(model).where(
        date_col.is_(None) if target_date is None else date_col == target_date
    )
    for cand in session.exec(stmt):
        if normalize_title_key(cand.title) == norm_title:
            return cand
    return None


def upsert_legislative_bill(
    session: Session,
    *,
    title: str,
    bill_number: str | None = None,
    chamber: str = "senate",
    sponsor_official_id: int | None = None,
    committee_institution_id: int | None = None,
    region_id: int | None = None,
    document_id: int | None = None,
    stage: str = "introduced",
    introduced_on: date | None = None,
    last_action_on: date | None = None,
    assented_on: date | None = None,
    sector: str = "governance",
    summary: str | None = None,
    publication_status: str = "verified",
    source_name: str = "National Assembly",
    source_url: str | None = None,
) -> tuple[LegislativeBill, bool]:
    """Create or idempotently update a ``LegislativeBill`` by slug, bill_number, or ``(normalized_title, introduced_on)``."""
    clean_title = clean_whitespace(title)
    if not clean_title:
        raise ValueError("LegislativeBill title must not be empty.")

    norm_chamber = _validate_enum(chamber, "senate", _VALID_BILL_CHAMBERS, "chamber")
    norm_stage = _validate_enum(stage, "introduced", _VALID_BILL_STAGES, "stage")
    norm_pub = _validate_enum(
        publication_status, "verified", _VALID_PUBLICATION_STATUSES, "publication_status"
    )
    clean_bill_number = clean_whitespace(bill_number).upper() or None
    clean_sector = (sector or "governance").strip().lower() or "governance"
    clean_source_name = clean_whitespace(source_name) or "National Assembly"
    clean_source_url = _clean_optional_str(source_url)
    clean_summary = _clean_optional_str(summary)

    target_slug = slugify(clean_title)[:120].strip("-") or "bill"
    existing = session.exec(
        select(LegislativeBill).where(LegislativeBill.slug == target_slug)
    ).first()

    if existing is None and clean_bill_number is not None:
        norm_num_key = re.sub(r"[^A-Z0-9]+", "", clean_bill_number)
        for cand in session.exec(
            select(LegislativeBill).where(LegislativeBill.bill_number.is_not(None))  # type: ignore[union-attr]
        ):
            cand_key = re.sub(r"[^A-Z0-9]+", "", (cand.bill_number or "").upper())
            if cand_key and cand_key == norm_num_key and cand.chamber == norm_chamber:
                existing = cand
                break

    if existing is None:
        existing = _find_by_title_and_date(
            session,
            LegislativeBill,
            normalize_title_key(clean_title),
            LegislativeBill.introduced_on,
            introduced_on,
        )

    now = utcnow()
    if existing is not None:
        if not existing.canonical_uid:
            ref_date = (
                existing.introduced_on
                or existing.assented_on
                or introduced_on
                or assented_on
            )
            existing.canonical_uid = generate_bill_uid(
                session, year=ref_date.year if ref_date is not None else now.year
            )

        _fill_missing_fields(
            existing,
            {
                "bill_number": clean_bill_number,
                "sponsor_official_id": sponsor_official_id,
                "committee_institution_id": committee_institution_id,
                "region_id": region_id,
                "document_id": document_id,
                "introduced_on": introduced_on,
                "last_action_on": last_action_on,
                "assented_on": assented_on,
                "summary": clean_summary,
                "source_url": clean_source_url,
            },
        )
        cur_rank = _BILL_ACTIVE_STAGE_ORDER.get(existing.stage, -1)
        new_rank = _BILL_ACTIVE_STAGE_ORDER.get(norm_stage, -1)
        if new_rank > cur_rank or (
            norm_stage in {"withdrawn", "lapsed"} and existing.stage != "assented"
        ):
            existing.stage = norm_stage
        if last_action_on is not None and (
            existing.last_action_on is None or last_action_on > existing.last_action_on
        ):
            existing.last_action_on = last_action_on
        if existing.source_name == "National Assembly" and clean_source_name != "National Assembly":
            existing.source_name = clean_source_name
        existing.updated_at = now
        session.add(existing)
        session.flush()
        return existing, False

    ref_date = introduced_on or assented_on or last_action_on
    bill = LegislativeBill(
        canonical_uid=generate_bill_uid(
            session, year=ref_date.year if ref_date is not None else now.year
        ),
        slug=unique_slug(session, LegislativeBill, clean_title, fallback="bill"),
        bill_number=clean_bill_number,
        title=clean_title,
        chamber=norm_chamber,
        sponsor_official_id=sponsor_official_id,
        committee_institution_id=committee_institution_id,
        region_id=region_id,
        document_id=document_id,
        stage=norm_stage,
        introduced_on=introduced_on,
        last_action_on=last_action_on,
        assented_on=assented_on,
        sector=clean_sector,
        summary=clean_summary,
        publication_status=norm_pub,
        source_name=clean_source_name,
        source_url=clean_source_url,
        created_at=now,
        updated_at=now,
    )
    session.add(bill)
    session.flush()
    return bill, True


def _apply_judicial_judgment_safeguard(
    title: str,
    summary: str | None,
    requested_is_published_judgment: bool,
) -> bool:
    if not requested_is_published_judgment:
        return False
    combined = fold_ascii(f"{title} {summary or ''}")
    has_allegation = bool(_ALLEGATION_ONLY_RE.search(combined))
    has_judgment_citation = bool(_JUDGMENT_CITATION_RE.search(combined))
    if has_allegation and not has_judgment_citation:
        return False
    return True


def upsert_judicial_case(
    session: Session,
    *,
    title: str,
    suit_number: str | None = None,
    case_kind: str = "constitutional",
    court_institution_id: int | None = None,
    region_id: int | None = None,
    presiding_judge_id: int | None = None,
    document_id: int | None = None,
    parties_summary: str | None = None,
    disposition_status: str = "hearing",
    filed_on: date | None = None,
    decided_on: date | None = None,
    is_published_judgment: bool = False,
    summary: str | None = None,
    publication_status: str = "verified",
    source_name: str = "Court Record",
    source_url: str | None = None,
) -> tuple[JudicialCase, bool]:
    """Create or idempotently update a ``JudicialCase``, enforcing the allegation-vs-judgment safeguard."""
    clean_title = clean_whitespace(title)
    if not clean_title:
        raise ValueError("JudicialCase title must not be empty.")

    norm_kind = _validate_enum(case_kind, "constitutional", _VALID_CASE_KINDS, "case_kind")
    norm_disp = _validate_enum(
        disposition_status, "hearing", _VALID_DISPOSITIONS, "disposition_status"
    )
    norm_pub = _validate_enum(
        publication_status, "verified", _VALID_PUBLICATION_STATUSES, "publication_status"
    )
    clean_suit = clean_whitespace(suit_number).upper() or None
    clean_parties = _clean_optional_str(parties_summary)
    clean_summary = _clean_optional_str(summary)
    clean_source_name = clean_whitespace(source_name) or "Court Record"
    clean_source_url = _clean_optional_str(source_url)

    safe_is_published = _apply_judicial_judgment_safeguard(
        clean_title,
        clean_summary,
        bool(is_published_judgment),
    )

    target_slug = slugify(clean_title)[:120].strip("-") or "case"
    existing = session.exec(
        select(JudicialCase).where(JudicialCase.slug == target_slug)
    ).first()

    if existing is None and clean_suit is not None:
        suit_key = re.sub(r"\s+", "", clean_suit)
        for cand in session.exec(
            select(JudicialCase).where(JudicialCase.suit_number.is_not(None))  # type: ignore[union-attr]
        ):
            if re.sub(r"\s+", "", (cand.suit_number or "").upper()) == suit_key:
                existing = cand
                break

    if existing is None:
        ref_date = decided_on or filed_on
        existing = _find_by_title_and_date(
            session,
            JudicialCase,
            normalize_title_key(clean_title),
            JudicialCase.decided_on if decided_on is not None else JudicialCase.filed_on,
            ref_date,
        )

    now = utcnow()
    if existing is not None:
        if not existing.canonical_uid:
            ref_date = existing.decided_on or existing.filed_on or decided_on or filed_on
            existing.canonical_uid = generate_case_uid(
                session, year=ref_date.year if ref_date is not None else now.year
            )
        _fill_missing_fields(
            existing,
            {
                "suit_number": clean_suit,
                "court_institution_id": court_institution_id,
                "region_id": region_id,
                "presiding_judge_id": presiding_judge_id,
                "document_id": document_id,
                "parties_summary": clean_parties,
                "filed_on": filed_on,
                "decided_on": decided_on,
                "summary": clean_summary,
                "source_url": clean_source_url,
            },
        )
        if safe_is_published:
            existing.is_published_judgment = True
        elif not _apply_judicial_judgment_safeguard(
            existing.title, existing.summary, existing.is_published_judgment
        ):
            existing.is_published_judgment = False
        if existing.source_name == "Court Record" and clean_source_name != "Court Record":
            existing.source_name = clean_source_name
        existing.updated_at = now
        session.add(existing)
        session.flush()
        return existing, False

    ref_date = decided_on or filed_on
    case = JudicialCase(
        canonical_uid=generate_case_uid(
            session, year=ref_date.year if ref_date is not None else now.year
        ),
        slug=unique_slug(session, JudicialCase, clean_title, fallback="case"),
        suit_number=clean_suit,
        title=clean_title,
        case_kind=norm_kind,
        court_institution_id=court_institution_id,
        region_id=region_id,
        presiding_judge_id=presiding_judge_id,
        document_id=document_id,
        parties_summary=clean_parties,
        disposition_status=norm_disp,
        filed_on=filed_on,
        decided_on=decided_on,
        is_published_judgment=safe_is_published,
        summary=clean_summary,
        publication_status=norm_pub,
        source_name=clean_source_name,
        source_url=clean_source_url,
        created_at=now,
        updated_at=now,
    )
    session.add(case)
    session.flush()
    return case, True


def upsert_audit_finding(
    session: Session,
    *,
    title: str,
    oversight_body: str = "oaugf",
    institution_id: int | None = None,
    project_id: int | None = None,
    procurement_award_id: int | None = None,
    document_id: int | None = None,
    fiscal_year: int | None = None,
    amount_ngn: float | None = None,
    finding_kind: str = "reported_finding",
    followup_status: str = "awaiting_followup",
    report_date: date | None = None,
    summary: str | None = None,
    publication_status: str = "verified",
    source_name: str = "Office of the Auditor-General for the Federation",
    source_url: str | None = None,
) -> tuple[AuditFinding, bool]:
    """Create or idempotently update an ``AuditFinding`` by slug or ``(normalized_title, fiscal_year/report_date)``."""
    clean_title = clean_whitespace(title)
    if not clean_title:
        raise ValueError("AuditFinding title must not be empty.")

    norm_body = _validate_enum(oversight_body, "oaugf", _VALID_OVERSIGHT_BODIES, "oversight_body")
    norm_kind = _validate_enum(
        finding_kind, "reported_finding", _VALID_FINDING_KINDS, "finding_kind"
    )
    norm_followup = _validate_enum(
        followup_status, "awaiting_followup", _VALID_FOLLOWUP_STATUSES, "followup_status"
    )
    norm_pub = _validate_enum(
        publication_status, "verified", _VALID_PUBLICATION_STATUSES, "publication_status"
    )
    clean_summary = _clean_optional_str(summary)
    clean_source_name = (
        clean_whitespace(source_name) or "Office of the Auditor-General for the Federation"
    )
    clean_source_url = _clean_optional_str(source_url)
    clean_amount = (
        float(amount_ngn)
        if amount_ngn is not None and math.isfinite(float(amount_ngn)) and float(amount_ngn) >= 0
        else None
    )

    target_slug = slugify(clean_title)[:120].strip("-") or "audit-finding"
    existing = session.exec(
        select(AuditFinding).where(AuditFinding.slug == target_slug)
    ).first()

    if existing is None:
        norm_title = normalize_title_key(clean_title)
        if fiscal_year is not None:
            for cand in session.exec(
                select(AuditFinding).where(AuditFinding.fiscal_year == fiscal_year)
            ):
                if normalize_title_key(cand.title) == norm_title:
                    existing = cand
                    break
        if existing is None:
            existing = _find_by_title_and_date(
                session,
                AuditFinding,
                norm_title,
                AuditFinding.report_date,
                report_date,
            )

    now = utcnow()
    if existing is not None:
        if not existing.canonical_uid:
            uid_year = (
                existing.fiscal_year
                or (existing.report_date.year if existing.report_date is not None else None)
                or fiscal_year
                or (report_date.year if report_date is not None else now.year)
            )
            existing.canonical_uid = generate_audit_uid(session, year=uid_year)
        _fill_missing_fields(
            existing,
            {
                "institution_id": institution_id,
                "project_id": project_id,
                "procurement_award_id": procurement_award_id,
                "document_id": document_id,
                "fiscal_year": fiscal_year,
                "amount_ngn": clean_amount,
                "report_date": report_date,
                "summary": clean_summary,
                "source_url": clean_source_url,
            },
        )
        if (
            existing.source_name == "Office of the Auditor-General for the Federation"
            and clean_source_name != "Office of the Auditor-General for the Federation"
        ):
            existing.source_name = clean_source_name
        existing.updated_at = now
        session.add(existing)
        session.flush()
        return existing, False

    uid_year = (
        fiscal_year
        or (report_date.year if report_date is not None else now.year)
    )
    finding = AuditFinding(
        canonical_uid=generate_audit_uid(session, year=uid_year),
        slug=unique_slug(session, AuditFinding, clean_title, fallback="audit-finding"),
        title=clean_title,
        oversight_body=norm_body,
        institution_id=institution_id,
        project_id=project_id,
        procurement_award_id=procurement_award_id,
        document_id=document_id,
        fiscal_year=fiscal_year,
        amount_ngn=clean_amount,
        finding_kind=norm_kind,
        followup_status=norm_followup,
        report_date=report_date,
        summary=clean_summary,
        publication_status=norm_pub,
        source_name=clean_source_name,
        source_url=clean_source_url,
        created_at=now,
        updated_at=now,
    )
    session.add(finding)
    session.flush()
    return finding, True


def _apply_diplomatic_binding_safeguard(
    engagement_kind: str,
    title: str,
    summary: str | None,
    requested_is_binding: bool,
) -> bool:
    if not requested_is_binding:
        return False
    if engagement_kind in _NON_AGREEMENT_DIPLOMATIC_KINDS:
        combined = fold_ascii(f"{title} {summary or ''}")
        if not _SIGNED_TREATY_RE.search(combined):
            return False
    return True


def upsert_diplomatic_engagement(
    session: Session,
    *,
    title: str,
    engagement_kind: str = "bilateral_agreement",
    partner_institution_id: int | None = None,
    partner_country_code: str | None = None,
    lead_official_id: int | None = None,
    project_id: int | None = None,
    document_id: int | None = None,
    engaged_on: date | None = None,
    is_binding_agreement: bool = False,
    summary: str | None = None,
    publication_status: str = "verified",
    source_name: str = "Ministry of Foreign Affairs",
    source_url: str | None = None,
) -> tuple[DiplomaticEngagement, bool]:
    """Create or idempotently update a ``DiplomaticEngagement``, separating non-binding visits from signed treaties."""
    clean_title = clean_whitespace(title)
    if not clean_title:
        raise ValueError("DiplomaticEngagement title must not be empty.")

    norm_kind = _validate_enum(
        engagement_kind, "bilateral_agreement", _VALID_DIPLOMATIC_KINDS, "engagement_kind"
    )
    norm_pub = _validate_enum(
        publication_status, "verified", _VALID_PUBLICATION_STATUSES, "publication_status"
    )
    clean_country = (
        partner_country_code.strip().upper()[:8]
        if isinstance(partner_country_code, str) and partner_country_code.strip()
        else None
    )
    clean_summary = _clean_optional_str(summary)
    clean_source_name = clean_whitespace(source_name) or "Ministry of Foreign Affairs"
    clean_source_url = _clean_optional_str(source_url)

    safe_binding = _apply_diplomatic_binding_safeguard(
        norm_kind,
        clean_title,
        clean_summary,
        bool(is_binding_agreement),
    )

    target_slug = slugify(clean_title)[:120].strip("-") or "diplomatic-engagement"
    existing = session.exec(
        select(DiplomaticEngagement).where(DiplomaticEngagement.slug == target_slug)
    ).first()

    if existing is None:
        existing = _find_by_title_and_date(
            session,
            DiplomaticEngagement,
            normalize_title_key(clean_title),
            DiplomaticEngagement.engaged_on,
            engaged_on,
        )

    now = utcnow()
    if existing is not None:
        if not existing.canonical_uid:
            ref_date = existing.engaged_on or engaged_on
            existing.canonical_uid = generate_diplomatic_uid(
                session, year=ref_date.year if ref_date is not None else now.year
            )
        _fill_missing_fields(
            existing,
            {
                "partner_institution_id": partner_institution_id,
                "partner_country_code": clean_country,
                "lead_official_id": lead_official_id,
                "project_id": project_id,
                "document_id": document_id,
                "engaged_on": engaged_on,
                "summary": clean_summary,
                "source_url": clean_source_url,
            },
        )
        if safe_binding:
            existing.is_binding_agreement = True
        elif not _apply_diplomatic_binding_safeguard(
            existing.engagement_kind, existing.title, existing.summary, existing.is_binding_agreement
        ):
            existing.is_binding_agreement = False
        if (
            existing.source_name == "Ministry of Foreign Affairs"
            and clean_source_name != "Ministry of Foreign Affairs"
        ):
            existing.source_name = clean_source_name
        existing.updated_at = now
        session.add(existing)
        session.flush()
        return existing, False

    engagement = DiplomaticEngagement(
        canonical_uid=generate_diplomatic_uid(
            session, year=engaged_on.year if engaged_on is not None else now.year
        ),
        slug=unique_slug(session, DiplomaticEngagement, clean_title, fallback="diplomatic-engagement"),
        title=clean_title,
        engagement_kind=norm_kind,
        partner_institution_id=partner_institution_id,
        partner_country_code=clean_country,
        lead_official_id=lead_official_id,
        project_id=project_id,
        document_id=document_id,
        engaged_on=engaged_on,
        is_binding_agreement=safe_binding,
        summary=clean_summary,
        publication_status=norm_pub,
        source_name=clean_source_name,
        source_url=clean_source_url,
        created_at=now,
        updated_at=now,
    )
    session.add(engagement)
    session.flush()
    return engagement, True


def _extract_bill_fields(text: str, doc_kind: str | None) -> dict[str, Any] | None:
    hay = fold_ascii(text)
    bill_num_match = _BILL_NUMBER_RE.search(hay)
    has_signal = bool(_BILL_SIGNAL_RE.search(hay))
    if doc_kind != "bill" and not (has_signal or (bill_num_match and "bill" in hay.lower())):
        return None

    bill_number = (
        re.sub(r"\s+", " ", bill_num_match.group(1)).upper()
        if bill_num_match is not None
        else None
    )
    hay_lower = hay.lower()
    if re.search(r"\b(?:state\s+house\s+of\s+assembly|state\s+assembly|house\s+of\s+assembly)\b", hay_lower):
        chamber = "state_assembly"
    elif re.search(r"\bjoint\s+(?:session|sitting|committee)|harmonization\s+committee\b", hay_lower):
        chamber = "joint"
    elif re.search(r"\b(?:house\s+of\s+representatives|green\s+chamber|hb\.?\s*\d+)\b", hay_lower):
        chamber = "house_of_reps"
    else:
        chamber = "senate"

    stage = "introduced"
    for candidate_stage, pattern in _BILL_STAGE_RULES:
        if pattern.search(hay):
            stage = candidate_stage
            break

    return {
        "bill_number": bill_number,
        "chamber": chamber,
        "stage": stage,
        "sector": classify_governance_sector(hay, default="governance"),
    }


def _extract_judicial_fields(text: str, doc_kind: str | None) -> dict[str, Any] | None:
    hay = fold_ascii(text)
    suit_match = _SUIT_NUMBER_RE.search(hay)
    has_court = bool(_COURT_CUE_RE.search(hay))
    has_outcome = bool(_JUDICIAL_OUTCOME_CUE_RE.search(hay))
    if doc_kind != "court_ruling" and not (suit_match or (has_court and has_outcome)):
        return None

    suit_number = suit_match.group(1).upper() if suit_match is not None else None
    hay_lower = hay.lower()
    if re.search(r"\b(?:election|electoral|tribunal|inec|governorship|senatorial)\b", hay_lower):
        case_kind = "electoral"
    elif re.search(r"\b(?:judicial\s+review|certiorari|mandamus|ultra\s+vires)\b", hay_lower):
        case_kind = "judicial_review"
    elif re.search(r"\b(?:constitutional|constitution|attorney[- ]general|fundamental\s+rights|supreme\s+court)\b", hay_lower):
        case_kind = "constitutional"
    elif re.search(r"\b(?:cbn|nerc|ncc|firs|nafdac|sec|fccpc|nicn|industrial\s+court|regulatory)\b", hay_lower):
        case_kind = "regulatory"
    elif re.search(r"\b(?:contract|procurement|tax|revenue|customs|commercial|concession)\b", hay_lower):
        case_kind = "public_commercial"
    else:
        case_kind = "administrative"

    has_judgment = bool(_JUDGMENT_CITATION_RE.search(hay))
    has_allegation = bool(_ALLEGATION_ONLY_RE.search(hay))

    if re.search(r"\bstruck\s+out\b", hay_lower):
        disposition_status = "struck_out"
    elif re.search(r"\b(?:on\s+appeal|appealed\s+to|notice\s+of\s+appeal)\b", hay_lower):
        disposition_status = "on_appeal"
    elif re.search(r"\b(?:supreme\s+court|final\s+judgment|appeal\s+dismissed)\b", hay_lower) and has_judgment:
        disposition_status = "final_disposition"
    elif has_judgment:
        disposition_status = "judgment_delivered"
    elif re.search(r"\bjudgment\s+reserved\b", hay_lower):
        disposition_status = "judgment_reserved"
    elif re.search(r"\b(?:suit\s+filed|originating\s+summons|filed\s+a\s+suit)\b", hay_lower):
        disposition_status = "filed"
    else:
        disposition_status = "hearing"

    is_published = bool(has_judgment and (not has_allegation or has_judgment))
    return {
        "suit_number": suit_number,
        "case_kind": case_kind,
        "disposition_status": disposition_status,
        "is_published_judgment": is_published,
    }


def _parse_ngn_amount(text: str) -> float | None:
    match = _NGN_AMOUNT_RE.search(text)
    if match is None:
        return None
    raw_num = match.group(1).replace(",", "")
    try:
        base = float(raw_num)
    except ValueError:
        return None
    scale_word = (match.group(2) or "").lower()
    multiplier = {
        "trillion": 1_000_000_000_000.0,
        "billion": 1_000_000_000.0,
        "million": 1_000_000.0,
        "thousand": 1_000.0,
    }.get(scale_word, 1.0)
    val = base * multiplier
    return val if math.isfinite(val) and val > 0 else None


def _extract_audit_fields(text: str, doc_kind: str | None, fallback_year: int | None) -> dict[str, Any] | None:
    hay = fold_ascii(text)
    if doc_kind != "audit_report" and not _AUDIT_SIGNAL_RE.search(hay):
        return None

    hay_lower = hay.lower()
    if re.search(r"\b(?:oaugf|auditor[- ]general)\b", hay_lower):
        oversight_body = "oaugf"
    elif re.search(r"\b(?:public\s+accounts\s+committee|\bpac\b)\b", hay_lower):
        oversight_body = "pac"
    elif re.search(r"\b(?:senate\s+(?:committee|probe)|house\s+(?:committee|probe)|national\s+assembly\s+(?:probe|investigation))\b", hay_lower):
        oversight_body = "legislative_investigation"
    elif re.search(r"\b(?:efcc|icpc|bpp|regulator|sanction)\b", hay_lower):
        oversight_body = "regulator_enforcement"
    else:
        oversight_body = "other"

    if re.search(r"\bpac\s+recommendation|public\s+accounts\s+committee\s+recommend\b", hay_lower):
        finding_kind = "pac_recommendation"
    elif re.search(r"\b(?:formal\s+determination|surcharge|ordered\s+to\s+refund|indict(?:s|ed))\b", hay_lower):
        finding_kind = "formal_determination"
    elif re.search(r"\b(?:ministry\s+responded|management\s+response|government\s+response)\b", hay_lower):
        finding_kind = "government_response"
    else:
        finding_kind = "reported_finding"

    if re.search(r"\b(?:resolved|refunded\s+in\s+full|recovered)\b", hay_lower):
        followup_status = "resolved"
    elif re.search(r"\b(?:recommendation\s+implemented|complied)\b", hay_lower):
        followup_status = "implemented"
    elif re.search(r"\b(?:corrective\s+action|promised\s+to\s+refund|remedial\s+measures)\b", hay_lower):
        followup_status = "corrective_action_announced"
    elif re.search(r"\b(?:disputed|rejected\s+the\s+query|denied\s+the\s+finding)\b", hay_lower):
        followup_status = "disputed"
    else:
        followup_status = "awaiting_followup"

    year_match = _YEAR_RE.search(hay)
    fiscal_year = int(year_match.group(1)) if year_match is not None else fallback_year

    return {
        "oversight_body": oversight_body,
        "finding_kind": finding_kind,
        "followup_status": followup_status,
        "fiscal_year": fiscal_year,
        "amount_ngn": _parse_ngn_amount(hay),
    }


def _extract_partner_country_code(text: str) -> str | None:
    for code, pattern in _COUNTRY_CODE_RULES:
        if pattern.search(text):
            return code
    return None


def _extract_diplomatic_fields(text: str, doc_kind: str | None) -> dict[str, Any] | None:
    hay = fold_ascii(text)
    if doc_kind != "treaty" and not _DIPLOMATIC_SIGNAL_RE.search(hay):
        return None

    hay_lower = hay.lower()
    if doc_kind == "treaty" and re.search(r"\bmultilateral|convention|ecowas|african\s+union|united\s+nations\b", hay_lower):
        kind = "multilateral_agreement"
    elif doc_kind == "treaty":
        kind = "bilateral_agreement"
    elif re.search(r"\b(?:bilateral\s+(?:agreement|treaty|pact|accord|mou|memorandum)|signed\s+.*\bbilateral)\b", hay_lower):
        kind = "bilateral_agreement"
    elif re.search(r"\b(?:multilateral\s+(?:agreement|treaty|convention|protocol)|ratifi(?:ed|es)\s+.*\b(?:treaty|convention|protocol))\b", hay_lower):
        kind = "multilateral_agreement"
    elif re.search(r"\b(?:state\s+visit|presidential\s+visit|official\s+visit)\b", hay_lower):
        kind = "state_visit"
    elif re.search(r"\b(?:trade\s+delegation|investment\s+mission|business\s+forum)\b", hay_lower):
        kind = "trade_delegation"
    elif re.search(r"\b(?:development\s+assistance|grant\s+agreement|concessional\s+loan|donor\s+support|usaid|jica)\b", hay_lower):
        kind = "development_assistance"
    elif re.search(r"\b(?:summit|un\s+general\s+assembly|g20|focac)\b", hay_lower):
        kind = "summit"
    else:
        kind = "ministerial_meeting"

    is_binding = bool(
        (doc_kind == "treaty")
        or (kind in {"bilateral_agreement", "multilateral_agreement"} and _SIGNED_TREATY_RE.search(hay))
        or _SIGNED_TREATY_RE.search(hay)
    )
    return {
        "engagement_kind": kind,
        "partner_country_code": _extract_partner_country_code(hay),
        "is_binding_agreement": is_binding,
    }


def _existing_keys(session: Session, model: type[Any]) -> tuple[set[int], set[str]]:
    rows = list(session.exec(select(model)))
    doc_ids = {r.document_id for r in rows if r.document_id is not None}
    urls = {
        r.source_url.strip()
        for r in rows
        if isinstance(r.source_url, str) and r.source_url.strip()
    }
    return doc_ids, urls


def extract_specialized_from_documents_and_items(
    session: Session,
    *,
    limit: int = 100,
) -> dict[str, Any]:
    """Deterministically extract legislative bills, judicial cases, audit findings, and diplomatic engagements."""
    if limit <= 0:
        return {
            "scanned": 0,
            "created": 0,
            "skipped": 0,
            "bills_created": 0,
            "cases_created": 0,
            "audit_findings_created": 0,
            "diplomatic_engagements_created": 0,
        }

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

    bill_doc_ids, bill_urls = _existing_keys(session, LegislativeBill)
    case_doc_ids, case_urls = _existing_keys(session, JudicialCase)
    audit_doc_ids, audit_urls = _existing_keys(session, AuditFinding)
    dip_doc_ids, dip_urls = _existing_keys(session, DiplomaticEngagement)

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

    candidates: list[dict[str, Any]] = []
    for doc in docs:
        src = sources_by_id.get(doc.source_id) if doc.source_id is not None else None
        title = clean_whitespace(doc.title)[:300]
        snippet = clean_whitespace(doc.summary or doc.raw_text or "")[:1800]
        candidates.append(
            {
                "title": title,
                "snippet": snippet,
                "full_text": f"{title} {snippet}".strip(),
                "doc_id": doc.id,
                "doc_kind": doc.doc_kind,
                "region_id": doc.region_id,
                "institution_id": doc.institution_id,
                "event_date": doc.published_on,
                "source_name": src.name if src is not None else "Official Record",
                "source_url": (doc.url or "").strip() or None,
            }
        )

    for item, source in item_rows:
        title = clean_whitespace(item.title)[:300]
        snippet = clean_whitespace(item.summary or "")[:1500]
        event_dt = item.published_at or item.fetched_at
        candidates.append(
            {
                "title": title,
                "snippet": snippet,
                "full_text": f"{title} {snippet}".strip(),
                "doc_id": None,
                "doc_kind": None,
                "region_id": None,
                "institution_id": None,
                "event_date": event_dt.date() if event_dt is not None else None,
                "source_name": source.name,
                "source_url": (item.url or "").strip() or None,
            }
        )

    scanned = 0
    skipped = 0
    bills_created = 0
    cases_created = 0
    audit_findings_created = 0
    diplomatic_engagements_created = 0

    for cand in candidates:
        scanned += 1
        title = cand["title"]
        if not title:
            continue
        full_text = cand["full_text"]
        doc_id = cand["doc_id"]
        doc_kind = cand["doc_kind"]
        clean_url = cand["source_url"]
        event_date = cand["event_date"]
        source_name = cand["source_name"]
        matched_inst = match_institution(institutions, full_text, source_name=source_name)
        inst_id = matched_inst.id if matched_inst is not None else cand["institution_id"]
        summary_text = cand["snippet"][:400] or None

        bill_info = _extract_bill_fields(full_text, doc_kind)
        if bill_info is not None:
            if (doc_id is not None and doc_id in bill_doc_ids) or (
                clean_url is not None and clean_url in bill_urls
            ):
                skipped += 1
            else:
                stage = bill_info["stage"]
                bill, was_created = upsert_legislative_bill(
                    session,
                    title=title,
                    bill_number=bill_info["bill_number"],
                    chamber=bill_info["chamber"],
                    committee_institution_id=inst_id,
                    region_id=cand["region_id"],
                    document_id=doc_id,
                    stage=stage,
                    introduced_on=event_date if stage in {"introduced", "first_reading"} else None,
                    last_action_on=event_date,
                    assented_on=event_date if stage == "assented" else None,
                    sector=bill_info["sector"],
                    summary=summary_text,
                    source_name=source_name,
                    source_url=clean_url,
                )
                if bill.document_id is not None:
                    bill_doc_ids.add(bill.document_id)
                if bill.source_url:
                    bill_urls.add(bill.source_url)
                if was_created:
                    bills_created += 1
                else:
                    skipped += 1

        case_info = _extract_judicial_fields(full_text, doc_kind)
        if case_info is not None:
            if (doc_id is not None and doc_id in case_doc_ids) or (
                clean_url is not None and clean_url in case_urls
            ):
                skipped += 1
            else:
                is_pub = case_info["is_published_judgment"]
                case, was_created = upsert_judicial_case(
                    session,
                    title=title,
                    suit_number=case_info["suit_number"],
                    case_kind=case_info["case_kind"],
                    court_institution_id=inst_id,
                    region_id=cand["region_id"],
                    document_id=doc_id,
                    disposition_status=case_info["disposition_status"],
                    filed_on=event_date if not is_pub else None,
                    decided_on=event_date if is_pub else None,
                    is_published_judgment=is_pub,
                    summary=summary_text,
                    source_name=source_name,
                    source_url=clean_url,
                )
                if case.document_id is not None:
                    case_doc_ids.add(case.document_id)
                if case.source_url:
                    case_urls.add(case.source_url)
                if was_created:
                    cases_created += 1
                else:
                    skipped += 1

        audit_info = _extract_audit_fields(
            full_text,
            doc_kind,
            event_date.year if event_date is not None else None,
        )
        if audit_info is not None:
            if (doc_id is not None and doc_id in audit_doc_ids) or (
                clean_url is not None and clean_url in audit_urls
            ):
                skipped += 1
            else:
                finding, was_created = upsert_audit_finding(
                    session,
                    title=title,
                    oversight_body=audit_info["oversight_body"],
                    institution_id=inst_id,
                    document_id=doc_id,
                    fiscal_year=audit_info["fiscal_year"],
                    amount_ngn=audit_info["amount_ngn"],
                    finding_kind=audit_info["finding_kind"],
                    followup_status=audit_info["followup_status"],
                    report_date=event_date,
                    summary=summary_text,
                    source_name=source_name,
                    source_url=clean_url,
                )
                if finding.document_id is not None:
                    audit_doc_ids.add(finding.document_id)
                if finding.source_url:
                    audit_urls.add(finding.source_url)
                if was_created:
                    audit_findings_created += 1
                else:
                    skipped += 1

        dip_info = _extract_diplomatic_fields(full_text, doc_kind)
        if dip_info is not None:
            if (doc_id is not None and doc_id in dip_doc_ids) or (
                clean_url is not None and clean_url in dip_urls
            ):
                skipped += 1
            else:
                engagement, was_created = upsert_diplomatic_engagement(
                    session,
                    title=title,
                    engagement_kind=dip_info["engagement_kind"],
                    partner_institution_id=inst_id,
                    partner_country_code=dip_info["partner_country_code"],
                    document_id=doc_id,
                    engaged_on=event_date,
                    is_binding_agreement=dip_info["is_binding_agreement"],
                    summary=summary_text,
                    source_name=source_name,
                    source_url=clean_url,
                )
                if engagement.document_id is not None:
                    dip_doc_ids.add(engagement.document_id)
                if engagement.source_url:
                    dip_urls.add(engagement.source_url)
                if was_created:
                    diplomatic_engagements_created += 1
                else:
                    skipped += 1

    session.commit()
    total_created = (
        bills_created + cases_created + audit_findings_created + diplomatic_engagements_created
    )
    return {
        "scanned": scanned,
        "created": total_created,
        "skipped": skipped,
        "bills_created": bills_created,
        "cases_created": cases_created,
        "audit_findings_created": audit_findings_created,
        "diplomatic_engagements_created": diplomatic_engagements_created,
    }


def diplomatic_country_profiles(session: Session) -> list[dict[str, Any]]:
    """Group verified ``DiplomaticEngagement`` rows by partner country code or partner institution."""
    rows = list(
        session.exec(
            select(DiplomaticEngagement)
            .where(DiplomaticEngagement.publication_status == "verified")
            .order_by(
                DiplomaticEngagement.engaged_on.desc(),  # type: ignore[union-attr]
                DiplomaticEngagement.created_at.desc(),  # type: ignore[union-attr]
                DiplomaticEngagement.id.desc(),  # type: ignore[union-attr]
            )
        )
    )
    if not rows:
        return []

    inst_ids = {r.partner_institution_id for r in rows if r.partner_institution_id is not None}
    institutions_by_id: dict[int, Institution] = {}
    if inst_ids:
        for inst in session.exec(
            select(Institution).where(Institution.id.in_(inst_ids))  # type: ignore[union-attr]
        ):
            if inst.id is not None:
                institutions_by_id[inst.id] = inst

    grouped: dict[tuple[str, str], list[DiplomaticEngagement]] = defaultdict(list)
    for row in rows:
        country_code = (row.partner_country_code or "").strip().upper()
        if country_code:
            grouped[("country", country_code)].append(row)
        elif row.partner_institution_id is not None and row.partner_institution_id in institutions_by_id:
            inst = institutions_by_id[row.partner_institution_id]
            grouped[("institution", inst.slug)].append(row)
        else:
            grouped[("unspecified", "unspecified")].append(row)

    profiles: list[dict[str, Any]] = []
    for (partner_type, partner_key), items in grouped.items():
        binding_count = sum(1 for item in items if item.is_binding_agreement)
        non_binding_count = len(items) - binding_count
        linked_project_ids = {item.project_id for item in items if item.project_id is not None}
        first_inst = next(
            (
                institutions_by_id[item.partner_institution_id]
                for item in items
                if item.partner_institution_id is not None
                and item.partner_institution_id in institutions_by_id
            ),
            None,
        )
        if partner_type == "country":
            label = partner_key
        elif partner_type == "institution" and first_inst is not None:
            label = first_inst.name
        else:
            label = "Unspecified Partner"

        recent_items = [
            {
                "id": item.id,
                "canonical_uid": item.canonical_uid,
                "slug": item.slug,
                "title": item.title,
                "engagement_kind": item.engagement_kind,
                "partner_country_code": item.partner_country_code,
                "partner_institution_id": item.partner_institution_id,
                "project_id": item.project_id,
                "engaged_on": item.engaged_on.isoformat() if item.engaged_on else None,
                "is_binding_agreement": item.is_binding_agreement,
                "summary": item.summary,
                "source_name": item.source_name,
                "source_url": item.source_url,
            }
            for item in items[:5]
        ]

        profiles.append(
            {
                "partner_key": partner_key,
                "partner_type": partner_type,
                "partner_label": label,
                "partner_country_code": partner_key if partner_type == "country" else None,
                "partner_institution_id": first_inst.id if first_inst is not None else None,
                "partner_institution_name": first_inst.name if first_inst is not None else None,
                "total_engagements": len(items),
                "binding_agreements_count": binding_count,
                "non_binding_visits_count": non_binding_count,
                "linked_projects_count": len(linked_project_ids),
                "recent_items": recent_items,
            }
        )

    profiles.sort(
        key=lambda p: (
            -p["total_engagements"],
            -p["binding_agreements_count"],
            p["partner_label"],
        )
    )
    return profiles


def _group_indicators_by_code(rows: list[RegionalIndicator]) -> dict[str, dict[str, Any]]:
    grouped: dict[str, list[RegionalIndicator]] = defaultdict(list)
    for row in rows:
        grouped[row.indicator_code].append(row)

    result: dict[str, dict[str, Any]] = {}
    for code in sorted(grouped):
        series_rows = sorted(grouped[code], key=lambda r: r.year)
        latest = series_rows[-1]
        result[code] = {
            "indicator_code": code,
            "indicator_name": latest.indicator_name,
            "domain": latest.domain,
            "unit": latest.unit,
            "per_capita_applicable": latest.per_capita_applicable,
            "latest_year": latest.year,
            "latest_value": latest.value,
            "source_name": latest.source_name,
            "source_url": latest.source_url,
            "series": [{"year": r.year, "value": r.value} for r in series_rows],
        }
    return result


def regional_indicators_comparison(
    session: Session,
    region_slug: str | None = None,
) -> dict[str, Any]:
    """Compare national Nigeria macro indicators with sub-national indicators and disclose coverage gaps."""
    national_rows = list(
        session.exec(
            select(RegionalIndicator)
            .where(
                RegionalIndicator.country_code == "NG",
                RegionalIndicator.region_id.is_(None),  # type: ignore[union-attr]
            )
            .order_by(RegionalIndicator.indicator_code, RegionalIndicator.year)
        )
    )
    national_indicators = _group_indicators_by_code(national_rows)

    all_subnational_region_ids = {
        rid
        for rid in session.exec(
            select(RegionalIndicator.region_id).where(
                RegionalIndicator.region_id.is_not(None)  # type: ignore[union-attr]
            )
        )
        if rid is not None
    }

    clean_region_slug = region_slug.strip().lower() if isinstance(region_slug, str) and region_slug.strip() else None
    region_obj: AdminRegion | None = None
    region_indicators: dict[str, dict[str, Any]] = {}

    if clean_region_slug is not None:
        region_obj = session.exec(
            select(AdminRegion).where(AdminRegion.slug == clean_region_slug)
        ).first()
        if region_obj is not None and region_obj.id is not None:
            reg_rows = list(
                session.exec(
                    select(RegionalIndicator)
                    .where(RegionalIndicator.region_id == region_obj.id)
                    .order_by(RegionalIndicator.indicator_code, RegionalIndicator.year)
                )
            )
            region_indicators = _group_indicators_by_code(reg_rows)

    if clean_region_slug is not None and region_obj is None:
        coverage_gap_notice = (
            f"Requested region '{clean_region_slug}' was not found; sub-national state/LGA "
            "indicators are missing for this region."
        )
    elif region_obj is not None and not region_indicators:
        coverage_gap_notice = (
            f"No sub-national state/LGA indicators are currently available for {region_obj.name} "
            f"({region_obj.kind}); only national Nigeria (NG) macro indicators are shown."
        )
    elif region_obj is not None and region_indicators:
        coverage_gap_notice = (
            f"Sub-national indicators available for {region_obj.name} ({region_obj.kind}) "
            f"across {len(region_indicators)} indicator series alongside national Nigeria (NG) benchmarks."
        )
    elif not all_subnational_region_ids:
        coverage_gap_notice = (
            "Sub-national state and LGA indicators are currently missing; only national Nigeria (NG) "
            "macro indicators are available."
        )
    else:
        coverage_gap_notice = (
            f"National Nigeria (NG) macro indicators shown; sub-national indicators exist for "
            f"{len(all_subnational_region_ids)} state/LGA region(s), while remaining states and LGAs "
            "have missing sub-national coverage."
        )

    return {
        "country_code": "NG",
        "region_slug": clean_region_slug,
        "region": (
            {
                "id": region_obj.id,
                "slug": region_obj.slug,
                "name": region_obj.name,
                "kind": region_obj.kind,
            }
            if region_obj is not None
            else None
        ),
        "national_indicators": national_indicators,
        "region_indicators": region_indicators,
        "national_indicator_count": len(national_indicators),
        "subnational_regions_with_data": len(all_subnational_region_ids),
        "coverage_gap_notice": coverage_gap_notice,
    }
