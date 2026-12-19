"""Canonical project registry, deduplication, financial ledger, lifecycle, and attribution."""
from __future__ import annotations

import hashlib
import json
import math
import re
from datetime import date, datetime
from typing import Any
from urllib.parse import urlsplit

from rapidfuzz import fuzz
from sqlmodel import Session, select

from app.models import (
    FINANCIAL_STAGE_KINDS,
    PROJECT_COMMITMENT_KINDS,
    PROJECT_OFFICIAL_ROLES,
    PROJECT_ORG_ROLES,
    PROJECT_RELATION_KINDS,
    PROJECT_STATUSES,
    PROJECT_VERIFICATION_STATUSES,
    PUBLICATION_STATUSES,
    GovernmentProject,
    Institution,
    Official,
    Position,
    ProjectFinancialItem,
    ProjectOfficialAttribution,
    ProjectOrganizationRole,
    ProjectRelation,
    ProjectStatusEvent,
    utcnow,
)
from app.people.normalize import fold_ascii, normalize_name, slugify

_VALID_COMMITMENT_KINDS = frozenset(PROJECT_COMMITMENT_KINDS)
_VALID_PROJECT_STATUSES = frozenset(PROJECT_STATUSES)
_VALID_FINANCIAL_STAGES = frozenset(FINANCIAL_STAGE_KINDS)
_VALID_OFFICIAL_ROLES = frozenset(PROJECT_OFFICIAL_ROLES)
_VALID_ORG_ROLES = frozenset(PROJECT_ORG_ROLES)
_VALID_RELATION_KINDS = frozenset(PROJECT_RELATION_KINDS)
_VALID_VERIFICATION_STATUSES = frozenset(PROJECT_VERIFICATION_STATUSES)
_VALID_PUBLICATION_STATUSES = frozenset(PUBLICATION_STATUSES)

RESPONSIBILITY_SCOPES: tuple[str, ...] = (
    "historical_participation",
    "current_institutional_responsibility",
    "documented_personal_accountability",
)
_VALID_RESPONSIBILITY_SCOPES = frozenset(RESPONSIBILITY_SCOPES)

_FUZZY_MATCH_THRESHOLD = 88.0
_CORROBORATION_MIN_EXCERPT_CHARS = 40
_CORROBORATION_EXCERPT_PREFIX_CHARS = 160

_SPACE_RE = re.compile(r"\s+")
_PUNCT_RE = re.compile(r"[^\w\s]+")

_ROMAN_TO_INT: dict[str, str] = {
    "i": "1",
    "ii": "2",
    "iii": "3",
    "iv": "4",
    "v": "5",
    "vi": "6",
    "vii": "7",
    "viii": "8",
    "ix": "9",
    "x": "10",
    "xi": "11",
    "xii": "12",
    "xiii": "13",
    "xiv": "14",
    "xv": "15",
    "xvi": "16",
    "xvii": "17",
    "xviii": "18",
    "xix": "19",
    "xx": "20",
}
_SUBUNIT_RE = re.compile(
    r"\b(phase|lot|section|part|stage|tranche|tier|package|segment|unit)\s+([0-9]+|[ivx]+)\b",
    re.IGNORECASE,
)

# Wire / press-release syndication aliases -> canonical wire key.
_WIRE_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\b(?:news\s+agency\s+of\s+nigeria|nan)\b", re.IGNORECASE), "nan"),
    (re.compile(r"\b(?:state\s+house|the\s+presidency|presidency)\b", re.IGNORECASE), "state_house"),
    (
        re.compile(
            r"\b(?:fmino|federal\s+ministry\s+of\s+information|ministry\s+of\s+information)\b",
            re.IGNORECASE,
        ),
        "fmino",
    ),
    (re.compile(r"\bpr\s*nigeria\b", re.IGNORECASE), "pr_nigeria"),
    (re.compile(r"\bbusiness\s*wire\b", re.IGNORECASE), "businesswire"),
    (re.compile(r"\bpr\s*newswire\b", re.IGNORECASE), "prnewswire"),
)
_WIRE_DOMAINS: dict[str, str] = {
    "nannews.ng": "nan",
    "statehouse.gov.ng": "state_house",
    "fmino.gov.ng": "fmino",
    "prnigeria.com": "pr_nigeria",
    "businesswire.com": "businesswire",
    "prnewswire.com": "prnewswire",
}

_TERMINAL_STATES = frozenset({"abandoned", "cancelled", "mou_expired"})
_REOPEN_TARGETS = frozenset(
    {
        "proposed",
        "announced",
        "mou_signed",
        "feasibility",
        "awaiting_regulatory",
        "awaiting_financing",
        "financing_secured",
        "contract_awarded",
        "mobilisation",
        "under_implementation",
        "in_progress",
        "procurement",
        "status_unconfirmed",
    }
)
_ACTIVE_EXECUTION_STATES = frozenset(
    {
        "under_implementation",
        "in_progress",
        "partially_completed",
        "completed",
        "commissioned",
        "operational",
        "delivering_benefits",
        "delayed",
        "suspended",
        "stalled",
        "cancelled",
        "abandoned",
        "status_unconfirmed",
    }
)
_PIPELINE_AND_EXECUTION_STATES = (
    frozenset(
        {
            "mou_signed",
            "feasibility",
            "awaiting_regulatory",
            "awaiting_financing",
            "financing_secured",
            "procurement",
            "contract_awarded",
            "mobilisation",
            "mou_expired",
        }
    )
    | _ACTIVE_EXECUTION_STATES
)

