"""Deterministic Nigerian honorific & name normalization."""
from __future__ import annotations

import re
import unicodedata

# Ordered longest/most-specific first so multi-word titles strip cleanly.
HONORIFIC_PREFIXES = (
    "hon. justice",
    "honourable justice",
    "honorable justice",
    "justice",
    "rt. hon.",
    "rt hon",
    "honourable",
    "honorable",
    "hon.",
    "senator",
    "sen.",
    "his excellency",
    "her excellency",
    "maj. gen.",
    "major general",
    "lt. gen.",
    "brig. gen.",
    "air vice marshal",
    "rear admiral",
    "vice admiral",
    "admiral",
    "gen.",
    "general",
    "col.",
    "prof.",
    "professor",
    "dr.",
    "chief",
    "alhaji",
    "alhaja",
    "barr.",
    "barrister",
    "engr.",
    "arc.",
    "amb.",
    "ambassador",
    "rev.",
    "pastor",
    "bishop",
    "sheikh",
    "oba",
    "emir",
    "obi",
    "igwe",
    "ezeugo",
    "prince",
    "princess",
    "otunba",
    "high chief",
    "mr.",
    "mrs.",
    "ms.",
)

POST_NOMINALS = (
    "san",
    "gcfr",
    "gcon",
    "cfr",
    "con",
    "ofr",
    "oon",
    "mfr",
    "mon",
    "rtd.",
    "rtd",
    "phd",
    "ph.d",
    "mni",
    "fca",
    "fnse",
    "jp",
)

_PREFIX_RE = re.compile(
    r"^(?:" + "|".join(re.escape(p) for p in HONORIFIC_PREFIXES) + r")(?:\s+|\b)",
    re.IGNORECASE,
)
_POST_RE = re.compile(
    r"(?:,\s*|\s+)(?:" + "|".join(re.escape(p) for p in POST_NOMINALS) + r")\.?$",
    re.IGNORECASE,
)
_SPACE_RE = re.compile(r"\s+")
_SLUG_RE = re.compile(r"[^a-z0-9]+")


def fold_ascii(text: str) -> str:
    norm = unicodedata.normalize("NFKD", text or "")
    return "".join(ch for ch in norm if not unicodedata.combining(ch))


def strip_honorifics(raw_name: str) -> tuple[str, list[str]]:
    """Return `(clean_name, extracted_honorifics)` without mutating middle names."""
    text = _SPACE_RE.sub(" ", (raw_name or "").strip())
    found: list[str] = []

    changed = True
    while changed and text:
        changed = False
        m = _PREFIX_RE.match(text)
        if m:
            found.append(m.group(0).strip())
            text = text[m.end():].lstrip(" ,.")
            changed = True
            continue
        m_post = _POST_RE.search(text)
        if m_post:
            found.append(m_post.group(0).strip(" ,"))
            text = text[: m_post.start()].rstrip(" ,.")
            changed = True

    return _SPACE_RE.sub(" ", text).strip(), found


def normalize_name(raw_name: str) -> str:
    """Canonical lowercase ASCII name for deduplication & matching."""
    clean, _ = strip_honorifics(raw_name)
    ascii_name = fold_ascii(clean).lower()
    ascii_name = re.sub(r"[^\w\s-]", " ", ascii_name)
    return _SPACE_RE.sub(" ", ascii_name).strip()


def slugify(text: str) -> str:
    clean = fold_ascii(text).lower().strip()
    return _SLUG_RE.sub("-", clean).strip("-") or "item"


def official_slug(raw_name: str) -> str:
    clean, _ = strip_honorifics(raw_name)
    return slugify(clean or raw_name)
