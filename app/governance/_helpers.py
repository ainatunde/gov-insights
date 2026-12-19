"""Shared deterministic normalization, institution-matching, and sector helpers for governance."""
from __future__ import annotations

import json
import re
from typing import Any

from sqlmodel import Session, select

from app.models import Institution, utcnow
from app.people.normalize import fold_ascii, slugify

_SPACE_RE = re.compile(r"\s+")
_PUNCT_RE = re.compile(r"[^\w\s]+")
_PAREN_ACRONYM_RE = re.compile(r"\(([A-Z][A-Z0-9]{1,11})\)")

_SECTOR_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "finance",
        re.compile(
            r"\b(?:cbn|central\s+bank|monetary\s+policy|mpr|crr|cash\s+reserve|forex|foreign\s+exchange|"
            r"fx\s+(?:circular|market|directive|window)|naira|firs|tax(?:es|ation)?|vat|withholding\s+tax|"
            r"fiscal|budget|debt\s+management|dmo|securities\s+and\s+exchange|capital\s+market|"
            r"banking|fintech|imto|payment\s+service|customs\s+duty|excise|insurance|naicom|pencom|pension|ndic)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "energy_power",
        re.compile(
            r"\b(?:nerc|electricity|tariff|myto|disco|genco|band\s+a|power\s+plant|power\s+grid|"
            r"substation|transmission|solar|hydro(?:electric)?|megawatt|\bmw\b|petroleum|petrol|pms|"
            r"diesel|gas\s+pipeline|nmdpra|nuprc|nnpc|refiner(?:y|ies)|energy)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "transport",
        re.compile(
            r"\b(?:highway|expressway|coastal\s+road|road|bridge|flyover|rail(?:way)?|light\s+rail|"
            r"airport|aviation|ncaa|seaport|maritime|nimasa|port|ferry|transport(?:ation)?)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "technology_digital",
        re.compile(
            r"\b(?:ncc|telecom(?:munications)?|spectrum|broadband|fib(?:re|er)\s+optic|nitda|"
            r"digital|ict|cyber(?:security)?|data\s+protection|ndpc|satellite|data\s+cent(?:re|er))\b",
            re.IGNORECASE,
        ),
    ),
    (
        "education_health",
        re.compile(
            r"\b(?:nafdac|pharma(?:ceutical)?|drug|food\s+safety|hospital|health(?:care)?|medical|"
            r"vaccine|school|universit(?:y|ies)|education|tetfund|polytechnic)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "agriculture",
        re.compile(
            r"\b(?:agricultur(?:e|al)|agro[- ]industrial|irrigation|food\s+security|fertilizer|grain|livestock|farming)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "housing",
        re.compile(
            r"\b(?:housing|urban\s+renewal|mass\s+housing|mortgage|real\s+estate)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "industrial",
        re.compile(
            r"\b(?:industrial|manufacturing|steel|cement|free\s+trade\s+zone|special\s+economic\s+zone|"
            r"petrochemical|standards\s+organisation)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "water",
        re.compile(
            r"\b(?:water\s+(?:supply|scheme|resources|treatment)|dam|sanitation|drainage)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "security",
        re.compile(
            r"\b(?:defence|defense|military|armed\s+forces|police|national\s+security|border\s+security)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "trade",
        re.compile(
            r"\b(?:trade|export|import|afcfta|commerce|fccpc|consumer\s+protection)\b",
            re.IGNORECASE,
        ),
    ),
)


def clean_whitespace(text: str | None) -> str:
    """Collapse repeated whitespace and trim edges."""
    return _SPACE_RE.sub(" ", (text or "").strip())


def normalize_title_key(title: str) -> str:
    """Return lowercase punctuation-stripped ASCII title key for deterministic deduplication."""
    ascii_text = fold_ascii(title or "").lower()
    cleaned = _PUNCT_RE.sub(" ", ascii_text)
    return _SPACE_RE.sub(" ", cleaned).strip()


def unique_slug(session: Session, model: type[Any], title: str, fallback: str = "item") -> str:
    """Allocate a unique slug for a SQLModel table with a ``slug`` column."""
    base_slug = slugify(title)[:120].strip("-") or fallback
    existing = set(
        session.exec(select(model.slug).where(model.slug.like(f"{base_slug}%")))
    )
    if base_slug not in existing:
        return base_slug
    suffix = 2
    while f"{base_slug}-{suffix}" in existing:
        suffix += 1
    return f"{base_slug}-{suffix}"


def next_prefixed_uid(
    session: Session,
    model: type[Any],
    prefix: str,
    year: int | None = None,
) -> str:
    """Allocate the next unique canonical UID in ``{prefix}-{year}-{seq:04d}`` format."""
    yr = year if year is not None else utcnow().year
    stem = f"{prefix}-{yr}-"
    existing_uids = {
        uid
        for uid in session.exec(
            select(model.canonical_uid).where(
                model.canonical_uid.is_not(None),
                model.canonical_uid.like(f"{stem}%"),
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


def classify_governance_sector(text: str, *, default: str = "governance") -> str:
    """Deterministically classify a Nigerian decision or policy text into a sector."""
    hay = clean_whitespace(fold_ascii(text))
    if not hay:
        return default
    for sector, pattern in _SECTOR_PATTERNS:
        if pattern.search(hay):
            return sector
    return default


def _parse_aliases(aliases_json: str | None) -> list[str]:
    if not aliases_json:
        return []
    try:
        loaded = json.loads(aliases_json)
    except (ValueError, TypeError):
        return []
    if not isinstance(loaded, list):
        return []
    return [str(a).strip() for a in loaded if isinstance(a, str) and a.strip()]


def match_institution(
    institutions: list[Institution],
    text: str,
    *,
    source_name: str = "",
    exclude_acronyms: frozenset[str] = frozenset(),
) -> Institution | None:
    """Match an active ``Institution`` by full name, alias, or uppercase acronym in text."""
    combined = f"{text} {source_name}".strip()
    if not combined:
        return None
    hay_ascii = fold_ascii(combined)
    hay_lower = hay_ascii.lower()

    # Pass 1: longest full name / alias match (stripped of trailing parenthetical acronyms).
    for inst in institutions:
        candidates = [inst.name, *_parse_aliases(inst.aliases_json)]
        for raw_name in candidates:
            name_clean = clean_whitespace(fold_ascii(raw_name))
            stripped = clean_whitespace(_PAREN_ACRONYM_RE.sub("", name_clean))
            for variant in (name_clean, stripped):
                if len(variant) < 4:
                    continue
                if re.search(rf"(?<!\w){re.escape(variant.lower())}(?!\w)", hay_lower):
                    return inst

    # Pass 2: case-sensitive acronym match from parentheticals (e.g., "(CBN)", "(NERC)").
    for inst in institutions:
        for raw_name in (inst.name, *_parse_aliases(inst.aliases_json)):
            for acro in _PAREN_ACRONYM_RE.findall(raw_name or ""):
                if acro.upper() in exclude_acronyms:
                    continue
                if re.search(rf"(?<!\w){re.escape(acro)}(?!\w)", hay_ascii):
                    return inst

    return None