VALID_STATUS_TRANSITIONS: dict[str, frozenset[str]] = {
    "proposed": frozenset({"announced"}) | _PIPELINE_AND_EXECUTION_STATES,
    "announced": frozenset({"proposed"}) | _PIPELINE_AND_EXECUTION_STATES,
    "mou_signed": frozenset(
        {
            "feasibility",
            "awaiting_regulatory",
            "awaiting_financing",
            "financing_secured",
            "procurement",
            "contract_awarded",
            "mobilisation",
            "under_implementation",
            "in_progress",
            "mou_expired",
            "cancelled",
            "abandoned",
            "delayed",
            "suspended",
            "stalled",
            "status_unconfirmed",
        }
    ),
    "feasibility": _PIPELINE_AND_EXECUTION_STATES - frozenset({"mou_signed"}),
    "awaiting_regulatory": _PIPELINE_AND_EXECUTION_STATES - frozenset({"mou_signed"}),
    "awaiting_financing": _PIPELINE_AND_EXECUTION_STATES - frozenset({"mou_signed"}),
    "financing_secured": _PIPELINE_AND_EXECUTION_STATES - frozenset({"mou_signed"}),
    "procurement": _PIPELINE_AND_EXECUTION_STATES - frozenset({"mou_signed"}),
    "contract_awarded": _PIPELINE_AND_EXECUTION_STATES - frozenset({"mou_signed"}),
    "mobilisation": _PIPELINE_AND_EXECUTION_STATES - frozenset({"mou_signed"}),
    "under_implementation": _ACTIVE_EXECUTION_STATES,
    "in_progress": _ACTIVE_EXECUTION_STATES,
    "partially_completed": _ACTIVE_EXECUTION_STATES,
    "completed": frozenset(
        {
            "commissioned",
            "operational",
            "delivering_benefits",
            "partially_completed",
            "delayed",
            "suspended",
            "stalled",
            "abandoned",
            "status_unconfirmed",
        }
    ),
    "commissioned": frozenset(
        {
            "operational",
            "delivering_benefits",
            "delayed",
            "suspended",
            "stalled",
            "abandoned",
            "status_unconfirmed",
        }
    ),
    "operational": frozenset(
        {
            "delivering_benefits",
            "delayed",
            "suspended",
            "stalled",
            "abandoned",
            "status_unconfirmed",
        }
    ),
    "delivering_benefits": frozenset(
        {
            "operational",
            "delayed",
            "suspended",
            "stalled",
            "abandoned",
            "status_unconfirmed",
        }
    ),
    "delayed": _PIPELINE_AND_EXECUTION_STATES,
    "suspended": _PIPELINE_AND_EXECUTION_STATES,
    "stalled": _PIPELINE_AND_EXECUTION_STATES,
    "cancelled": _REOPEN_TARGETS | _TERMINAL_STATES,
    "abandoned": _REOPEN_TARGETS | _TERMINAL_STATES,
    "mou_expired": _REOPEN_TARGETS | _TERMINAL_STATES,
    "status_unconfirmed": _VALID_PROJECT_STATUSES,
}

_PROTECTED_PROJECT_FIELDS = frozenset(
    {
        "id",
        "canonical_uid",
        "slug",
        "title",
        "aliases_json",
        "commitment_kind",
        "sector",
        "region_id",
        "institution_id",
        "administration_label",
        "country_code",
        "source_name",
        "source_url",
        "created_at",
    }
)
_VALID_PROJECT_COLUMNS = frozenset(GovernmentProject.model_fields.keys())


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


def _merge_alias_lists(
    existing_title: str,
    existing_aliases: list[str],
    incoming_aliases: list[str],
) -> list[str]:
    merged: list[str] = []
    seen: set[str] = set()
    title_key = normalize_name(existing_title)

    for candidate in [*existing_aliases, *incoming_aliases]:
        cleaned = _SPACE_RE.sub(" ", (candidate or "").strip())
        if not cleaned:
            continue
        key = normalize_name(cleaned) or cleaned.casefold()
        if key == title_key or key in seen:
            continue
        seen.add(key)
        merged.append(cleaned)
    return merged


def _extract_subunit_markers(text: str) -> dict[str, str]:
    markers: dict[str, str] = {}
    for kind, raw_num in _SUBUNIT_RE.findall(fold_ascii(text or "").lower()):
        norm_num = _ROMAN_TO_INT.get(raw_num.lower(), str(int(raw_num)) if raw_num.isdigit() else raw_num.lower())
        markers[kind.lower()] = norm_num
    return markers


def _fuzzy_title_key(text: str) -> str:
    """Fold hyphens/punctuation and normalize roman phase/lot markers for fuzzy title scoring."""
    base = normalize_name(text).replace("-", " ").replace("_", " ")
    base = _SUBUNIT_RE.sub(
        lambda m: f"{m.group(1).lower()} {_ROMAN_TO_INT.get(m.group(2).lower(), str(int(m.group(2))) if m.group(2).isdigit() else m.group(2).lower())}",
        base,
    )
    return _SPACE_RE.sub(" ", base).strip()


