"""Deterministic official-source adapters for Nigeria (NJC, State House, INEC CSV)."""
from __future__ import annotations

import csv
import html
import io
import re
from datetime import date
from typing import Any

from sqlmodel import Session, select

from app.models import (
    BRANCHES,
    INSTITUTION_KINDS,
    MANDATE_KINDS,
    AdminRegion,
    Institution,
    OfficeSeat,
    Official,
    Position,
    PositionEvidence,
    utcnow,
)
from app.people.normalize import normalize_name, official_slug, slugify, strip_honorifics
from app.people.succession import reconcile_seat_statuses

_VALID_BRANCHES = frozenset(BRANCHES)
_VALID_MANDATES = frozenset(MANDATE_KINDS)
_VALID_INST_KINDS = frozenset(INSTITUTION_KINDS)

_BRANCH_TO_INST_KIND: dict[str, str] = {
    "executive": "ministry",
    "legislative": "legislature",
    "judicial": "judiciary",
    "local_government": "local_government",
    "agency": "agency",
    "party": "political_party",
    "military": "military_academy",
    "private": "company",
    "academic": "university",
}

_NIGERIAN_STATES: tuple[str, ...] = (
    "Akwa Ibom",
    "Cross River",
    "Abia",
    "Adamawa",
    "Anambra",
    "Bauchi",
    "Bayelsa",
    "Benue",
    "Borno",
    "Delta",
    "Ebonyi",
    "Edo",
    "Ekiti",
    "Enugu",
    "Gombe",
    "Imo",
    "Jigawa",
    "Kaduna",
    "Kano",
    "Katsina",
    "Kebbi",
    "Kogi",
    "Kwara",
    "Lagos",
    "Nasarawa",
    "Niger",
    "Ogun",
    "Ondo",
    "Osun",
    "Oyo",
    "Plateau",
    "Rivers",
    "Sokoto",
    "Taraba",
    "Yobe",
    "Zamfara",
)

_MONTHS: dict[str, int] = {
    "january": 1,
    "jan": 1,
    "february": 2,
    "feb": 2,
    "march": 3,
    "mar": 3,
    "april": 4,
    "apr": 4,
    "may": 5,
    "june": 6,
    "jun": 6,
    "july": 7,
    "jul": 7,
    "august": 8,
    "aug": 8,
    "september": 9,
    "sept": 9,
    "sep": 9,
    "october": 10,
    "oct": 10,
    "november": 11,
    "nov": 11,
    "december": 12,
    "dec": 12,
}

_SCRIPT_STYLE_RE = re.compile(r"<(script|style)\b[^>]*>.*?</\1>", re.IGNORECASE | re.DOTALL)
_BLOCK_TAG_RE = re.compile(r"</?(?:p|div|li|tr|br|h[1-6]|section|article)\b[^>]*>", re.IGNORECASE)
_ANY_TAG_RE = re.compile(r"<[^>]+>")
_HSPACE_RE = re.compile(r"[ \t\r\f\v]+")
_LIST_PREFIX_RE = re.compile(r"^(?:(?:\(?\d{1,3}[.)]|\(?[a-zA-Z][.)]|[•\-–—*])\s+)")

