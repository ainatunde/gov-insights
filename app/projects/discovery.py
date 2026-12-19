"""Deterministic, evidence-based project and commitment discovery from CuratedItem records."""
from __future__ import annotations

import logging
import re
from datetime import date
from typing import Any

from sqlmodel import Session, select

from app.models import (
    FINANCIAL_STAGE_KINDS,
    PROJECT_COMMITMENT_KINDS,
    PROJECT_STATUSES,
    AdminRegion,
    CuratedItem,
    CuratedItemOfficial,
    Official,
    ProjectFinancialItem,
    ProjectStatusEvent,
    Source,
)
from app.people.normalize import fold_ascii
from app.projects.registry import (
    attribute_official,
    is_valid_transition,
    record_financial_item,
    record_status_event,
    reporting_origin,
    resolve_or_create_project,
)

log = logging.getLogger("projects.discovery")

_SPACE_RE = re.compile(r"\s+")
_WIRE_SUFFIX_RE = re.compile(r"\s+[-|–—]\s+([^|\-–—]{2,60})$")
_LEADING_PREFIX_RE = re.compile(
    r"^(?:\[?(?:breaking|just in|update|watch|photos|video|exclusive)\]?\s*[:\-–—]\s*)+",
    re.IGNORECASE,
)

# Project / capital commitment domain cues (must co-occur with lifecycle cues).
_DOMAIN_INDICATOR_RE = re.compile(
    r"\b(?:"
    r"projects?|contracts?|concessions?|ppp|public[- ]private\s+partnership|"
    r"mous?|memorandums?\s+of\s+understanding|bilateral\s+agreements?|"
    r"investment\s+commitments?|fdi|foreign\s+direct\s+investment|"
    r"infrastructure|highways?|expressways?|roads?|dual\s+carriageways?|bridges?|flyovers?|interchanges?|"
    r"rail(?:way|ways|road)?s?|light\s+rail|airports?|runways?|seaports?|deep\s+sea\s+ports?|ports?|terminals?|"
    r"power\s+plants?|hydroelectric|hydro\s+power|solar\s+(?:plant|farm|grid|project)|"
    r"substations?|transmission\s+lines?|power\s+grid|pipelines?|refiner(?:y|ies)|"
    r"dams?|irrigation|water\s+(?:scheme|project|supply|plant)|"
    r"housing\s+(?:units|estate|project)|hospitals?|medical\s+cent(?:re|er)s?|"
    r"schools?|universit(?:y|ies)|broadband|fib(?:re|er)\s+optic|data\s+cent(?:re|er)s?|"
    r"industrial\s+parks?|agro[- ]industrial|free\s+trade\s+zones?|special\s+economic\s+zones?|"
    r"fec\s+approv(?:es?|ed)|bpp"
    r")\b",
    re.IGNORECASE,
)

# Explicit binding contract / procurement wording (distinguishes binding awards from MOUs).
_BINDING_CONTRACT_RE = re.compile(
    r"\b(?:"
    r"contracts?\s+awarded|awards?\s+(?:[\w\s$₦€£.,-]{0,45}\s+)?contracts?|"
    r"concessions?\s+awarded|awards?\s+(?:[\w\s$₦€£.,-]{0,45}\s+)?concessions?|"
    r"fec\s+approv(?:es?|ed)\s+(?:[\w\s$₦€£.,-]{0,45}\s+)?(?:contracts?|procurement|concessions?|projects?)|"
    r"bpp\s+(?:clears?|approv(?:es?|ed))|"
    r"wins?\s+(?:[\w\s$₦€£.,-]{0,35}\s+)?contracts?|"
    r"signs?\s+(?:[\w\s$₦€£.,-]{0,35}\s+)?(?:epc|construction|supply|binding)\s+contracts?|"
    r"epc\s+contracts?|binding\s+contracts?|re[- ]?award(?:s|ed)|"
    r"contractor\s+(?:replaced|changed|appointed|selected)"
    r")\b",
    re.IGNORECASE,
)

# Preliminary MOU / non-binding agreement wording.
_MOU_RE = re.compile(
    r"\b(?:"
    r"mous?|memorandums?\s+of\s+understanding|letters?\s+of\s+intent|"
    r"framework\s+agreements?|agreements?\s+in\s+principle|"
    r"bilateral\s+(?:agreement|pact|mou)|investment\s+(?:pact|mou|commitment)|"
    r"preliminary\s+agreement"
    r")\b",
    re.IGNORECASE,
)

_BILATERAL_RE = re.compile(
    r"\b(?:bilateral\s+(?:agreement|pact|mou|deal)|nigeria[- ,]+(?:china|morocco|germany|india|france|uk|us|usa|uae|turkey|japan|korea|qatar|saudi))\b",
    re.IGNORECASE,
)
_FDI_RE = re.compile(
    r"\b(?:fdi|foreign\s+direct\s+investment|investment\s+commitment|foreign\s+investor|direct\s+investment)\b",
    re.IGNORECASE,
)
_PPP_RE = re.compile(
    r"\b(?:ppp|public[- ]private\s+partnership|concession(?:aire)?|build[- ]operate[- ]transfer|\bbot\b)\b",
    re.IGNORECASE,
)