def _uid_prefix(commitment_kind: str) -> str:
    if commitment_kind in ("mou", "bilateral_agreement"):
        return "GI-MOU"
    if commitment_kind == "fdi_commitment":
        return "GI-INV"
    return "GI-PRJ"


def generate_canonical_uid(
    session: Session,
    *,
    commitment_kind: str = "infrastructure",
    year: int | None = None,
) -> str:
    """Allocate the next deterministic canonical UID (e.g. ``GI-PRJ-2026-0001``)."""
    prefix = _uid_prefix(commitment_kind)
    yr = year if year is not None else utcnow().year
    stem = f"{prefix}-{yr}-"

    existing_uids = {
        uid
        for uid in session.exec(
            select(GovernmentProject.canonical_uid).where(
                GovernmentProject.canonical_uid.is_not(None),
                GovernmentProject.canonical_uid.like(f"{stem}%"),
            )
        )
        if uid
    }

    max_seq = 0
    for uid in existing_uids:
        suffix = uid[len(stem) :]
        if suffix.isdigit():
            max_seq = max(max_seq, int(suffix))

    seq = max_seq + 1
    while f"{stem}{seq:04d}" in existing_uids:
        seq += 1
    return f"{stem}{seq:04d}"


def _unique_project_slug(session: Session, title: str) -> str:
    base_slug = slugify(title)
    existing = set(
        session.exec(
            select(GovernmentProject.slug).where(GovernmentProject.slug.like(f"{base_slug}%"))
        )
    )
    if base_slug not in existing:
        return base_slug
    suffix = 2
    while f"{base_slug}-{suffix}" in existing:
        suffix += 1
    return f"{base_slug}-{suffix}"


def normalized_host(value: str | None) -> str | None:
    """Return lowercase ASCII domain without leading ``www.``, or ``None`` if invalid."""
    if not value:
        return None
    candidate = value.strip()
    if not candidate:
        return None
    try:
        parsed = urlsplit(candidate if "://" in candidate else f"https://{candidate}")
        if parsed.scheme not in {"http", "https"} or parsed.username or parsed.password:
            return None
        host = parsed.hostname
    except ValueError:
        return None
    if not host:
        return None
    try:
        normalized = host.rstrip(".").encode("idna").decode("ascii").lower()
    except UnicodeError:
        return None
    if normalized.startswith("www.") and len(normalized) > 4:
        normalized = normalized[4:]
    return normalized or None


def corroboration_excerpt_key(excerpt: str | None) -> str | None:
    """Hash normalized press-release excerpts (>= 40 chars) so syndicated reprints collapse."""
    if not excerpt:
        return None
    cleaned = fold_ascii(excerpt).lower()
    cleaned = _PUNCT_RE.sub(" ", cleaned)
    cleaned = _SPACE_RE.sub(" ", cleaned).strip()
    if len(cleaned) < _CORROBORATION_MIN_EXCERPT_CHARS:
        return None
    snippet = cleaned[:_CORROBORATION_EXCERPT_PREFIX_CHARS]
    digest = hashlib.sha1(snippet.encode("utf-8")).hexdigest()[:12]
    return f"press:{digest}"


def _match_wire_origin(source_name: str, domain: str | None) -> str | None:
    if domain and domain in _WIRE_DOMAINS:
        return _WIRE_DOMAINS[domain]
    text = fold_ascii(source_name or "").strip()
    if not text:
        return None
    for pattern, key in _WIRE_PATTERNS:
        if pattern.search(text):
            return key
    return None


def reporting_origin(
    source_name: str,
    source_url: str | None = None,
    excerpt: str | None = None,
) -> str:
    """Collapse wire services, domains, and source names into a canonical origin key."""
    domain = normalized_host(source_url)
    wire_key = _match_wire_origin(source_name, domain)
    if wire_key:
        return f"wire:{wire_key}"
    if domain:
        return f"domain:{domain}"
    excerpt_key = corroboration_excerpt_key(excerpt)
    if excerpt_key and not (source_name or "").strip():
        return excerpt_key
    return f"source:{slugify(source_name or 'public-record')}"