_ISO_DATE_RE = re.compile(r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b")
_SLASH_DATE_RE = re.compile(r"\b(\d{1,2})[/-](\d{1,2})[/-](\d{4})\b")
_DMY_MONTH_RE = re.compile(
    r"\b(\d{1,2})(?:st|nd|rd|th)?\s+(?:of\s+)?("
    + "|".join(_MONTHS)
    + r"),?\s+(\d{4})\b",
    re.IGNORECASE,
)
_MDY_MONTH_RE = re.compile(
    r"\b(" + "|".join(_MONTHS) + r")\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(\d{4})\b",
    re.IGNORECASE,
)

_ABBREV_PROTECTION = (
    "Hon.",
    "Rt.",
    "Dr.",
    "Mr.",
    "Mrs.",
    "Ms.",
    "Prof.",
    "Sen.",
    "Maj.",
    "Gen.",
    "Lt.",
    "Brig.",
    "Col.",
    "Barr.",
    "Engr.",
    "Arc.",
    "Rev.",
    "Amb.",
    "Gov.",
    "No.",
    "St.",
)
_SENTENCE_SPLIT_RE = re.compile(r"(?<![A-Z])(?<!\b[A-Z]\.)\.\s+(?=[A-Z0-9])")

_EXTRA_RANK_PREFIX_RE = re.compile(
    r"^(?:DIG|AIG|CP|IGP|CG|AVM|DCP|ACP|Justice\s+Dr\.?|Hon\.?\s+Justice)\s+",
    re.IGNORECASE,
)

_INVALID_NAME_TOKENS = frozenset(
    {
        "following",
        "candidates",
        "ministers",
        "judges",
        "justices",
        "officers",
        "appointments",
        "persons",
        "heads",
        "members",
        "several",
        "various",
        "new",
        "outgoing",
        "former",
        "council",
        "senate",
        "house",
        "president",
        "governor",
        "board",
        "directors",
        "commissioners",
        "agencies",
        "parastatals",
        "committee",
        "some",
    }
)

_TRAILING_ROLE_CLAUSE_RE = re.compile(
    r"\s*(?:;|(?:\s*,)?\s+\b(?:with\s+effect\s+from|effective(?:\s+from)?|following|after|amid|pending|"
    r"whose\s+appointment|subject\s+to|in\s+an\s+acting|for\s+a\s+(?:period|term|tenure)|"
    r"to\s+replace|replacing|who\s+retired|for\s+misconduct|over\s+alleged)\b).*$",
    re.IGNORECASE,
)

_EFFECTIVE_CLAUSE_RE = re.compile(
    r"(?:effective(?:\s+from)?|with\s+effect\s+from|w\.e\.f\.?)\s+([^\n.;]+)",
    re.IGNORECASE,
)

_HONORIFIC_WORD = (
    r"(?:Hon\.?\s+Justice|Honourable\s+Justice|Honorable\s+Justice|Justice|"
    r"Rt\.?\s+Hon\.?|Honourable|Honorable|Hon\.?|Sen\.?|Senator|Prof\.?|Professor|"
    r"Dr\.?|Chief|Alhaji|Alhaja|Barr\.?|Barrister|Engr\.?|Arc\.?|Amb\.?|Ambassador|"
    r"Rev\.?|Pastor|Bishop|Sheikh|Maj\.?\s+Gen\.?|Major\s+General|Lt\.?\s+Gen\.?|"
    r"Brig\.?\s+Gen\.?|Gen\.?|General|DIG|AIG|IGP|CP|AVM|Mr\.?|Mrs\.?|Ms\.?)"
)
_NAME_STOPWORDS = r"(?:of|from|as|for|to|in|on|at|the|and|with|by|who|whose|following|effective|replacing)"
_NAME_WORD = rf"(?:(?!{_NAME_STOPWORDS}\b)[A-Z][A-Za-z.'’\-]+|de|van|al|bin|el)"
_POST_NOMINAL = r"(?:,\s*(?:SAN|GCFR|GCON|CFR|CON|OFR|OON|MFR|MON|JP|Ph\.?D\.?|mni|rtd\.?))"
_PERSON_CAPTURE = (
    rf"((?:{_HONORIFIC_WORD}\s+)*"
    rf"[A-Z][A-Za-z.'’\-]+(?:\s+{_NAME_WORD}){{1,5}}"
    rf"(?:{_POST_NOMINAL})?)"
)

# NJC extraction patterns
_NJC_APPOINT_RE = re.compile(
    rf"(?:recommended|approved)\s+(?:the\s+)?(?:appointment|elevation|confirmation)\s+of\s+"
    rf"{_PERSON_CAPTURE}\s+(?:as|to(?:\s+the)?)\s+([^\n.]+)",
    re.IGNORECASE,
)
_NJC_RECOMMEND_FOR_RE = re.compile(
    rf"(?:recommended|nominated)\s+{_PERSON_CAPTURE}\s+"
    rf"(?:for\s+appointment\s+as|for\s+elevation\s+to(?:\s+the)?|as|to(?:\s+the)?)\s+([^\n.]+)",
    re.IGNORECASE,
)
_NJC_VERB_APPOINT_RE = re.compile(
    rf"\b(?:appointed|elevated|confirmed)\s+{_PERSON_CAPTURE}\s+(?:as|to(?:\s+the)?)\s+([^\n.]+)",
    re.IGNORECASE,
)
_NJC_COMPULSORY_RETIRE_RE = re.compile(
    rf"(?:recommended|approved)\s+(?:the\s+)?compulsory\s+retirement\s+of\s+{_PERSON_CAPTURE}"
    rf"(?:\s+(?:of|from|as)\s+(?:the\s+)?([^\n.]+))?",
    re.IGNORECASE,
)
_NJC_COMPULSORY_RETIRE_FOR_RE = re.compile(
    rf"(?:recommended)\s+{_PERSON_CAPTURE}(?:\s+(?:of|from|as)\s+(?:the\s+)?([^\n.;]+?))?\s+"
    rf"for\s+compulsory\s+retirement",
    re.IGNORECASE,
)
_NJC_SUSPEND_RE = re.compile(
    rf"(?:approved\s+the\s+suspension\s+of|recommended\s+the\s+suspension\s+of|suspended|placed\s+on\s+suspension)\s+"
    rf"{_PERSON_CAPTURE}(?:\s+(?:of|from|as)\s+(?:the\s+)?([^\n.]+))?",
    re.IGNORECASE,
)
_NJC_DISCIPLINE_RE = re.compile(
    rf"\b(?:cautioned|warned|barred|sanctioned)\s+{_PERSON_CAPTURE}"
    rf"(?:\s+(?:of|from|as)\s+(?:the\s+)?([^\n.]+))?",
    re.IGNORECASE,
)
_NJC_RETIRE_OF_RE = re.compile(
    rf"(?:approved|noted|accepted)\s+(?:the\s+)?retirement\s+of\s+{_PERSON_CAPTURE}"
    rf"(?:\s+(?:of|from|as)\s+(?:the\s+)?([^\n.]+))?",
    re.IGNORECASE,
)
_NJC_RETIRE_SUBJ_RE = re.compile(
    rf"^{_PERSON_CAPTURE}\s+(?:has\s+)?retired(?:\s+(?:as|from)\s+(?:the\s+)?([^\n.]+))?",
    re.IGNORECASE,
)
_NJC_LIST_HEADING_RE = re.compile(
    r"(?:recommended|approved).*?(?:following|candidates|list).*?"
    r"(?:for\s+appointment\s+as|as|for\s+(?:retirement|compulsory\s+retirement|suspension))(?:\s+([^\n.:]+))?",
    re.IGNORECASE,
)

# State House extraction patterns
_SH_CONFIRM_RE = re.compile(
    rf"(?:confirmed(?:\s+the\s+appointment\s+of)?)\s+{_PERSON_CAPTURE}\s+as\s+([^\n.]+)",
    re.IGNORECASE,
)
_SH_APPOINT_RE = re.compile(
    rf"(?:approved\s+(?:the\s+)?(?:re-?appointment|appointment)\s+of|re-?appointed|appointed|named)\s+"
    rf"{_PERSON_CAPTURE}\s+as\s+([^\n.]+)",
    re.IGNORECASE,
)
_SH_RELIEVE_RE = re.compile(
    rf"(?:relieved)\s+{_PERSON_CAPTURE}\s+of\s+(?:his|her|their)\s+appointment(?:\s+as\s+([^\n.]+))?",
    re.IGNORECASE,
)
_SH_REMOVE_RE = re.compile(
    rf"(?:approved\s+(?:the\s+)?(?:removal|sacking|dismissal|termination)\s+of|"
    rf"removed|sacked|dismissed)\s+{_PERSON_CAPTURE}"
    rf"(?:\s+(?:as|from(?:\s+office\s+as)?)\s+([^\n.]+))?",
    re.IGNORECASE,
)
_SH_REPLACE_RE = re.compile(
    rf"(?:replaced)\s+{_PERSON_CAPTURE}\s+with\s+{_PERSON_CAPTURE}\s+as\s+([^\n.]+)",
    re.IGNORECASE,
)
_SH_LIST_HEADING_RE = re.compile(
    r"(?:approved\s+(?:the\s+)?(?:appointment|re-?appointment|removal|confirmation)\s+of\s+(?:the\s+)?following|"
    r"following\s+(?:appointments|ministers|heads|officials))",
    re.IGNORECASE,
)
_SH_LIST_ITEM_AS_RE = re.compile(rf"^{_PERSON_CAPTURE}\s+as\s+([^\n.]+)$", re.IGNORECASE)
_SH_LIST_ITEM_SEP_RE = re.compile(rf"^{_PERSON_CAPTURE}\s*(?:[-–—:]|,)\s*([^\n.]+)$")
_SH_LIST_ITEM_PAREN_RE = re.compile(rf"^{_PERSON_CAPTURE}\s*\(([^)]+)\)\s*$")
_SH_ROLE_HINT_RE = re.compile(
    r"\b(?:minister|chairman|chairperson|director|executive|secretary|governor|adviser|assistant|"
    r"commissioner|comptroller|inspector|commandant|registrar|rector|vice-chancellor|chancellor|"
    r"coordinator|ambassador|head|chief|acting|ag\.?|dg|md|ceo)\b",
    re.IGNORECASE,
)
_SH_INST_SPLIT_RE = re.compile(
    r"^(?:Acting\s+)?(?:Executive\s+)?(?:Chairman|Chairperson|Director-General|DG|Managing\s+Director|MD|"
    r"Executive\s+Director|Executive\s+Secretary|Permanent\s+Secretary|Comptroller-General|"
    r"Inspector-General|Commandant-General|Governor|Deputy\s+Governor|Registrar|"
    r"Accountant-General|Auditor-General|Chief\s+Executive\s+Officer|CEO|Rector|Vice-Chancellor|"
    r"Pro-Chancellor|Head|National\s+Coordinator|Coordinator|Commissioner|President|Secretary)\s*"
    r"(?:,|of\s+(?:the\s+)?|at\s+(?:the\s+)?|for\s+(?:the\s+)?)\s*(.+)$",
    re.IGNORECASE,
)


def _html_to_text(html_or_text: str) -> str:
    """Convert raw HTML or plain text into clean newline-delimited text."""
    raw = _SCRIPT_STYLE_RE.sub(" ", html_or_text or "")
    raw = _BLOCK_TAG_RE.sub("\n", raw)
    raw = _ANY_TAG_RE.sub(" ", raw)
    raw = html.unescape(raw)
    lines = [_HSPACE_RE.sub(" ", line).strip() for line in raw.splitlines()]
    return "\n".join(line for line in lines if line)


def _split_sentences(line: str) -> list[str]:
    """Split a text line into sentence segments without breaking Nigerian honorifics."""
    protected = line
    tokens: dict[str, str] = {}
    for idx, abbr in enumerate(_ABBREV_PROTECTION):
        placeholder = f"__ABBR{idx}__"
        if abbr in protected or abbr.lower() in protected.lower():
            pattern = re.compile(re.escape(abbr), re.IGNORECASE)
            if pattern.search(protected):
                tokens[placeholder] = abbr
                protected = pattern.sub(placeholder, protected)
    parts = _SENTENCE_SPLIT_RE.split(protected)
    restored: list[str] = []
    for part in parts:
        text = part
        for placeholder, orig in tokens.items():
            text = text.replace(placeholder, orig)
        cleaned = text.strip()
        if cleaned:
            restored.append(cleaned)
    return restored


def _parse_date(raw: str | None) -> date | None:
    """Parse ISO, slash, dash, or natural-language Nigerian press release dates."""
    text = (raw or "").strip()
    if not text:
        return None
    if len(text) == 4 and text.isdigit():
        year = int(text)
        return date(year, 1, 1) if 1900 <= year <= 2100 else None

    m_iso = _ISO_DATE_RE.search(text)
    if m_iso:
        try:
            return date(int(m_iso.group(1)), int(m_iso.group(2)), int(m_iso.group(3)))
        except ValueError:
            pass

    m_dmy = _DMY_MONTH_RE.search(text)
    if m_dmy:
        day, month_name, year = int(m_dmy.group(1)), m_dmy.group(2).lower(), int(m_dmy.group(3))
        month = _MONTHS.get(month_name)
        if month:
            try:
                return date(year, month, day)
            except ValueError:
                pass

    m_mdy = _MDY_MONTH_RE.search(text)
    if m_mdy:
        month_name, day, year = m_mdy.group(1).lower(), int(m_mdy.group(2)), int(m_mdy.group(3))
        month = _MONTHS.get(month_name)
        if month:
            try:
                return date(year, month, day)
            except ValueError:
                pass

    m_slash = _SLASH_DATE_RE.search(text)
    if m_slash:
        first, second, year = int(m_slash.group(1)), int(m_slash.group(2)), int(m_slash.group(3))
        if 1900 <= year <= 2100:
            # Prefer DD/MM/YYYY (Nigerian convention) and fall back to MM/DD/YYYY.
            for month, day in ((second, first), (first, second)):
                try:
                    return date(year, month, day)
                except ValueError:
                    continue
    return None


def _extract_effective_date(segment: str, fallback_date: date | None) -> date | None:
    m_eff = _EFFECTIVE_CLAUSE_RE.search(segment)
    if m_eff:
        parsed = _parse_date(m_eff.group(1))
        if parsed is not None:
            return parsed
    return _parse_date(segment) or fallback_date


def _clean_person_name(raw: str) -> str:
    """Clean extracted official name via strip_honorifics and trailing punctuation removal."""
    text = _HSPACE_RE.sub(" ", (raw or "")).strip(" ,.;:()[]{}\"'–—-")
    text = re.sub(r"^(?:the|newly\s+appointed)\s+", "", text, flags=re.IGNORECASE).strip()
    text = _EXTRA_RANK_PREFIX_RE.sub("", text).strip()
    clean, _ = strip_honorifics(text)
    # Run a second pass if a rank preceded an honorific (e.g., "Hon. Justice Dr. X").
    clean = _EXTRA_RANK_PREFIX_RE.sub("", clean).strip(" ,.;:()[]{}\"'–—-")
    clean, _ = strip_honorifics(clean)
    return _HSPACE_RE.sub(" ", clean).strip(" ,.;:()[]{}\"'–—-")


def _is_valid_person_name(clean_name: str) -> bool:
    if not clean_name:
        return False
    tokens = [t.strip(".,'’") for t in clean_name.split() if t.strip(".,'’")]
    if len(tokens) < 2 or len(tokens) > 7:
        return False
    if any(tok.lower() in _INVALID_NAME_TOKENS for tok in tokens):
        return False
    cap_count = sum(1 for tok in tokens if tok[0].isupper())
    return cap_count >= 2


def _clean_role_span(raw: str | None) -> str:
    if not raw:
        return ""
    text = _TRAILING_ROLE_CLAUSE_RE.sub("", raw).strip(" ,.;:()[]{}\"'–—-")
    return _HSPACE_RE.sub(" ", text)


def _extract_state_name(text: str) -> str | None:
    if not text:
        return None
    for state in _NIGERIAN_STATES:
        if re.search(rf"\b{re.escape(state)}\b", text, re.IGNORECASE):
            return state
    if re.search(r"\b(?:FCT|Federal\s+Capital\s+Territory|Abuja)\b", text, re.IGNORECASE):
        if "high court" in text.lower() or "judiciary" in text.lower() or "customary" in text.lower() or "sharia" in text.lower() or "state" in text.lower():
            return "FCT"
    return None


def _classify_njc_court(role_or_context: str) -> tuple[str, str, str | None, str]:
    """Derive (court_level, institution_name, state, normalized_office_title) for an NJC notice."""
    raw_role = _clean_role_span(role_or_context)
    low = raw_role.lower()
    state = _extract_state_name(raw_role)

    if "supreme court" in low:
        title = raw_role if ("chief justice" in low or "justice" in low) else "Justice of the Supreme Court"
        return "supreme_court", "Supreme Court of Nigeria", None, title
    if "chief justice of nigeria" in low or "cjn" in low:
        return "supreme_court", "Supreme Court of Nigeria", None, "Chief Justice of Nigeria"
    if "court of appeal" in low:
        title = raw_role if ("president" in low or "justice" in low) else "Justice of the Court of Appeal"
        return "court_of_appeal", "Court of Appeal", None, title
    if "federal high court" in low:
        title = raw_role if ("chief judge" in low or "judge" in low) else "Judge of the Federal High Court"
        return "federal_high_court", "Federal High Court", None, title
    if "national industrial court" in low:
        title = raw_role if ("president" in low or "judge" in low) else "Judge of the National Industrial Court"
        return "national_industrial_court", "National Industrial Court of Nigeria", None, title
    if "sharia court of appeal" in low:
        inst = f"Sharia Court of Appeal, {state} State" if state and state != "FCT" else (
            "Sharia Court of Appeal, FCT" if state == "FCT" else "Sharia Court of Appeal"
        )
        return "sharia_court_of_appeal", inst, state, raw_role or "Kadi, Sharia Court of Appeal"
    if "customary court of appeal" in low:
        inst = f"Customary Court of Appeal, {state} State" if state and state != "FCT" else (
            "Customary Court of Appeal, FCT" if state == "FCT" else "Customary Court of Appeal"
        )
        return "customary_court_of_appeal", inst, state, raw_role or "Judge, Customary Court of Appeal"
    if "code of conduct tribunal" in low:
        return "tribunal", "Code of Conduct Tribunal", None, raw_role or "Chairman, Code of Conduct Tribunal"
    if state == "FCT" and ("high court" in low or "chief judge" in low or "judge" in low):
        return "fct_high_court", "High Court of the FCT", "FCT", raw_role or "Judge of the High Court of the FCT"
    if state or "high court" in low or "chief judge" in low:
        if state:
            inst = f"High Court of {state} State"
            title = raw_role or f"Judge of the High Court of {state} State"
        else:
            inst = "State High Court"
            title = raw_role or "Judge of the High Court"
        return "state_high_court", inst, state, title
    return "judiciary", "Nigerian Judiciary", state, raw_role or "Judicial Officer"


def parse_njc_press_releases(html_or_text: str, *, source_url: str) -> list[dict[str, Any]]:
    """Parse National Judicial Council (NJC) press releases into structured judicial notices."""
    text = _html_to_text(html_or_text)
    if not text:
        return []

    lines = text.splitlines()
    doc_date = _parse_date(" ".join(lines[:5])) or _parse_date(text)

    results: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str, str]] = set()
    section_action: str | None = None
    section_role: str = ""

    def add_notice(raw_name: str, role_hint: str, action: str, segment: str) -> None:
        clean_name = _clean_person_name(raw_name)
        if not _is_valid_person_name(clean_name):
            return
        eff_role = _clean_role_span(role_hint) or section_role
        court_level, inst_name, state, office_title = _classify_njc_court(eff_role or segment)
        dedup_key = (clean_name.casefold(), action, office_title.casefold())
        if dedup_key in seen_keys:
            return
        seen_keys.add(dedup_key)
        results.append(
            {
                "official_name": clean_name,
                "office_title": office_title,
                "institution_name": inst_name,
                "court_level": court_level,
                "state": state,
                "action": action,
                "effective_date": _extract_effective_date(segment, doc_date),
                "excerpt": segment[:500],
                "source_name": "National Judicial Council",
                "source_url": source_url,
            }
        )

    for raw_line in lines:
        is_list_item = bool(_LIST_PREFIX_RE.match(raw_line))
        clean_line = _LIST_PREFIX_RE.sub("", raw_line).strip()
        if not clean_line:
            continue

        m_heading = _NJC_LIST_HEADING_RE.search(clean_line)
        if m_heading and not is_list_item:
            low_h = clean_line.lower()
            if "compulsory retirement" in low_h or "retirement" in low_h:
                section_action = "retirement"
            elif "suspension" in low_h:
                section_action = "suspension"
            else:
                section_action = "appointment"
            section_role = _clean_role_span(m_heading.group(1) or "")
            # Continue checking sentences in case the line also names an individual directly.

        for segment in _split_sentences(clean_line):
            matched = False
            for pattern, action in (
                (_NJC_COMPULSORY_RETIRE_RE, "retirement"),
                (_NJC_COMPULSORY_RETIRE_FOR_RE, "retirement"),
                (_NJC_SUSPEND_RE, "suspension"),
                (_NJC_DISCIPLINE_RE, "discipline"),
                (_NJC_RETIRE_OF_RE, "retirement"),
                (_NJC_RETIRE_SUBJ_RE, "retirement"),
                (_NJC_APPOINT_RE, "appointment"),
                (_NJC_RECOMMEND_FOR_RE, "appointment"),
                (_NJC_VERB_APPOINT_RE, "appointment"),
            ):
                m = pattern.search(segment)
                if m:
                    raw_name = m.group(1)
                    role_hint = m.group(2) if m.lastindex and m.lastindex >= 2 and m.group(2) else ""
                    add_notice(raw_name, role_hint, action, segment)
                    matched = True
                    break

            if not matched and is_list_item and section_action:
                # Handle list items like "Hon. Justice X - High Court of Enugu State" or "Justice X as ..."
                m_sep = re.match(rf"^{_PERSON_CAPTURE}\s*(?:[-–—:]|\bas\b|,)\s*([^\n]+)$", segment, re.IGNORECASE)
                m_paren = re.match(rf"^{_PERSON_CAPTURE}\s*\(([^)]+)\)\s*$", segment)
                if m_sep:
                    add_notice(m_sep.group(1), m_sep.group(2), section_action, segment)
                elif m_paren:
                    add_notice(m_paren.group(1), m_paren.group(2), section_action, segment)
                else:
                    add_notice(segment, section_role, section_action, segment)

    return results