# Event / lifecycle detection patterns (evaluated on headline first, then full text).
_CANCELLATION_RE = re.compile(
    r"\b(?:cancels?|cancelled|canceled|terminates?\s+(?:the\s+)?(?:contract|concession|agreement|project|deal)|"
    r"revokes?\s+(?:the\s+)?(?:contract|concession)|scraps?\s+(?:the\s+)?(?:project|contract))\b",
    re.IGNORECASE,
)
_SUSPENSION_RE = re.compile(
    r"\b(?:suspends?|suspended|halts?|halted|freezes?|froze|puts?\s+on\s+hold)\b",
    re.IGNORECASE,
)
_COMMISSIONING_RE = re.compile(
    r"\b(?:commissions?|commissioned|inaugurates?|inaugurated|hands?\s+over\s+(?:completed\s+)?project|"
    r"flags?\s+off\s+operations)\b",
    re.IGNORECASE,
)
_OPERATIONAL_RE = re.compile(
    r"\b(?:begins?\s+(?:commercial\s+)?operations?|commences?\s+(?:commercial\s+)?operations?|"
    r"starts?\s+(?:commercial\s+)?operations?|now\s+operational|becomes?\s+operational|"
    r"passenger\s+service\s+begins|starts?\s+generating\s+power|delivering\s+power)\b",
    re.IGNORECASE,
)
_PROBE_RE = re.compile(
    r"\b(?:probes?|probing|probed|senate\s+investigates?|house\s+investigates?|reps?\s+investigate|"
    r"committee\s+investigates?|efcc\s+investigates?|icpc\s+investigates?|summons?\s+contractor|"
    r"launches?\s+(?:a\s+)?probe|orders?\s+probe)\b",
    re.IGNORECASE,
)
_COST_REVISION_RE = re.compile(
    r"\b(?:cost\s+revis(?:ed|ion)|revises?\s+(?:[\w\s]{0,25}\s+)?cost|"
    r"reviewed?\s+upward|upward\s+review|cost\s+escalation|cost\s+overrun|"
    r"contract\s+variation|variation\s+sum|cost\s+jumps?)\b",
    re.IGNORECASE,
)
_DELAY_RE = re.compile(
    r"\b(?:delays?|delayed|stalls?|stalled|behind\s+schedule|slow\s+pace|postponed|"
    r"setback|abandoned|uncompleted|funding\s+shortfall)\b",
    re.IGNORECASE,
)
_GROUNDBREAKING_RE = re.compile(
    r"\b(?:groundbreaking|breaks?\s+ground|broke\s+ground|sod[- ]turning|"
    r"flags?\s+off\s+(?:construction|work)|flag[- ]off|"
    r"mobili[sz]es?\s+to\s+site|mobili[sz]ation)\b",
    re.IGNORECASE,
)
_UNDER_IMPLEMENTATION_RE = re.compile(
    r"\b(?:under\s+construction|construction\s+ongoing|work\s+ongoing|under\s+implementation|"
    r"reaches?\s+\d{1,3}%\s+completion|progress(?:es|ing)\s+on\s+site)\b",
    re.IGNORECASE,
)
_FUNDING_SECURED_RE = re.compile(
    r"\b(?:secures?\s+(?:[\w\s$₦€£.,-]{0,30}\s+)?(?:loan|financing|funding|credit|facility|grant)|"
    r"funding\s+secured|financing\s+secured|financial\s+close|"
    r"approves?\s+(?:[\w\s$₦€£.,-]{0,30}\s+)?(?:loan|financing|credit\s+facility|grant)|"
    r"releases?\s+(?:counterpart\s+)?fund(?:s|ing)?)\b",
    re.IGNORECASE,
)
_FUNDING_PLEDGE_RE = re.compile(
    r"\b(?:pledges?\s+(?:[\w\s$₦€£.,-]{0,30}\s+)?(?:loan|credit|financing|funding|facility)|"
    r"loan\s+pledge|financing\s+pledge|credit\s+facility\s+offer(?:ed)?|"
    r"seeks?\s+(?:[\w\s$₦€£.,-]{0,25}\s+)?(?:loan|financing))\b",
    re.IGNORECASE,
)
_SIGNING_RE = re.compile(
    r"\b(?:signs?\s+(?:[\w\s$₦€£.,-]{0,40}\s+)?(?:mou|memorandum\s+of\s+understanding|"
    r"bilateral\s+agreement|framework\s+agreement|investment\s+pact|agreement|pact)|"
    r"(?:mou|memorandum\s+of\s+understanding|bilateral\s+agreement)\s+signed)\b",
    re.IGNORECASE,
)
_ANNOUNCEMENT_RE = re.compile(
    r"\b(?:announces?|announced|unveils?|unveiled|plans?\s+to\s+build|proposes?|proposed|"
    r"commits?\s+to\s+invest|pledges?\s+(?:[\w\s$₦€£.,-]{0,25}\s+)?investment|"
    r"approved\s+in\s+principle)\b",
    re.IGNORECASE,
)