def resolve_or_create_project(
    session: Session,
    *,
    title: str,
    aliases: list[str] | None = None,
    commitment_kind: str = "infrastructure",
    sector: str = "infrastructure",
    region_id: int | None = None,
    institution_id: int | None = None,
    administration_label: str | None = None,
    country_code: str = "NG",
    source_name: str = "Public Record",
    source_url: str | None = None,
    canonical_uid: str | None = None,
    **extra_fields: Any,
) -> tuple[GovernmentProject, bool]:
    """Resolve an existing project by UID/slug/alias/guarded fuzzy match, or create a new one."""
    clean_title = _SPACE_RE.sub(" ", (title or "").strip())
    if not clean_title:
        raise ValueError("Project title must not be empty.")

    norm_kind = (commitment_kind or "infrastructure").strip().lower() or "infrastructure"
    if norm_kind not in _VALID_COMMITMENT_KINDS:
        raise ValueError(f"Unsupported commitment_kind: {commitment_kind!r}")

    norm_sector = (sector or "infrastructure").strip().lower() or "infrastructure"
    clean_country = (country_code or "NG").strip().upper() or "NG"
    clean_source_name = (source_name or "Public Record").strip() or "Public Record"
    clean_source_url = source_url.strip() if isinstance(source_url, str) and source_url.strip() else None
    clean_admin = (
        administration_label.strip()
        if isinstance(administration_label, str) and administration_label.strip()
        else None
    )
    clean_uid = canonical_uid.strip() if isinstance(canonical_uid, str) and canonical_uid.strip() else None
    incoming_aliases = [a.strip() for a in (aliases or []) if isinstance(a, str) and a.strip()]

    # 1. Exact canonical_uid match
    matched: GovernmentProject | None = None
    if clean_uid:
        matched = session.exec(
            select(GovernmentProject).where(GovernmentProject.canonical_uid == clean_uid)
        ).first()

    # 2. Exact slug match
    target_slug = slugify(clean_title)
    if matched is None:
        matched = session.exec(
            select(GovernmentProject).where(GovernmentProject.slug == target_slug)
        ).first()

    # 3. Normalized exact match against title or aliases_json
    norm_title = normalize_name(clean_title)
    incoming_norm_set = {norm_title} | {normalize_name(a) for a in incoming_aliases if normalize_name(a)}
    if matched is None and incoming_norm_set:
        all_projects = list(session.exec(select(GovernmentProject)))
        for cand in all_projects:
            cand_norms = {normalize_name(cand.title)} | {
                normalize_name(a) for a in _parse_aliases(cand.aliases_json) if normalize_name(a)
            }
            if incoming_norm_set & cand_norms:
                matched = cand
                break

    # 4. Guarded fuzzy match within same region_id (if provided) and sector
    fuzzy_title = _fuzzy_title_key(clean_title)
    if matched is None and fuzzy_title:
        stmt = select(GovernmentProject).where(GovernmentProject.sector == norm_sector)
        if region_id is not None:
            stmt = stmt.where(GovernmentProject.region_id == region_id)
        candidates = list(session.exec(stmt))
        incoming_markers = _extract_subunit_markers(clean_title)
        best_score = 0.0
        best_cand: GovernmentProject | None = None
        for cand in candidates:
            cand_markers = _extract_subunit_markers(cand.title)
            if (incoming_markers or cand_markers) and incoming_markers != cand_markers:
                continue
            names_to_compare = [cand.title, *_parse_aliases(cand.aliases_json)]
            cand_best = max(
                (fuzz.token_sort_ratio(fuzzy_title, _fuzzy_title_key(name)) for name in names_to_compare if name),
                default=0.0,
            )
            if cand_best >= _FUZZY_MATCH_THRESHOLD and cand_best > best_score:
                best_score = cand_best
                best_cand = cand
        matched = best_cand

    if matched is not None:
        extra_alias_candidates = list(incoming_aliases)
        if normalize_name(clean_title) != normalize_name(matched.title):
            extra_alias_candidates.insert(0, clean_title)
        merged_aliases = _merge_alias_lists(
            matched.title,
            _parse_aliases(matched.aliases_json),
            extra_alias_candidates,
        )
        matched.aliases_json = json.dumps(merged_aliases, ensure_ascii=False)

        if not matched.canonical_uid:
            matched.canonical_uid = clean_uid or generate_canonical_uid(
                session,
                commitment_kind=matched.commitment_kind,
                year=matched.fiscal_year or extra_fields.get("fiscal_year"),
            )

        fillable: dict[str, Any] = {
            "region_id": region_id,
            "institution_id": institution_id,
            "administration_label": clean_admin,
            "source_url": clean_source_url,
        }
        for key, value in extra_fields.items():
            if key in _PROTECTED_PROJECT_FIELDS or key not in _VALID_PROJECT_COLUMNS:
                continue
            fillable[key] = value

        for field_name, incoming_val in fillable.items():
            if incoming_val in (None, ""):
                continue
            current_val = getattr(matched, field_name)
            if current_val in (None, ""):
                setattr(matched, field_name, incoming_val)

        session.add(matched)
        session.flush()
        return matched, False

    # Create new canonical project
    status_val = str(extra_fields.get("status") or "announced").strip().lower() or "announced"
    if status_val not in _VALID_PROJECT_STATUSES:
        raise ValueError(f"Unsupported project status: {status_val!r}")

    pub_status = str(extra_fields.get("publication_status") or "verified").strip().lower() or "verified"
    if pub_status not in _VALID_PUBLICATION_STATUSES:
        raise ValueError(f"Unsupported publication_status: {pub_status!r}")

    fiscal_year = extra_fields.get("fiscal_year")
    uid = clean_uid or generate_canonical_uid(session, commitment_kind=norm_kind, year=fiscal_year)
    proj_slug = _unique_project_slug(session, clean_title)
    clean_aliases = _merge_alias_lists(clean_title, [], incoming_aliases)

    create_kwargs: dict[str, Any] = {}
    for key, value in extra_fields.items():
        if key in _PROTECTED_PROJECT_FIELDS or key in {"status", "publication_status"}:
            continue
        if key in _VALID_PROJECT_COLUMNS:
            create_kwargs[key] = value

    project = GovernmentProject(
        canonical_uid=uid,
        slug=proj_slug,
        title=clean_title,
        aliases_json=json.dumps(clean_aliases, ensure_ascii=False),
        commitment_kind=norm_kind,
        sector=norm_sector,
        country_code=clean_country,
        region_id=region_id,
        institution_id=institution_id,
        administration_label=clean_admin,
        status=status_val,
        publication_status=pub_status,
        source_name=clean_source_name,
        source_url=clean_source_url,
        **create_kwargs,
    )
    session.add(project)
    session.flush()
    return project, True