def _derive_federal_institution(office_title: str) -> str:
    """Infer federal ministry, agency, or presidency institution name from an office title."""
    clean = _clean_role_span(office_title)
    if not clean:
        return "Federal Government of Nigeria"
    low = clean.lower()

    m_ministry = re.search(r"\b(?:Federal\s+)?Ministry\s+of\s+(.+)$", clean, re.IGNORECASE)
    if m_ministry:
        return f"Federal Ministry of {m_ministry.group(1).strip()}"

    m_minister = re.search(
        r"\bMinister\s+(?:of\s+State\s+(?:for|in)\s+|for\s+|of\s+)(.+)$",
        clean,
        re.IGNORECASE,
    )
    if m_minister:
        portfolio = re.sub(r"^(?:the\s+)?", "", m_minister.group(1).strip(), flags=re.IGNORECASE)
        return f"Federal Ministry of {portfolio}"

    if "inspector-general of police" in low or "nigeria police force" in low:
        return "Nigeria Police Force"
    if "chief of defence staff" in low:
        return "Defence Headquarters"
    if "chief of army staff" in low:
        return "Nigerian Army"
    if "chief of naval staff" in low:
        return "Nigerian Navy"
    if "chief of air staff" in low:
        return "Nigerian Air Force"
    if "central bank of nigeria" in low or re.search(r"\bcbn\b", low):
        return "Central Bank of Nigeria"
    if "efcc" in low or "economic and financial crimes commission" in low:
        return "Economic and Financial Crimes Commission"
    if "inec" in low or "independent national electoral commission" in low:
        return "Independent National Electoral Commission"
    if "special adviser" in low or "special assistant" in low or "chief of staff" in low or "secretary to the government" in low:
        return "State House / The Presidency"

    m_split = _SH_INST_SPLIT_RE.match(clean)
    if m_split:
        inst = m_split.group(1).strip(" ,.;:-")
        if inst:
            return inst

    return "Federal Government of Nigeria"