# Sector detection patterns (ordered from specific to broad).
_SECTOR_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "transport",
        re.compile(
            r"\b(?:highway|expressway|coastal\s+road|road|bridge|flyover|interchange|rail(?:way)?|"
            r"light\s+rail|airport|runway|seaport|deep\s+sea\s+port|deepwater\s+port|port|ferry|metro|transit)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "energy_power",
        re.compile(
            r"\b(?:power\s+plant|hydroelectric|hydro|solar|electricity|power\s+grid|substation|"
            r"transmission|gas\s+pipeline|pipeline|refinery|megawatt|\bmw\b|renewable|hydrogen|lng|energy)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "technology_digital",
        re.compile(
            r"\b(?:broadband|fib(?:re|er)\s+optic|telecom|digital|ict|data\s+cent(?:re|er)|satellite|tech\s+hub)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "education_health",
        re.compile(
            r"\b(?:school|universit(?:y|ies)|polytechnic|college|hospital|clinic|medical\s+cent(?:re|er)|healthcare)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "housing",
        re.compile(
            r"\b(?:housing|affordable\s+homes|residential\s+estate|mass\s+housing|urban\s+renewal)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "agriculture",
        re.compile(
            r"\b(?:agro[- ]industrial|agricultur(?:e|al)|irrigation|food\s+processing|silos?|grain|livestock)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "industrial",
        re.compile(
            r"\b(?:industrial\s+park|industrial\s+zone|manufacturing|factory|steel\s+plant|cement|"
            r"free\s+trade\s+zone|special\s+economic\s+zone|petrochemical|fertilizer)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "water",
        re.compile(
            r"\b(?:water\s+(?:supply|scheme|project|plant|treatment)|dam|sewerage|sanitation|drainage)\b",
            re.IGNORECASE,
        ),
    ),
)

# Currency + multiplier monetary amount regex.
_MONEY_PREFIX_RE = re.compile(
    r"(?<![A-Za-z0-9])"
    r"(?P<curr>US\$|USD|NGN|EUR|GBP|\$|₦|€|£|N(?=\d))"
    r"\s*(?P<num>\d{1,3}(?:,\d{3})*(?:\.\d+)?|\d+(?:\.\d+)?)"
    r"(?:\s*(?P<mult>trillion|tn|billion|bn|million|mn|thousand|[tbm]|k)(?![A-Za-z]))?",
    re.IGNORECASE,
)
_MONEY_SUFFIX_RE = re.compile(
    r"(?<![A-Za-z0-9$₦€£])"
    r"(?P<num>\d{1,3}(?:,\d{3})*(?:\.\d+)?|\d+(?:\.\d+)?)"
    r"\s*(?P<mult>trillion|tn|billion|bn|million|mn|thousand)"
    r"\s*(?P<curr>us\s+dollars?|dollars?|naira|euros?|pounds?)\b",
    re.IGNORECASE,
)

_MULTIPLIERS: dict[str, float] = {
    "trillion": 1_000_000_000_000.0,
    "tn": 1_000_000_000_000.0,
    "t": 1_000_000_000_000.0,
    "billion": 1_000_000_000.0,
    "bn": 1_000_000_000.0,
    "b": 1_000_000_000.0,
    "million": 1_000_000.0,
    "mn": 1_000_000.0,
    "m": 1_000_000.0,
    "thousand": 1_000.0,
    "k": 1_000.0,
}

_CURRENCY_MAP: dict[str, str] = {
    "$": "USD",
    "us$": "USD",
    "usd": "USD",
    "dollar": "USD",
    "dollars": "USD",
    "us dollar": "USD",
    "us dollars": "USD",
    "₦": "NGN",
    "ngn": "NGN",
    "n": "NGN",
    "naira": "NGN",
    "€": "EUR",
    "eur": "EUR",
    "euro": "EUR",
    "euros": "EUR",
    "£": "GBP",
    "gbp": "GBP",
    "pound": "GBP",
    "pounds": "GBP",
}

_LOCAL_REVISED_RE = re.compile(
    r"\b(?:revis(?:ed|ion)|reviewed?\s+upward|upward\s+review|cost\s+escalation|variation|jumps?\s+to)\b",
    re.IGNORECASE,
)
_LOCAL_LOAN_PLEDGE_RE = re.compile(
    r"\b(?:loan\s+pledge|financing\s+pledge|pledges?\s+(?:[\w\s$₦€£.,-]{0,25}\s+)?(?:loan|credit|financing)|"
    r"credit\s+facility\s+offer|seeks?\s+(?:loan|financing))\b",
    re.IGNORECASE,
)
_LOCAL_FINANCING_SECURED_RE = re.compile(
    r"\b(?:secures?|secured|financial\s+close|approves?\s+(?:[\w\s$₦€£.,-]{0,25}\s+)?(?:loan|financing|credit|facility|grant)|"
    r"funding\s+secured|financing\s+secured|counterpart\s+funding)\b",
    re.IGNORECASE,
)
_LOCAL_BUDGET_RE = re.compile(
    r"\b(?:budget(?:ary)?\s+allocation|appropriat(?:ed|ion)|earmarked\s+in\s+(?:the\s+)?budget)\b",
    re.IGNORECASE,
)

# Role-selection patterns for official attribution.
_ROLE_CANCEL_RE = re.compile(r"\b(?:cancels?|cancelled|terminated|revokes?|scraps?)\b", re.IGNORECASE)
_ROLE_COMMISSION_RE = re.compile(r"\b(?:commissions?|commissioned|inaugurates?|inaugurated)\b", re.IGNORECASE)
_ROLE_SIGN_RE = re.compile(r"\b(?:signs?|signed)\b", re.IGNORECASE)
_ROLE_APPROVE_RE = re.compile(r"\b(?:approves?|approved|awards?|awarded|clears?|cleared)\b", re.IGNORECASE)
_ROLE_ANNOUNCE_RE = re.compile(r"\b(?:announces?|announced|unveils?|unveiled|proposes?|proposed)\b", re.IGNORECASE)


def _clean_project_title(raw_title: str) -> str:
    text = _SPACE_RE.sub(" ", (raw_title or "").strip())
    if not text:
        return ""
    text = _LEADING_PREFIX_RE.sub("", text).strip()
    match = _WIRE_SUFFIX_RE.search(text)
    if match and len(text[: match.start()].strip()) >= 18:
        text = text[: match.start()].strip()
    return text[:240]


_TRAILING_REASON_RE = re.compile(
    r"\s+(?:over\s+(?:slow\s+pace|funding|delay|delays|non-compliance|breach|poor|alleged)|"
    r"amid\s+|due\s+to\s+|following\s+|after\s+|ahead\s+of\s+|as\s+(?:work|cost|project)|"
    r"cost\s+(?:reviewed\s+)?(?:upward|downward|revised|escalates?)\s+to\s+).*$",
    re.IGNORECASE,
)
_PREP_FOR_ON_RE = re.compile(
    r"^(?:[\w\s$₦€£.,\-/()]{0,95}?)\b(?:mou|memorandum\s+of\s+understanding|bilateral\s+agreement|"
    r"framework\s+agreement|agreement|pact|concession|ppp|loan|financing(?:\s+facility)?|"
    r"credit(?:\s+facility)?|grant|funding|contract)\b"
    r"(?:\s+with\s+[A-Z][\w.\-& ]{1,40})?\s+(?:for|on|to\s+(?:build|construct|develop|upgrade))\s+"
    r"(?:the\s+)?(.+)$",
    re.IGNORECASE,
)
_ACTOR_VERB_CORE_RE = re.compile(
    r"^(?:the\s+)?(?:fg|federal\s+government|nigeria|fec|bpp|senate|house(?:\s+of\s+reps?)?|reps|"
    r"president|tinubu|vp|vice\s+president|governor|gov\.?|minister|ministry(?:\s+of\s+[\w\s&]+)?|"
    r"[A-Z][a-z]+(?:\s+[A-Z][a-z]+){0,2})\s+"
    r"(?:cancels?|cancelled|canceled|suspends?|suspended|halts?|halted|commissions?|commissioned|"
    r"inaugurates?|inaugurated|probes?|probed|probing|investigates?|approves?|approved|"
    r"awards?|awarded|clears?|cleared|signs?|signed|announces?|announced|unveils?|unveiled|"
    r"revises?|revised|breaks?\s+ground\s+on|flags?\s+off)\s+(?:the\s+)?(.+)$",
    re.IGNORECASE,
)
_CONSTRUCTION_OF_RE = re.compile(
    r"^(?:construction|rehabilitation|upgrading|expansion|completion)\s+of\s+(?:the\s+)?(.+?)"
    r"\s+(?:delayed|stalled|suspended|cancelled|canceled|begins?|commences?|resumes?|hits|reaches)\b.*$",
    re.IGNORECASE,
)
_OPERATIONS_CORE_RE = re.compile(
    r"^(?:the\s+)?(.+?)\s+(?:begins?|commences?|starts?)\s+(?:commercial\s+)?operations?\b.*$",
    re.IGNORECASE,
)
_LEADING_STATUS_ADJ_RE = re.compile(
    r"^(?:delayed|stalled|suspended|abandoned|uncompleted|ongoing|proposed|planned)\s+",
    re.IGNORECASE,
)
_LEADING_MONEY_RE = re.compile(
    r"^(?:US\$|USD|NGN|EUR|GBP|\$|₦|€|£|N(?=\d))\s*[\d,.]+(?:\s*(?:trillion|tn|billion|bn|million|mn|thousand|[tbm]|k))?\s+",
    re.IGNORECASE,
)


def _extract_project_title_hint(clean_title: str) -> str:
    """Derive a concise canonical project name hint from a cleaned news headline."""
    candidate = clean_title
    m = _CONSTRUCTION_OF_RE.match(candidate)
    if m:
        candidate = m.group(1).strip()
    else:
        m = _OPERATIONS_CORE_RE.match(candidate)
        if m:
            candidate = m.group(1).strip()
        else:
            m = _ACTOR_VERB_CORE_RE.match(candidate)
            if m:
                inner = m.group(1).strip()
                prep_m = _PREP_FOR_ON_RE.match(inner)
                candidate = prep_m.group(1).strip() if prep_m else inner
            else:
                prep_m = _PREP_FOR_ON_RE.match(candidate)
                if prep_m:
                    candidate = prep_m.group(1).strip()

    candidate = _LEADING_MONEY_RE.sub("", candidate).strip()
    candidate = _LEADING_STATUS_ADJ_RE.sub("", candidate).strip()
    candidate = _TRAILING_REASON_RE.sub("", candidate).strip(" ,;:-–—")
    candidate = _SPACE_RE.sub(" ", candidate).strip()

    if len(candidate) >= 10 and _DOMAIN_INDICATOR_RE.search(candidate):
        return candidate[:240]
    if len(candidate) >= 12 and len(candidate.split()) >= 2:
        return candidate[:240]
    return clean_title[:240]


def _detect_sector(text: str) -> str:
    for sector, pattern in _SECTOR_PATTERNS:
        if pattern.search(text):
            return sector
    return "infrastructure"


def _classify_stage_kind(
    local_window: str,
    *,
    is_mou_only: bool,
    event_kind: str,
    to_status: str,
    commitment_kind: str,
) -> str:
    # Never equate an MOU amount with expenditure or binding contract award.
    if is_mou_only:
        if _LOCAL_LOAN_PLEDGE_RE.search(local_window):
            return "financing_pledged"
        return "announced_investment"

    if event_kind == "cost_revision" or _LOCAL_REVISED_RE.search(local_window):
        return "revised_cost"

    if event_kind == "award" or to_status == "contract_awarded":
        return "contract_award"

    if _LOCAL_LOAN_PLEDGE_RE.search(local_window):
        return "financing_pledged"

    if event_kind == "funding" or _LOCAL_FINANCING_SECURED_RE.search(local_window):
        if to_status == "financing_secured" or _LOCAL_FINANCING_SECURED_RE.search(local_window):
            return "financing_secured"
        return "financing_pledged"

    if _LOCAL_BUDGET_RE.search(local_window):
        return "budget_allocation"

    if commitment_kind in ("fdi_commitment", "mou", "bilateral_agreement"):
        return "announced_investment"

    return "estimated_cost"


def _extract_monetary_amounts(
    text: str,
    *,
    is_mou_only: bool,
    event_kind: str,
    to_status: str,
    commitment_kind: str,
) -> list[dict[str, Any]]:
    matches: list[tuple[int, int, float, str]] = []
    for m in _MONEY_PREFIX_RE.finditer(text):
        raw_curr = _SPACE_RE.sub(" ", m.group("curr").strip().lower())
        currency = _CURRENCY_MAP.get(raw_curr)
        if not currency:
            continue
        num = float(m.group("num").replace(",", ""))
        mult_raw = (m.group("mult") or "").strip().lower()
        mult = _MULTIPLIERS.get(mult_raw, 1.0)
        # Bare currency amounts under 1,000 without multiplier are usually unit noise,
        # except when multiplier is present (e.g. $1.5B, EUR 200M).
        val = round(num * mult, 2)
        if val <= 0:
            continue
        matches.append((m.start(), m.end(), val, currency))

    for m in _MONEY_SUFFIX_RE.finditer(text):
        raw_curr = _SPACE_RE.sub(" ", m.group("curr").strip().lower())
        currency = _CURRENCY_MAP.get(raw_curr)
        if not currency:
            continue
        num = float(m.group("num").replace(",", ""))
        mult_raw = (m.group("mult") or "").strip().lower()
        mult = _MULTIPLIERS.get(mult_raw, 1.0)
        val = round(num * mult, 2)
        if val <= 0:
            continue
        # Skip spans overlapping a prefix match (e.g., "$1.5 billion dollars")
        if any(not (m.end() <= s or m.start() >= e) for s, e, _, _ in matches):
            continue
        matches.append((m.start(), m.end(), val, currency))

    matches.sort(key=lambda item: item[0])
    results: list[dict[str, Any]] = []
    seen: set[tuple[float, str, str]] = set()
    for start, end, amount, currency in matches:
        window = text[max(0, start - 90) : min(len(text), end + 90)]
        stage_kind = _classify_stage_kind(
            window,
            is_mou_only=is_mou_only,
            event_kind=event_kind,
            to_status=to_status,
            commitment_kind=commitment_kind,
        )
        if stage_kind not in FINANCIAL_STAGE_KINDS:
            stage_kind = "estimated_cost"
        key = (amount, currency, stage_kind)
        if key in seen:
            continue
        seen.add(key)
        results.append({"amount": amount, "currency": currency, "stage_kind": stage_kind})
    return results


def _detect_event_and_status(text: str, *, is_mou_only: bool) -> tuple[str, str] | None:
    if _CANCELLATION_RE.search(text):
        return "cancellation", "cancelled"
    if _SUSPENSION_RE.search(text):
        return "suspension", "suspended"
    if _COMMISSIONING_RE.search(text):
        return "commissioning", "commissioned"
    if _OPERATIONAL_RE.search(text):
        return "operational", "operational"
    if _PROBE_RE.search(text):
        to_status = "delayed" if _DELAY_RE.search(text) else "status_unconfirmed"
        return "probe", to_status
    if _COST_REVISION_RE.search(text):
        if _UNDER_IMPLEMENTATION_RE.search(text):
            return "cost_revision", "under_implementation"
        if _BINDING_CONTRACT_RE.search(text):
            return "cost_revision", "contract_awarded"
        return "cost_revision", "status_unconfirmed"
    if _DELAY_RE.search(text):
        return "delay", "delayed"
    if not is_mou_only and _BINDING_CONTRACT_RE.search(text):
        return "award", "contract_awarded"
    if _UNDER_IMPLEMENTATION_RE.search(text):
        return "groundbreaking", "under_implementation"
    if _GROUNDBREAKING_RE.search(text):
        return "groundbreaking", "mobilisation"
    if _FUNDING_SECURED_RE.search(text):
        return "funding", "financing_secured"
    if _FUNDING_PLEDGE_RE.search(text):
        return "funding", "awaiting_financing"
    if _SIGNING_RE.search(text):
        return "signing", "mou_signed"
    if _MOU_RE.search(text):
        return "signing", "mou_signed"
    if _ANNOUNCEMENT_RE.search(text):
        return "announcement", "announced"
    return None


def extract_project_signal(title: str, summary: str | None = None) -> dict[str, Any] | None:
    """Extract deterministic project/commitment lifecycle signal and amounts from headline + summary."""
    clean_title = _clean_project_title(title)
    if not clean_title:
        return None
    clean_summary = _SPACE_RE.sub(" ", (summary or "").strip())
    full_text = f"{clean_title}. {clean_summary}".strip() if clean_summary else clean_title

    # Require concrete project/commitment domain context so general politics/courts are ignored.
    if not _DOMAIN_INDICATOR_RE.search(full_text):
        return None

    has_binding_contract = bool(_BINDING_CONTRACT_RE.search(full_text))
    has_mou = bool(_MOU_RE.search(full_text))
    is_mou_only = has_mou and not has_binding_contract

    # Prefer headline event classification so summary background doesn't override the main event.
    detected = _detect_event_and_status(clean_title, is_mou_only=is_mou_only)
    if detected is None:
        detected = _detect_event_and_status(full_text, is_mou_only=is_mou_only)
    if detected is None:
        return None

    event_kind, to_status = detected
    if to_status not in PROJECT_STATUSES:
        to_status = "status_unconfirmed"

    # If the detected event is an MOU signing without binding contract wording, enforce is_mou_only.
    if to_status == "mou_signed" and not has_binding_contract:
        is_mou_only = True

    sector = _detect_sector(full_text)

    # Choose canonical commitment_kind.
    if is_mou_only:
        if _BILATERAL_RE.search(full_text):
            commitment_kind = "bilateral_agreement"
        elif _FDI_RE.search(full_text):
            commitment_kind = "fdi_commitment"
        else:
            commitment_kind = "mou"
    elif _PPP_RE.search(full_text):
        commitment_kind = "ppp"
    elif _FDI_RE.search(full_text):
        commitment_kind = "fdi_commitment"
    elif sector in PROJECT_COMMITMENT_KINDS:
        commitment_kind = sector
    elif has_binding_contract:
        commitment_kind = "government_contract"
    else:
        commitment_kind = "infrastructure"

    if commitment_kind not in PROJECT_COMMITMENT_KINDS:
        commitment_kind = "infrastructure"

    monetary_amounts = _extract_monetary_amounts(
        full_text,
        is_mou_only=is_mou_only,
        event_kind=event_kind,
        to_status=to_status,
        commitment_kind=commitment_kind,
    )

    return {
        "commitment_kind": commitment_kind,
        "to_status": to_status,
        "sector": sector,
        "event_kind": event_kind,
        "monetary_amounts": monetary_amounts,
        "project_title_hint": _extract_project_title_hint(clean_title),
        "is_mou_only": is_mou_only,
    }


def _compile_region_index(
    regions: list[AdminRegion],
) -> tuple[list[tuple[AdminRegion, re.Pattern[str]]], list[tuple[AdminRegion, re.Pattern[str]]]]:
    states: list[tuple[AdminRegion, re.Pattern[str]]] = []
    lgas: list[tuple[AdminRegion, re.Pattern[str]]] = []
    lga_name_counts: dict[str, int] = {}

    for reg in regions:
        if reg.kind == "lga":
            key = fold_ascii(reg.name or "").strip().lower()
            if key:
                lga_name_counts[key] = lga_name_counts.get(key, 0) + 1

    for reg in regions:
        name = fold_ascii(reg.name or "").strip()
        if not name:
            continue
        if reg.kind == "state":
            slug_low = (reg.slug or "").lower()
            if slug_low in ("fct", "fct-abuja", "abuja") or "federal capital" in name.lower():
                pat = re.compile(r"\b(?:FCT|Federal\s+Capital\s+Territory|Abuja)\b", re.IGNORECASE)
            elif name.lower() == "niger":
                pat = re.compile(r"\bNiger\s+State\b|\bNiger\b(?!\s+Delta|\s+Republic|ia)", re.IGNORECASE)
            elif name.lower() in ("rivers", "delta", "plateau", "cross river"):
                pat = re.compile(rf"\b{re.escape(name)}\s+State\b|\b{re.escape(name)}\b")
            else:
                pat = re.compile(rf"\b{re.escape(name)}(?:\s+State)?\b", re.IGNORECASE)
            states.append((reg, pat))
        elif reg.kind == "lga":
            if len(name) < 4:
                continue
            # Require explicit LGA marker if name is duplicated across states or short/common.
            is_unique = lga_name_counts.get(name.lower(), 0) == 1
            if is_unique:
                pat = re.compile(rf"\b{re.escape(name)}(?:\s+(?:LGA|Local\s+Government(?:\s+Area)?))?\b")
            else:
                pat = re.compile(
                    rf"\b{re.escape(name)}\s+(?:LGA|Local\s+Government(?:\s+Area)?)\b",
                    re.IGNORECASE,
                )
            lgas.append((reg, pat))

    return states, lgas


def _resolve_region_unambiguous(
    title: str,
    summary: str | None,
    state_patterns: list[tuple[AdminRegion, re.Pattern[str]]],
    lga_patterns: list[tuple[AdminRegion, re.Pattern[str]]],
) -> int | None:
    """Resolve state/LGA AdminRegion.id only when unambiguously mentioned."""
    # Check title first so an Abuja dateline in summary does not mask a state project in title.
    for text in (fold_ascii(title or ""), fold_ascii(f"{title or ''} {summary or ''}")):
        if not text.strip():
            continue
        matched_states = [reg for reg, pat in state_patterns if pat.search(text)]
        matched_lgas = [reg for reg, pat in lga_patterns if pat.search(text)]

        if len(matched_states) > 1:
            return None
        if len(matched_states) == 1:
            state = matched_states[0]
            in_state_lgas = [lga for lga in matched_lgas if lga.parent_id == state.id]
            if len(in_state_lgas) == 1:
                return in_state_lgas[0].id
            if len(matched_lgas) > 1 and not in_state_lgas:
                return None
            return state.id

        if len(matched_lgas) == 1:
            return matched_lgas[0].id
        if len(matched_lgas) > 1:
            return None
    return None


def _official_role_for_signal(title: str, signal: dict[str, Any]) -> str:
    to_status = signal["to_status"]
    event_kind = signal["event_kind"]

    if to_status == "cancelled" or event_kind == "cancellation" or _ROLE_CANCEL_RE.search(title):
        return "cancelled_by"
    if to_status == "commissioned" or event_kind == "commissioning" or _ROLE_COMMISSION_RE.search(title):
        return "commissioned_by"
    if to_status == "mou_signed" or event_kind == "signing":
        return "signed_by"
    if to_status in ("contract_awarded", "financing_secured") or event_kind == "award":
        return "approved_by"
    if to_status == "announced" or event_kind == "announcement":
        return "announced_by"
    if _ROLE_SIGN_RE.search(title):
        return "signed_by"
    if _ROLE_APPROVE_RE.search(title):
        return "approved_by"
    if _ROLE_ANNOUNCE_RE.search(title):
        return "announced_by"
    return "supervised_by"


def _event_exists(
    session: Session,
    *,
    project_id: int,
    source_url: str | None,
    to_status: str,
    origin_key: str,
    event_kind: str | None = None,
) -> bool:
    if source_url:
        by_url = session.exec(
            select(ProjectStatusEvent.id).where(
                ProjectStatusEvent.project_id == project_id,
                ProjectStatusEvent.source_url == source_url,
            )
        ).first()
        if by_url is not None:
            return True

    stmt = select(ProjectStatusEvent.id).where(
        ProjectStatusEvent.project_id == project_id,
        ProjectStatusEvent.to_status == to_status,
        ProjectStatusEvent.reporting_origin_key == origin_key,
    )
    if event_kind is not None:
        stmt = stmt.where(ProjectStatusEvent.event_kind == event_kind)
    return session.exec(stmt).first() is not None


def _financial_exists(
    session: Session,
    *,
    project_id: int,
    stage_kind: str,
    amount_original: float,
    currency: str,
    source_url: str | None,
) -> bool:
    stmt = select(ProjectFinancialItem.id).where(
        ProjectFinancialItem.project_id == project_id,
        ProjectFinancialItem.stage_kind == stage_kind,
        ProjectFinancialItem.amount_original == amount_original,
        ProjectFinancialItem.currency == currency,
    )
    if source_url is None:
        stmt = stmt.where(ProjectFinancialItem.source_url.is_(None))
    else:
        stmt = stmt.where(ProjectFinancialItem.source_url == source_url)
    return session.exec(stmt).first() is not None


def discover_projects_from_items(session: Session, *, limit: int = 100) -> dict[str, Any]:
    """Scan recent CuratedItem rows to discover projects, events, financials, and official links."""
    rows = list(
        session.exec(
            select(CuratedItem, Source)
            .outerjoin(Source, CuratedItem.source_id == Source.id)
            .order_by(CuratedItem.published_at.desc(), CuratedItem.fetched_at.desc(), CuratedItem.id.desc())
            .limit(max(1, limit))
        )
    )

    regions = list(session.exec(select(AdminRegion).where(AdminRegion.kind.in_(("state", "lga")))))
    state_patterns, lga_patterns = _compile_region_index(regions)

    item_ids = [item.id for item, _ in rows if item.id is not None]
    officials_by_item: dict[int, list[Official]] = {}
    if item_ids:
        linked_rows = list(
            session.exec(
                select(CuratedItemOfficial.item_id, Official)
                .join(Official, CuratedItemOfficial.official_id == Official.id)
                .where(
                    CuratedItemOfficial.item_id.in_(item_ids),
                    Official.publication_status == "verified",
                    Official.merged_into_id.is_(None),
                )
            )
        )
        for item_id, official in linked_rows:
            officials_by_item.setdefault(item_id, []).append(official)

    stats = {
        "scanned": len(rows),
        "signals_found": 0,
        "projects_created": 0,
        "projects_updated": 0,
        "events_created": 0,
        "financials_created": 0,
        "conflicts_flagged": 0,
    }

    for item, source in rows:
        signal = extract_project_signal(item.title, item.summary)
        if signal is None:
            continue
        stats["signals_found"] += 1

        if source is not None and source.slug not in ("google-news-beats", "google-news-targeted"):
            source_name = source.name
        else:
            source_name = item.publisher_domain or (source.name if source else "Public Record")

        clean_url = item.url.strip() if isinstance(item.url, str) and item.url.strip() else None
        ref_dt = item.published_at or item.fetched_at
        event_date: date | None = ref_dt.date() if ref_dt is not None else None
        region_id = _resolve_region_unambiguous(item.title, item.summary, state_patterns, lga_patterns)

        extra_fields: dict[str, Any] = {
            "status": signal["to_status"],
            "summary": item.summary,
            "fiscal_year": event_date.year if event_date else None,
        }
        if signal["to_status"] == "announced" and event_date is not None:
            extra_fields["announced_on"] = event_date
        if signal["to_status"] in ("mou_signed", "contract_awarded") and event_date is not None:
            extra_fields["signed_on"] = event_date

        project, created = resolve_or_create_project(
            session,
            title=signal["project_title_hint"],
            commitment_kind=signal["commitment_kind"],
            sector=signal["sector"],
            region_id=region_id,
            source_name=source_name,
            source_url=clean_url,
            **extra_fields,
        )
        assert project.id is not None

        if created:
            stats["projects_created"] += 1

        changed_existing = False
        incoming_status = signal["to_status"]
        event_kind = signal["event_kind"]

        # Non-lifecycle events (cost revision, probe without explicit delay) preserve existing status.
        if not created and event_kind in ("cost_revision", "probe") and incoming_status == "status_unconfirmed":
            target_status = project.status
        else:
            target_status = incoming_status

        is_conflict = False
        if not created:
            if target_status in ("cancelled", "suspended") and project.status in (
                "under_implementation",
                "in_progress",
                "operational",
            ):
                is_conflict = True
            elif target_status in ("completed", "commissioned") and project.status in (
                "delayed",
                "suspended",
                "stalled",
            ):
                is_conflict = True
            elif not is_valid_transition(project.status, target_status):
                is_conflict = True

        origin_key = reporting_origin(source_name, clean_url, item.summary)
        if is_conflict:
            if not _event_exists(
                session,
                project_id=project.id,
                source_url=clean_url,
                to_status=project.status,
                origin_key=origin_key,
                event_kind="conflict_flag",
            ):
                record_status_event(
                    session,
                    project.id,
                    to_status=project.status,
                    title=f"Conflicting status claim ({target_status}): {signal['project_title_hint']}",
                    event_kind="conflict_flag",
                    summary=item.summary,
                    event_date=event_date,
                    published_at=item.published_at,
                    source_name=source_name,
                    source_url=clean_url,
                    excerpt=item.summary,
                    verification_status="conflicting",
                    confidence=0.5,
                    force=True,
                )
                stats["events_created"] += 1
                stats["conflicts_flagged"] += 1
                changed_existing = True
        else:
            if not _event_exists(
                session,
                project_id=project.id,
                source_url=clean_url,
                to_status=target_status,
                origin_key=origin_key,
            ):
                try:
                    record_status_event(
                        session,
                        project.id,
                        to_status=target_status,
                        title=signal["project_title_hint"],
                        event_kind=event_kind,
                        summary=item.summary,
                        event_date=event_date,
                        published_at=item.published_at,
                        source_name=source_name,
                        source_url=clean_url,
                        excerpt=item.summary,
                        verification_status="independently_corroborated",
                        confidence=0.75 if event_kind in ("award", "signing", "commissioning") else 0.65,
                    )
                    stats["events_created"] += 1
                    changed_existing = True
                except ValueError:
                    if not _event_exists(
                        session,
                        project_id=project.id,
                        source_url=clean_url,
                        to_status=project.status,
                        origin_key=origin_key,
                        event_kind="conflict_flag",
                    ):
                        record_status_event(
                            session,
                            project.id,
                            to_status=project.status,
                            title=f"Conflicting status claim ({target_status}): {signal['project_title_hint']}",
                            event_kind="conflict_flag",
                            summary=item.summary,
                            event_date=event_date,
                            published_at=item.published_at,
                            source_name=source_name,
                            source_url=clean_url,
                            excerpt=item.summary,
                            verification_status="conflicting",
                            confidence=0.5,
                            force=True,
                        )
                        stats["events_created"] += 1
                        stats["conflicts_flagged"] += 1
                        changed_existing = True

        for fin in signal["monetary_amounts"]:
            amt = float(fin["amount"])
            curr = str(fin["currency"])
            stage = str(fin["stage_kind"])
            if _financial_exists(
                session,
                project_id=project.id,
                stage_kind=stage,
                amount_original=amt,
                currency=curr,
                source_url=clean_url,
            ):
                continue
            record_financial_item(
                session,
                project.id,
                stage_kind=stage,
                amount_original=amt,
                currency=curr,
                valuation_date=event_date,
                fiscal_year=event_date.year if event_date else None,
                verification_status="official_claim" if origin_key.startswith("wire:") else "unverified",
                source_name=source_name,
                source_url=clean_url,
                excerpt=item.summary,
            )
            stats["financials_created"] += 1
            changed_existing = True

        if item.id is not None:
            linked_officials = officials_by_item.get(item.id, [])
            if linked_officials:
                role = _official_role_for_signal(item.title, signal)
                for official in linked_officials:
                    if official.id is None:
                        continue
                    attribute_official(
                        session,
                        project.id,
                        official.id,
                        role,
                        event_date=event_date,
                        source_name=source_name,
                        source_url=clean_url,
                        excerpt=item.summary,
                    )

        if not created and changed_existing:
            stats["projects_updated"] += 1

    session.commit()
    return stats