def link_projects(
    session: Session,
    source_project_id: int,
    target_project_id: int,
    relation_kind: str,
    *,
    notes: str | None = None,
    source_name: str = "Public Record",
    source_url: str | None = None,
) -> ProjectRelation:
    """Create or update a directed project relation and enforce anti-double-counting invariants."""
    if source_project_id == target_project_id:
        raise ValueError("Cannot link a project to itself.")

    norm_kind = (relation_kind or "").strip().lower()
    if norm_kind not in _VALID_RELATION_KINDS:
        raise ValueError(f"Unsupported relation_kind: {relation_kind!r}")

    source_proj = session.get(GovernmentProject, source_project_id)
    if source_proj is None:
        raise ValueError(f"Source project {source_project_id} not found.")
    target_proj = session.get(GovernmentProject, target_project_id)
    if target_proj is None:
        raise ValueError(f"Target project {target_project_id} not found.")

    existing = session.exec(
        select(ProjectRelation).where(
            ProjectRelation.source_project_id == source_project_id,
            ProjectRelation.target_project_id == target_project_id,
            ProjectRelation.relation_kind == norm_kind,
        )
    ).first()

    clean_notes = notes.strip() if isinstance(notes, str) and notes.strip() else None
    clean_source = (source_name or "Public Record").strip() or "Public Record"
    clean_url = source_url.strip() if isinstance(source_url, str) and source_url.strip() else None

    if existing is not None:
        if clean_notes is not None:
            existing.notes = clean_notes
        if clean_url and not existing.source_url:
            existing.source_url = clean_url
        if existing.source_name == "Public Record" and clean_source != "Public Record":
            existing.source_name = clean_source
        relation = existing
    else:
        relation = ProjectRelation(
            source_project_id=source_project_id,
            target_project_id=target_project_id,
            relation_kind=norm_kind,
            notes=clean_notes,
            source_name=clean_source,
            source_url=clean_url,
        )
    session.add(relation)

    # Anti-double-counting invariants
    if norm_kind == "parent_of":
        target_proj.parent_project_id = source_project_id
        target_proj.counts_toward_totals = False
        session.add(target_proj)
    elif norm_kind == "supersedes":
        target_proj.counts_toward_totals = False
        session.add(target_proj)
    elif norm_kind == "converted_to_project":
        source_proj.counts_toward_totals = False
        session.add(source_proj)

    session.flush()
    return relation


def _serialize_financial_item(item: ProjectFinancialItem) -> dict[str, Any]:
    return {
        "id": item.id,
        "project_id": item.project_id,
        "stage_kind": item.stage_kind,
        "amount_original": item.amount_original,
        "currency": item.currency,
        "fx_rate_to_ngn": item.fx_rate_to_ngn,
        "amount_ngn_equivalent": item.amount_ngn_equivalent,
        "valuation_date": item.valuation_date.isoformat() if item.valuation_date else None,
        "fiscal_year": item.fiscal_year,
        "is_current": item.is_current,
        "superseded_by_id": item.superseded_by_id,
        "verification_status": item.verification_status,
        "source_name": item.source_name,
        "source_url": item.source_url,
        "excerpt": item.excerpt,
        "created_at": item.created_at.isoformat() if item.created_at else None,
    }