def parse_state_house_releases(html_or_text: str, *, source_url: str) -> list[dict[str, Any]]:
    """Parse State House / Presidency announcements into structured federal notices."""
    text = _html_to_text(html_or_text)
    if not text:
        return []

    lines = text.splitlines()
    doc_date = _parse_date(" ".join(lines[:5])) or _parse_date(text)

    results: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str, str]] = set()
    section_action: str | None = None

    def add_notice(raw_name: str, raw_role: str, action: str, segment: str) -> None:
        clean_name = _clean_person_name(raw_name)
        if not _is_valid_person_name(clean_name):
            return
        office_title = _clean_role_span(raw_role)
        is_acting = bool(
            re.search(r"\b(?:acting|ag\.?)\b", office_title, re.IGNORECASE)
            or re.search(r"\bin\s+an\s+acting\s+capacity\b", segment, re.IGNORECASE)
        )
        if is_acting and office_title and not re.search(r"\b(?:acting|ag\.?)\b", office_title, re.IGNORECASE):
            office_title = f"Acting {office_title}"
        institution_name = _derive_federal_institution(office_title)

        dedup_key = (clean_name.casefold(), action, office_title.casefold())
        if dedup_key in seen_keys:
            return
        seen_keys.add(dedup_key)
        results.append(
            {
                "official_name": clean_name,
                "office_title": office_title,
                "institution_name": institution_name,
                "action": action,
                "is_acting": is_acting,
                "effective_date": _extract_effective_date(segment, doc_date),
                "excerpt": segment[:500],
                "source_name": "State House Abuja",
                "source_url": source_url,
            }
        )

    for raw_line in lines:
        is_list_item = bool(_LIST_PREFIX_RE.match(raw_line))
        clean_line = _LIST_PREFIX_RE.sub("", raw_line).strip()
        if not clean_line:
            continue

        if _SH_LIST_HEADING_RE.search(clean_line):
            low_h = clean_line.lower()
            if "removal" in low_h or "relieved" in low_h or "sacked" in low_h:
                section_action = "removal"
            elif "confirmation" in low_h or "confirmed" in low_h:
                section_action = "confirmation"
            else:
                section_action = "appointment"

        for segment in _split_sentences(clean_line):
            m_replace = _SH_REPLACE_RE.search(segment)
            if m_replace:
                outgoing, incoming, role = m_replace.group(1), m_replace.group(2), m_replace.group(3)
                add_notice(outgoing, role, "removal", segment)
                add_notice(incoming, role, "appointment", segment)
                continue

            matched = False
            for pattern, action in (
                (_SH_RELIEVE_RE, "removal"),
                (_SH_REMOVE_RE, "removal"),
                (_SH_CONFIRM_RE, "confirmation"),
                (_SH_APPOINT_RE, "appointment"),
            ):
                m = pattern.search(segment)
                if m:
                    raw_name = m.group(1)
                    raw_role = m.group(2) if m.lastindex and m.lastindex >= 2 and m.group(2) else ""
                    add_notice(raw_name, raw_role, action, segment)
                    matched = True
                    # If the appointment sentence also states "to replace <Person>", record outgoing removal if valid.
                    m_rep_tail = re.search(rf"\b(?:to\s+replace|replacing)\s+{_PERSON_CAPTURE}\b", segment)
                    if m_rep_tail and action == "appointment":
                        add_notice(m_rep_tail.group(1), raw_role, "removal", segment)
                    break

            if not matched and (is_list_item or section_action):
                action = section_action or "appointment"
                m_as = _SH_LIST_ITEM_AS_RE.match(segment)
                m_paren = _SH_LIST_ITEM_PAREN_RE.match(segment)
                m_sep = _SH_LIST_ITEM_SEP_RE.match(segment)
                if m_as:
                    add_notice(m_as.group(1), m_as.group(2), action, segment)
                elif m_paren and _SH_ROLE_HINT_RE.search(m_paren.group(2)):
                    add_notice(m_paren.group(1), m_paren.group(2), action, segment)
                elif m_sep and _SH_ROLE_HINT_RE.search(m_sep.group(2)):
                    add_notice(m_sep.group(1), m_sep.group(2), action, segment)

    return results