def record_financial_item(
    session: Session,
    project_id: int,
    *,
    stage_kind: str,
    amount_original: float,
    currency: str = "NGN",
    fx_rate_to_ngn: float | None = None,
    valuation_date: date | None = None,
    fiscal_year: int | None = None,
    verification_status: str = "official_claim",
    source_name: str,
    source_url: str | None = None,
    excerpt: str | None = None,
    supersede_current: bool = True,
) -> ProjectFinancialItem:
    """Append an immutable multi-currency financial item for a specific commitment stage."""
    if session.get(GovernmentProject, project_id) is None:
        raise ValueError(f"Project {project_id} not found.")

    norm_stage = (stage_kind or "").strip().lower()
    if norm_stage not in _VALID_FINANCIAL_STAGES:
        raise ValueError(f"Unsupported stage_kind: {stage_kind!r}")

    amount = float(amount_original)
    if not math.isfinite(amount) or amount < 0:
        raise ValueError(f"amount_original must be a finite non-negative number, got {amount_original!r}")

    norm_verification = (verification_status or "official_claim").strip().lower()
    if norm_verification not in _VALID_VERIFICATION_STATUSES:
        raise ValueError(f"Unsupported verification_status: {verification_status!r}")

    norm_currency = (currency or "NGN").strip().upper() or "NGN"
    if norm_currency == "NGN":
        effective_fx: float | None = 1.0
        amount_ngn: float | None = amount
    elif fx_rate_to_ngn is not None:
        fx_val = float(fx_rate_to_ngn)
        if not math.isfinite(fx_val) or fx_val <= 0:
            raise ValueError(f"fx_rate_to_ngn must be positive and finite, got {fx_rate_to_ngn!r}")
        effective_fx = fx_val
        amount_ngn = round(amount * fx_val, 2)
    else:
        effective_fx = None
        amount_ngn = None

    prior_current: list[ProjectFinancialItem] = []
    if supersede_current:
        prior_current = list(
            session.exec(
                select(ProjectFinancialItem).where(
                    ProjectFinancialItem.project_id == project_id,
                    ProjectFinancialItem.stage_kind == norm_stage,
                    ProjectFinancialItem.is_current.is_(True),
                )
            )
        )

    item = ProjectFinancialItem(
        project_id=project_id,
        stage_kind=norm_stage,
        amount_original=amount,
        currency=norm_currency,
        fx_rate_to_ngn=effective_fx,
        amount_ngn_equivalent=amount_ngn,
        valuation_date=valuation_date,
        fiscal_year=fiscal_year,
        is_current=True,
        verification_status=norm_verification,
        source_name=(source_name or "").strip() or "Public Record",
        source_url=source_url.strip() if isinstance(source_url, str) and source_url.strip() else None,
        excerpt=excerpt.strip() if isinstance(excerpt, str) and excerpt.strip() else None,
    )
    session.add(item)
    session.flush()

    if supersede_current and prior_current:
        for prior in prior_current:
            prior.is_current = False
            prior.superseded_by_id = item.id
            session.add(prior)
        session.flush()

    return item


def project_financial_breakdown(session: Session, project_id: int) -> dict[str, Any]:
    """Return current stage items, full revision history, and current NGN totals by currency."""
    items = list(
        session.exec(
            select(ProjectFinancialItem)
            .where(ProjectFinancialItem.project_id == project_id)
            .order_by(ProjectFinancialItem.created_at.asc(), ProjectFinancialItem.id.asc())
        )
    )
    current_by_stage: dict[str, dict[str, Any] | None] = {stage: None for stage in FINANCIAL_STAGE_KINDS}
    currency_totals_ngn: dict[str, float] = {}
    revisions: list[dict[str, Any]] = []

    for item in items:
        serialized = _serialize_financial_item(item)
        revisions.append(serialized)
        if item.is_current:
            if item.stage_kind in current_by_stage:
                current_by_stage[item.stage_kind] = serialized
            if item.amount_ngn_equivalent is not None:
                currency_totals_ngn[item.currency] = round(
                    currency_totals_ngn.get(item.currency, 0.0) + item.amount_ngn_equivalent,
                    2,
                )

    return {
        "current_by_stage": current_by_stage,
        "revisions": revisions,
        "currency_totals_ngn": currency_totals_ngn,
    }


def aggregate_financials_deduplicated(
    session: Session,
    projects: list[GovernmentProject],
) -> dict[str, Any]:
    """Aggregate current NGN-equivalent totals per stage, strictly excluding non-counting projects."""
    eligible = [p for p in projects if p.counts_toward_totals and p.id is not None]
    excluded_count = len(projects) - len(eligible)
    by_stage: dict[str, float] = {stage: 0.0 for stage in FINANCIAL_STAGE_KINDS}
    unconverted_count = 0

    if not eligible:
        return {
            "by_stage": by_stage,
            "included_projects": 0,
            "excluded_projects": excluded_count,
            "unconverted_items_count": 0,
        }

    eligible_ids = [p.id for p in eligible if p.id is not None]
    items = list(
        session.exec(
            select(ProjectFinancialItem).where(ProjectFinancialItem.project_id.in_(eligible_ids))
        )
    )

    stages_present_by_project: dict[int, set[str]] = {pid: set() for pid in eligible_ids}
    for item in items:
        stages_present_by_project.setdefault(item.project_id, set()).add(item.stage_kind)
        if not item.is_current or item.stage_kind not in by_stage:
            continue
        if item.amount_ngn_equivalent is None:
            unconverted_count += 1
            continue
        by_stage[item.stage_kind] = round(by_stage[item.stage_kind] + item.amount_ngn_equivalent, 2)

    # Legacy fallback ONLY when a project has zero ProjectFinancialItem rows for that stage.
    for proj in eligible:
        assert proj.id is not None
        present_stages = stages_present_by_project.get(proj.id, set())
        if "estimated_cost" not in present_stages and proj.budgeted_ngn and proj.budgeted_ngn > 0:
            by_stage["estimated_cost"] = round(by_stage["estimated_cost"] + float(proj.budgeted_ngn), 2)
        if (
            "released_disbursed" not in present_stages
            and proj.disbursed_ngn is not None
            and proj.disbursed_ngn > 0
        ):
            by_stage["released_disbursed"] = round(
                by_stage["released_disbursed"] + float(proj.disbursed_ngn),
                2,
            )

    return {
        "by_stage": by_stage,
        "included_projects": len(eligible),
        "excluded_projects": excluded_count,
        "unconverted_items_count": unconverted_count,
    }


def is_valid_transition(from_status: str | None, to_status: str) -> bool:
    """Return True when transitioning from ``from_status`` to ``to_status`` is permitted."""
    norm_to = (to_status or "").strip().lower()
    if norm_to not in _VALID_PROJECT_STATUSES:
        return False
    if from_status is None:
        return True
    norm_from = from_status.strip().lower()
    if norm_from == norm_to or norm_to == "status_unconfirmed":
        return True
    allowed = VALID_STATUS_TRANSITIONS.get(norm_from)
    if allowed is None:
        return False
    return norm_to in allowed


def _has_independent_corroboration(
    existing_events: list[ProjectStatusEvent],
    *,
    origin_key: str,
    excerpt_key: str | None,
    source_name: str,
) -> bool:
    norm_source = (source_name or "").strip().casefold()
    for ev in existing_events:
        if not ev.reporting_origin_key or not origin_key:
            continue
        if ev.reporting_origin_key == origin_key:
            continue
        if excerpt_key is not None and corroboration_excerpt_key(ev.excerpt) == excerpt_key:
            continue
        if norm_source and (ev.source_name or "").strip().casefold() == norm_source:
            continue
        return True
    return False


def record_status_event(
    session: Session,
    project_id: int,
    *,
    to_status: str,
    title: str,
    event_kind: str = "status_change",
    summary: str | None = None,
    event_date: date | None = None,
    published_at: datetime | None = None,
    source_name: str,
    source_url: str | None = None,
    excerpt: str | None = None,
    verification_status: str = "official_claim",
    confidence: float = 0.7,
    force: bool = False,
) -> ProjectStatusEvent:
    """Record an immutable lifecycle status event after checking transition & corroboration rules."""
    project = session.get(GovernmentProject, project_id)
    if project is None:
        raise ValueError(f"Project {project_id} not found.")

    norm_to = (to_status or "").strip().lower()
    if norm_to not in _VALID_PROJECT_STATUSES:
        raise ValueError(f"Unsupported project status: {to_status!r}")

    norm_verification = (verification_status or "official_claim").strip().lower()
    if norm_verification not in _VALID_VERIFICATION_STATUSES:
        raise ValueError(f"Unsupported verification_status: {verification_status!r}")

    if not force and not is_valid_transition(project.status, norm_to):
        raise ValueError(
            f"Invalid project status transition from {project.status!r} to {norm_to!r}."
        )

    origin_key = reporting_origin(source_name, source_url, excerpt)
    excerpt_key = corroboration_excerpt_key(excerpt)

    effective_verification = norm_verification
    if norm_verification == "independently_corroborated":
        same_status_events = list(
            session.exec(
                select(ProjectStatusEvent).where(
                    ProjectStatusEvent.project_id == project_id,
                    ProjectStatusEvent.to_status == norm_to,
                )
            )
        )
        if not _has_independent_corroboration(
            same_status_events,
            origin_key=origin_key,
            excerpt_key=excerpt_key,
            source_name=source_name,
        ):
            effective_verification = "official_claim" if origin_key.startswith("wire:") else "unverified"

    event = ProjectStatusEvent(
        project_id=project_id,
        event_kind=(event_kind or "status_change").strip().lower() or "status_change",
        from_status=project.status,
        to_status=norm_to,
        title=(title or "").strip() or f"Status updated to {norm_to}",
        summary=summary.strip() if isinstance(summary, str) and summary.strip() else None,
        event_date=event_date,
        published_at=published_at,
        source_name=(source_name or "").strip() or "Public Record",
        source_url=source_url.strip() if isinstance(source_url, str) and source_url.strip() else None,
        reporting_origin_key=origin_key,
        verification_status=effective_verification,
        confidence=max(0.0, min(1.0, float(confidence))),
        excerpt=excerpt.strip() if isinstance(excerpt, str) and excerpt.strip() else None,
    )
    session.add(event)

    project.status = norm_to
    project.last_verified_at = utcnow()
    session.add(project)
    session.flush()
    return event


def _snapshot_position_for_date(
    session: Session,
    official_id: int,
    event_date: date | None,
) -> Position | None:
    positions = list(
        session.exec(
            select(Position)
            .where(Position.official_id == official_id)
            .order_by(Position.started_on.desc(), Position.created_at.desc(), Position.id.desc())
        )
    )
    if not positions:
        return None

    if event_date is not None:
        dated_active = [
            p
            for p in positions
            if p.started_on is not None
            and p.started_on <= event_date
            and (p.ended_on is None or p.ended_on >= event_date)
        ]
        if dated_active:
            return dated_active[0]

        open_current = [
            p
            for p in positions
            if p.temporal_status == "current"
            and (p.started_on is None or p.started_on <= event_date)
            and (p.ended_on is None or p.ended_on >= event_date)
        ]
        if open_current:
            return open_current[0]

    current_positions = [p for p in positions if p.temporal_status == "current"]
    if current_positions:
        return current_positions[0]
    return positions[0]