def _strip_suffix(text: str, suffixes: tuple[str, ...]) -> str:
    lowered = text.casefold()
    for suffix in suffixes:
        if lowered.endswith(suffix):
            return text[: len(text) - len(suffix)].strip()
    return text


def _resolve_regions(
    regions: list[AdminRegion],
    state_raw: str,
    lga_raw: str,
) -> tuple[AdminRegion | None, AdminRegion | None]:
    states = [r for r in regions if r.kind == "state"]
    lgas = [r for r in regions if r.kind == "lga"]

    state_obj: AdminRegion | None = None
    if state_raw:
        candidates = [state_raw, _strip_suffix(state_raw, (" state",))]
        if state_raw.casefold() in ("abuja", "federal capital territory"):
            candidates.append("fct")
        for cand in candidates:
            c_fold = cand.casefold()
            c_slug = slugify(cand)
            state_obj = next(
                (
                    s
                    for s in states
                    if s.slug == c_slug
                    or s.name.casefold() == c_fold
                    or (s.code and s.code.casefold() == c_fold)
                ),
                None,
            )
            if state_obj is not None:
                break

    lga_obj: AdminRegion | None = None
    if lga_raw:
        lga_clean = _strip_suffix(
            lga_raw, (" local government area", " local government", " area council", " lga")
        )
        lga_candidates = [lga_raw, lga_clean] if lga_clean != lga_raw else [lga_raw]

        if state_obj is not None:
            pool = [r for r in lgas if r.parent_id == state_obj.id]
            for cand in lga_candidates:
                c_fold = cand.casefold()
                c_slug = slugify(cand)
                prefixed_slug = f"{state_obj.slug}-{c_slug}"
                lga_obj = next(
                    (
                        r
                        for r in pool
                        if r.name.casefold() == c_fold or r.slug == c_slug or r.slug == prefixed_slug
                    ),
                    None,
                )
                if lga_obj is not None:
                    break
        else:
            for cand in lga_candidates:
                c_fold = cand.casefold()
                c_slug = slugify(cand)
                matches = [r for r in lgas if r.name.casefold() == c_fold or r.slug == c_slug]
                if len(matches) == 1:
                    lga_obj = matches[0]
                    if lga_obj.parent_id is not None:
                        state_obj = next((s for s in states if s.id == lga_obj.parent_id), None)
                    break

    return state_obj, lga_obj


def _infer_branch_and_mandate(
    raw_branch: str,
    raw_mandate: str,
    office_title: str,
    lga_obj: AdminRegion | None,
) -> tuple[str, str]:
    low_title = office_title.lower()
    if raw_branch in _VALID_BRANCHES:
        branch = raw_branch
    elif lga_obj is not None or "local government" in low_title or "councillor" in low_title or "area council" in low_title:
        branch = "local_government"
    elif any(k in low_title for k in ("justice", "judge", "kadi", "magistrate", "chief judge", "chief justice")):
        branch = "judicial"
    elif any(k in low_title for k in ("senator", "speaker", "representative", "house of assembly", "member")):
        branch = "legislative"
    else:
        branch = "executive"

    if raw_mandate in _VALID_MANDATES:
        mandate = raw_mandate
    elif any(k in low_title for k in ("president", "governor", "senator", "representative", "chairman", "councillor", "speaker")):
        mandate = "elected"
    else:
        mandate = "appointed"

    return branch, mandate


def _infer_institution_kind(name: str, branch: str) -> str:
    low = name.casefold()
    if "court" in low or "tribunal" in low or "judiciary" in low:
        return "judiciary"
    if "senate" in low or "house of representatives" in low or "house of assembly" in low or "assembly" in low:
        return "legislature"
    if "local government" in low or "area council" in low or "lga" in low:
        return "local_government"
    if "state government" in low:
        return "state_government"
    if "ministry" in low or "presidency" in low or "state house" in low:
        return "ministry"
    if "commission" in low or "agency" in low or "authority" in low or "service" in low or "bank" in low:
        return "agency"
    kind = _BRANCH_TO_INST_KIND.get(branch, "other")
    return kind if kind in _VALID_INST_KINDS else "other"


def _get_or_create_institution(
    session: Session,
    name: str,
    *,
    kind: str,
    region_id: int | None = None,
) -> Institution:
    base_slug = slugify(name)
    norm = normalize_name(name) or base_slug
    inst = session.exec(select(Institution).where(Institution.slug == base_slug)).first()
    if inst is None:
        inst = session.exec(select(Institution).where(Institution.normalized_name == norm)).first()
    if inst is not None:
        return inst

    slug = base_slug
    idx = 2
    while session.exec(select(Institution.id).where(Institution.slug == slug)).first() is not None:
        slug = f"{base_slug}-{idx}"
        idx += 1

    inst = Institution(
        slug=slug,
        name=name,
        normalized_name=norm,
        kind=kind if kind in _VALID_INST_KINDS else "other",
        country_code="NG",
        region_id=region_id,
        active=True,
    )
    session.add(inst)
    session.flush()
    return inst