def attribute_official(
    session: Session,
    project_id: int,
    official_id: int,
    role: str,
    *,
    event_date: date | None = None,
    administration_label: str | None = None,
    responsibility_scope: str = "historical_participation",
    source_name: str = "Public Record",
    source_url: str | None = None,
    excerpt: str | None = None,
) -> ProjectOfficialAttribution:
    """Permanently link an official to a project with an office-at-time position snapshot."""
    norm_role = (role or "").strip().lower()
    if norm_role not in _VALID_OFFICIAL_ROLES:
        raise ValueError(f"Unsupported official role: {role!r}")

    norm_scope = (responsibility_scope or "historical_participation").strip().lower()
    if norm_scope not in _VALID_RESPONSIBILITY_SCOPES:
        raise ValueError(f"Unsupported responsibility_scope: {responsibility_scope!r}")

    if session.get(GovernmentProject, project_id) is None:
        raise ValueError(f"Project {project_id} not found.")
    if session.get(Official, official_id) is None:
        raise ValueError(f"Official {official_id} not found.")

    snap_pos = _snapshot_position_for_date(session, official_id, event_date)
    office_title = snap_pos.title if snap_pos is not None else None
    inst_id = snap_pos.institution_id if snap_pos is not None else None

    clean_admin = (
        administration_label.strip()
        if isinstance(administration_label, str) and administration_label.strip()
        else None
    )
    clean_source = (source_name or "Public Record").strip() or "Public Record"
    clean_url = source_url.strip() if isinstance(source_url, str) and source_url.strip() else None
    clean_excerpt = excerpt.strip() if isinstance(excerpt, str) and excerpt.strip() else None

    existing = session.exec(
        select(ProjectOfficialAttribution).where(
            ProjectOfficialAttribution.project_id == project_id,
            ProjectOfficialAttribution.official_id == official_id,
            ProjectOfficialAttribution.role == norm_role,
        )
    ).first()

    if existing is not None:
        if existing.office_title_at_time is None and office_title is not None:
            existing.office_title_at_time = office_title
        if existing.institution_id_at_time is None and inst_id is not None:
            existing.institution_id_at_time = inst_id
        if existing.administration_label is None and clean_admin is not None:
            existing.administration_label = clean_admin
        if existing.event_date is None and event_date is not None:
            existing.event_date = event_date
        existing.responsibility_scope = norm_scope
        if existing.source_url is None and clean_url is not None:
            existing.source_url = clean_url
        if existing.excerpt is None and clean_excerpt is not None:
            existing.excerpt = clean_excerpt
        if existing.source_name == "Public Record" and clean_source != "Public Record":
            existing.source_name = clean_source
        session.add(existing)
        session.flush()
        return existing

    attribution = ProjectOfficialAttribution(
        project_id=project_id,
        official_id=official_id,
        role=norm_role,
        office_title_at_time=office_title,
        institution_id_at_time=inst_id,
        administration_label=clean_admin,
        responsibility_scope=norm_scope,
        event_date=event_date,
        source_name=clean_source,
        source_url=clean_url,
        excerpt=clean_excerpt,
    )
    session.add(attribution)
    session.flush()
    return attribution


def attribute_organization(
    session: Session,
    project_id: int,
    institution_id: int,
    role: str,
    *,
    is_binding_contract: bool | None = None,
    share_pct: float | None = None,
    source_name: str = "Public Record",
    source_url: str | None = None,
    notes: str | None = None,
) -> ProjectOrganizationRole:
    """Link an institution/company/DFI to a project without conflating MOUs with binding contracts."""
    norm_role = (role or "").strip().lower()
    if norm_role not in _VALID_ORG_ROLES:
        raise ValueError(f"Unsupported organization role: {role!r}")

    if session.get(GovernmentProject, project_id) is None:
        raise ValueError(f"Project {project_id} not found.")
    if session.get(Institution, institution_id) is None:
        raise ValueError(f"Institution {institution_id} not found.")

    if share_pct is not None:
        pct = float(share_pct)
        if not math.isfinite(pct) or pct < 0.0 or pct > 100.0:
            raise ValueError(f"share_pct must be between 0 and 100, got {share_pct!r}")
    else:
        pct = None

    if norm_role == "mou_partner":
        binding = False
    elif is_binding_contract is not None:
        binding = bool(is_binding_contract)
    elif norm_role in ("contractor", "subcontractor"):
        binding = True
    else:
        binding = False

    clean_source = (source_name or "Public Record").strip() or "Public Record"
    clean_url = source_url.strip() if isinstance(source_url, str) and source_url.strip() else None
    clean_notes = notes.strip() if isinstance(notes, str) and notes.strip() else None

    existing = session.exec(
        select(ProjectOrganizationRole).where(
            ProjectOrganizationRole.project_id == project_id,
            ProjectOrganizationRole.institution_id == institution_id,
            ProjectOrganizationRole.role == norm_role,
        )
    ).first()

    if existing is not None:
        existing.is_binding_contract = binding
        if pct is not None:
            existing.share_pct = pct
        if clean_notes is not None:
            existing.notes = clean_notes
        if existing.source_url is None and clean_url is not None:
            existing.source_url = clean_url
        if existing.source_name == "Public Record" and clean_source != "Public Record":
            existing.source_name = clean_source
        session.add(existing)
        session.flush()
        return existing

    org_role = ProjectOrganizationRole(
        project_id=project_id,
        institution_id=institution_id,
        role=norm_role,
        is_binding_contract=binding,
        share_pct=pct,
        source_name=clean_source,
        source_url=clean_url,
        notes=clean_notes,
    )
    session.add(org_role)
    session.flush()
    return org_role