def _resolve_or_create_seat(
    session: Session,
    *,
    seat_slug_raw: str,
    office_title: str,
    institution_name: str,
    state_obj: AdminRegion | None,
    lga_obj: AdminRegion | None,
    branch: str,
    mandate_kind: str,
) -> tuple[OfficeSeat, Institution]:
    clean_seat_slug = slugify(seat_slug_raw) if seat_slug_raw else ""
    if clean_seat_slug:
        existing_seat = session.exec(select(OfficeSeat).where(OfficeSeat.slug == clean_seat_slug)).first()
        if existing_seat is not None:
            inst = session.get(Institution, existing_seat.institution_id)
            if inst is None:
                inst = _get_or_create_institution(
                    session,
                    institution_name or "Federal Government of Nigeria",
                    kind=_infer_institution_kind(institution_name or "", existing_seat.branch),
                    region_id=existing_seat.region_id,
                )
            return existing_seat, inst

    region_id = lga_obj.id if lga_obj else (state_obj.id if state_obj else None)
    if institution_name:
        inst = _get_or_create_institution(
            session,
            institution_name,
            kind=_infer_institution_kind(institution_name, branch),
            region_id=region_id,
        )
    elif lga_obj is not None:
        inst = _get_or_create_institution(
            session,
            f"{lga_obj.name} Local Government Council",
            kind="local_government",
            region_id=lga_obj.id,
        )
    elif state_obj is not None:
        inst = _get_or_create_institution(
            session,
            f"{state_obj.name} State Government",
            kind="state_government",
            region_id=state_obj.id,
        )
    else:
        inst = _get_or_create_institution(
            session,
            "Federal Government of Nigeria",
            kind=_BRANCH_TO_INST_KIND.get(branch, "ministry"),
            region_id=None,
        )

    assert inst.id is not None

    if not clean_seat_slug:
        low_title = office_title.lower()
        canonical_slug = ""
        if lga_obj is not None and "chairman" in low_title and "deputy" not in low_title and "vice" not in low_title:
            canonical_slug = f"chairman-{lga_obj.slug}"
        elif state_obj is not None and "governor" in low_title and "deputy" not in low_title:
            canonical_slug = f"governor-{state_obj.slug}"
        if canonical_slug:
            canonical_seat = session.exec(select(OfficeSeat).where(OfficeSeat.slug == canonical_slug)).first()
            if canonical_seat is not None:
                return canonical_seat, inst

        existing_by_title = session.exec(
            select(OfficeSeat).where(
                OfficeSeat.institution_id == inst.id,
                OfficeSeat.title == office_title,
            )
        ).first()
        if existing_by_title is not None:
            return existing_by_title, inst

        base = slugify(office_title)
        if lga_obj is not None and lga_obj.slug not in base:
            base = f"{base}-{lga_obj.slug}"
        elif state_obj is not None and state_obj.slug not in base:
            base = f"{base}-{state_obj.slug}"
        clean_seat_slug = base
        idx = 2
        while session.exec(select(OfficeSeat.id).where(OfficeSeat.slug == clean_seat_slug)).first() is not None:
            clean_seat_slug = f"{base}-{idx}"
            idx += 1

    seat = OfficeSeat(
        slug=clean_seat_slug,
        title=office_title or clean_seat_slug.replace("-", " ").title(),
        institution_id=inst.id,
        region_id=region_id,
        branch=branch,
        mandate_kind=mandate_kind,
        occupancy_status="incumbent_unknown",
    )
    session.add(seat)
    session.flush()
    return seat, inst


def _unique_official_slug(session: Session, raw_name: str) -> str:
    base_slug = official_slug(raw_name)
    slug = base_slug
    idx = 2
    while session.exec(select(Official.id).where(Official.slug == slug)).first() is not None:
        slug = f"{base_slug}-{idx}"
        idx += 1
    return slug


def _find_disambiguated_official(
    session: Session,
    *,
    norm_name: str,
    seat: OfficeSeat,
    institution: Institution,
    state_obj: AdminRegion | None,
    lga_obj: AdminRegion | None,
) -> Official | None:
    """Match an existing Official ONLY when disambiguated by seat, region, or institution."""
    raw_candidates = list(session.exec(select(Official).where(Official.normalized_name == norm_name)))
    if not raw_candidates:
        return None

    resolved_candidates: list[Official] = []
    seen_ids: set[int] = set()
    for cand in raw_candidates:
        target = cand
        if target.publication_status == "merged" and target.merged_into_id:
            merged_target = session.get(Official, target.merged_into_id)
            if merged_target is not None:
                target = merged_target
        if target.id is not None and target.id not in seen_ids and target.publication_status != "merged":
            seen_ids.add(target.id)
            resolved_candidates.append(target)

    target_state_id = state_obj.id if state_obj else None
    target_lga_id = lga_obj.id if lga_obj else None

    for cand in resolved_candidates:
        # Reject explicit state or LGA conflicts so homonyms across different states never collapse.
        if target_state_id is not None and cand.state_region_id is not None and cand.state_region_id != target_state_id:
            continue
        if target_lga_id is not None and cand.lga_region_id is not None and cand.lga_region_id != target_lga_id:
            continue

        positions = list(session.exec(select(Position).where(Position.official_id == cand.id)))

        # 1. Exact seat match
        if seat.id is not None and any(
            p.seat_id == seat.id or (p.seat_slug and p.seat_slug == seat.slug) for p in positions
        ):
            return cand
        # 2. LGA match
        if target_lga_id is not None and cand.lga_region_id == target_lga_id:
            return cand
        # 3. State match (without conflicting LGA)
        if target_state_id is not None and cand.state_region_id == target_state_id:
            return cand
        # 4. Current (or linked) institution match
        if institution.id is not None and any(
            p.institution_id == institution.id and (p.temporal_status == "current" or p.ended_on is None)
            for p in positions
        ):
            return cand

    return None


def _parse_bool(raw: str | None) -> bool:
    return (raw or "").strip().lower() in {"1", "true", "yes", "y", "acting"}


def ingest_inec_officials_csv(
    session: Session,
    csv_text: str,
    *,
    source_name: str = "INEC Official List",
    source_url: str = "",
) -> dict[str, Any]:
    """Ingest INEC/official roster CSV rows into Officials, OfficeSeats, Positions, and PositionEvidence."""
    text = (csv_text or "").lstrip("\ufeff")
    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames:
        return {
            "rows_processed": 0,
            "officials_created": 0,
            "officials_matched": 0,
            "positions_upserted": 0,
            "seats_reconciled": 0,
            "errors": [],
        }

    reader.fieldnames = [re.sub(r"[\s\-]+", "_", (h or "").strip().lower()) for h in reader.fieldnames]
    regions = list(session.exec(select(AdminRegion)))
    regions_by_id = {r.id: r for r in regions if r.id is not None}

    rows_processed = 0
    officials_created = 0
    officials_matched = 0
    positions_upserted = 0
    errors: list[str] = []

    for row_num, raw_row in enumerate(reader, start=2):
        row = {k: (v or "").strip() for k, v in raw_row.items() if k}
        if not any(row.values()):
            continue

        raw_name = row.get("full_name") or row.get("name") or ""
        if not raw_name:
            errors.append(f"Row {row_num}: missing required 'full_name' or 'name'.")
            continue

        seat_slug_raw = row.get("seat_slug", "")
        office_title = row.get("office_title") or row.get("title") or ""
        if not seat_slug_raw and not office_title:
            errors.append(f"Row {row_num} ({raw_name}): missing 'seat_slug' or 'office_title'.")
            continue

        clean_name, honorifics = strip_honorifics(raw_name)
        norm_name = normalize_name(raw_name)
        if not norm_name:
            errors.append(f"Row {row_num}: could not normalize name {raw_name!r}.")
            continue

        rows_processed += 1
        state_obj, lga_obj = _resolve_regions(regions, row.get("state", ""), row.get("lga", ""))
        branch, mandate_kind = _infer_branch_and_mandate(
            row.get("branch", "").lower(),
            row.get("mandate_kind", "").lower(),
            office_title,
            lga_obj,
        )
        institution_name = row.get("institution_name") or row.get("institution") or ""

        seat, institution = _resolve_or_create_seat(
            session,
            seat_slug_raw=seat_slug_raw,
            office_title=office_title,
            institution_name=institution_name,
            state_obj=state_obj,
            lga_obj=lga_obj,
            branch=branch,
            mandate_kind=mandate_kind,
        )

        # Backfill state/LGA context from seat region if CSV omitted state/lga columns.
        if lga_obj is None and state_obj is None and seat.region_id is not None:
            seat_region = regions_by_id.get(seat.region_id)
            if seat_region is not None:
                if seat_region.kind == "lga":
                    lga_obj = seat_region
                    if seat_region.parent_id is not None:
                        state_obj = regions_by_id.get(seat_region.parent_id)
                elif seat_region.kind == "state":
                    state_obj = seat_region

        party_raw = row.get("party", "")
        party_slug = slugify(party_raw) if party_raw else None
        honorifics_str = ", ".join(honorifics) if honorifics else None

        official = _find_disambiguated_official(
            session,
            norm_name=norm_name,
            seat=seat,
            institution=institution,
            state_obj=state_obj,
            lga_obj=lga_obj,
        )

        if official is None:
            official = Official(
                slug=_unique_official_slug(session, clean_name or raw_name),
                name=clean_name or raw_name,
                normalized_name=norm_name,
                honorifics=honorifics_str,
                state_region_id=state_obj.id if state_obj else None,
                lga_region_id=lga_obj.id if lga_obj else None,
                party_slug=party_slug,
                publication_status="verified",
                active=True,
            )
            session.add(official)
            session.flush()
            officials_created += 1
        else:
            if honorifics_str and not official.honorifics:
                official.honorifics = honorifics_str
            if state_obj is not None and official.state_region_id is None:
                official.state_region_id = state_obj.id
            if lga_obj is not None and official.lga_region_id is None:
                official.lga_region_id = lga_obj.id
            if party_slug and not official.party_slug:
                official.party_slug = party_slug
            official.publication_status = "verified"
            official.updated_at = utcnow()
            session.add(official)
            session.flush()
            officials_matched += 1

        if official.id is None or institution.id is None:
            continue

        parsed_date = _parse_date(row.get("start_date") or row.get("started_on"))
        is_acting_bool = _parse_bool(row.get("is_acting"))
        row_url = row.get("source_url") or source_url
        pos_title = office_title or seat.title
        now = utcnow()

        existing_pos = session.exec(
            select(Position).where(
                Position.official_id == official.id,
                Position.seat_id == seat.id,
                Position.ended_on.is_(None),  # type: ignore[union-attr]
            )
        ).first()
        if existing_pos is None:
            existing_pos = session.exec(
                select(Position).where(
                    Position.official_id == official.id,
                    Position.seat_slug == seat.slug,
                    Position.ended_on.is_(None),  # type: ignore[union-attr]
                )
            ).first()
        if existing_pos is None:
            existing_pos = session.exec(
                select(Position).where(
                    Position.official_id == official.id,
                    Position.institution_id == institution.id,
                    Position.title == pos_title,
                    Position.ended_on.is_(None),  # type: ignore[union-attr]
                )
            ).first()

        if existing_pos is None:
            pos = Position(
                official_id=official.id,
                institution_id=institution.id,
                seat_id=seat.id,
                seat_slug=seat.slug,
                title=pos_title,
                branch=seat.branch,
                mandate_kind=seat.mandate_kind,
                is_acting=is_acting_bool,
                started_on=parsed_date,
                temporal_status="current",
                temporal_basis="corroborated",
                source_name=source_name,
                source_url=row_url,
                last_confirmed_at=now,
            )
            session.add(pos)
            session.flush()
        else:
            pos = existing_pos
            pos.seat_id = seat.id
            pos.seat_slug = seat.slug
            pos.title = pos_title
            pos.branch = seat.branch
            pos.mandate_kind = seat.mandate_kind
            pos.is_acting = is_acting_bool
            if parsed_date is not None:
                pos.started_on = parsed_date
            pos.temporal_status = "current"
            pos.temporal_basis = "corroborated"
            pos.source_name = source_name
            pos.source_url = row_url
            pos.last_confirmed_at = now
            session.add(pos)
            session.flush()

        positions_upserted += 1

        if pos.id is not None:
            existing_evidence = session.exec(
                select(PositionEvidence).where(
                    PositionEvidence.position_id == pos.id,
                    PositionEvidence.source_name == source_name,
                    PositionEvidence.source_url == row_url,
                    PositionEvidence.stance == "corroborates_current",
                )
            ).first()
            if existing_evidence is None:
                session.add(
                    PositionEvidence(
                        position_id=pos.id,
                        source_name=source_name,
                        source_url=row_url,
                        stance="corroborates_current",
                        excerpt=f"{official.name} confirmed as {pos.title} ({institution.name}) via {source_name}.",
                    )
                )

    session.flush()
    reconcile_summary = reconcile_seat_statuses(session)
    session.commit()

    return {
        "rows_processed": rows_processed,
        "officials_created": officials_created,
        "officials_matched": officials_matched,
        "positions_upserted": positions_upserted,
        "seats_reconciled": int(reconcile_summary.get("updated", 0)),
        "errors": errors,
    }
