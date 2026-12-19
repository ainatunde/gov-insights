"""World Bank Projects API v2 importer for Nigeria."""
from __future__ import annotations

import json
import logging
import math
import re
from collections.abc import Callable, Sequence
from datetime import date
from typing import Any

import httpx
from sqlmodel import Session, select

from app.documents.service import (
    link_document_entity,
    record_source_fetch_result,
    upsert_public_document,
)
from app.models import (
    INDICATOR_DOMAINS,
    PROJECT_COMMITMENT_KINDS,
    Institution,
    ProjectFinancialItem,
    RegionalIndicator,
    Source,
    utcnow,
)
from app.people.normalize import normalize_name, slugify
from app.projects.registry import (
    attribute_organization,
    is_valid_transition,
    record_financial_item,
    record_status_event,
    resolve_or_create_project,
)

log = logging.getLogger("curation.worldbank")

WORLDBANK_NG_PROJECTS_URL = (
    "https://search.worldbank.org/api/v2/projects?format=json&countrycode_exact=NG&rows=25"
)
_USER_AGENT = "GovInsightsBot/0.2"
_TIMEOUT_SECONDS = 15.0

DEFAULT_NG_INDICATORS: tuple[tuple[str, str, str, str, bool], ...] = (
    ("NY.GDP.MKTP.CD", "GDP (current US$)", "economy", "USD", True),
    ("SP.POP.TOTL", "Total population", "demographics", "people", False),
    ("EG.ELC.ACCS.ZS", "Access to electricity (% of population)", "energy", "%", False),
    ("FP.CPI.TOTL.ZG", "Inflation, consumer prices (annual %)", "economy", "%", False),
    ("SH.XPD.CHEX.GD.ZS", "Current health expenditure (% of GDP)", "health", "%", False),
    ("SE.ADT.LITR.ZS", "Adult literacy rate (% ages 15+)", "education", "%", False),
)
_DEFAULT_INDICATOR_MAP: dict[str, tuple[str, str, str, bool]] = {
    code: (name, domain, unit, per_capita)
    for code, name, domain, unit, per_capita in DEFAULT_NG_INDICATORS
}
_VALID_INDICATOR_DOMAINS = frozenset(INDICATOR_DOMAINS)

_WB_STATUS_MAP: dict[str, str] = {
    "active": "under_implementation",
    "pipeline": "awaiting_financing",
    "closed": "completed",
    "dropped": "cancelled",
}

_VALID_COMMITMENT_KINDS = frozenset(PROJECT_COMMITMENT_KINDS)

_SECTOR_MAP_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("energy_power", re.compile(r"\b(?:energy|power|electric|renewable|solar|hydro|gas|oil)\b", re.IGNORECASE)),
    ("transport", re.compile(r"\b(?:transport|road|highway|rail|aviation|port|urban\s+mobility)\b", re.IGNORECASE)),
    ("education_health", re.compile(r"\b(?:education|school|health|hospital|nutrition|social\s+protection|disease)\b", re.IGNORECASE)),
    ("technology_digital", re.compile(r"\b(?:digital|ict|telecom|broadband|information\s+technology|id4d)\b", re.IGNORECASE)),
    ("agriculture", re.compile(r"\b(?:agricultur|livestock|irrigation|food\s+security|forestry|rural)\b", re.IGNORECASE)),
    ("housing", re.compile(r"\b(?:housing|urban\s+development|slum|municipal)\b", re.IGNORECASE)),
    ("industrial", re.compile(r"\b(?:industr|manufactur|trade|enterprise|msme|finance|financial)\b", re.IGNORECASE)),
)

_EMPTY_AGENCY_VALUES = frozenset({"", "n/a", "na", "none", "null", "-", "tbd", "unknown"})


def _parse_wb_date(value: Any) -> date | None:
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if len(raw) < 10:
        return None
    try:
        return date.fromisoformat(raw[:10])
    except ValueError:
        return None


def _parse_wb_amount(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        num = float(value)
        return num if math.isfinite(num) and num > 0 else None
    if isinstance(value, str):
        cleaned = value.replace(",", "").replace("$", "").strip()
        if not cleaned:
            return None
        try:
            num = float(cleaned)
        except ValueError:
            return None
        return num if math.isfinite(num) and num > 0 else None
    return None


def _extract_commitment_usd(payload: dict[str, Any]) -> float | None:
    for key in ("totalamt", "curr_total_commitment", "totalcommamt"):
        amt = _parse_wb_amount(payload.get(key))
        if amt is not None:
            return amt
    parts = [
        _parse_wb_amount(payload.get(k)) or 0.0
        for k in ("ibrdcommamt", "idacommamt", "grantamt")
    ]
    total = sum(parts)
    return total if total > 0 else None


def _extract_abstract(payload: dict[str, Any]) -> str | None:
    abstract = payload.get("project_abstract")
    if isinstance(abstract, dict):
        text = str(abstract.get("cdata") or "").strip()
        if text:
            return text[:1000]
    elif isinstance(abstract, str) and abstract.strip():
        return abstract.strip()[:1000]
    pdo = payload.get("pdo")
    if isinstance(pdo, str) and pdo.strip():
        return pdo.strip()[:1000]
    return None


def _extract_sector(payload: dict[str, Any], title: str) -> str:
    parts: list[str] = [title]
    sector1 = payload.get("sector1")
    if isinstance(sector1, dict) and sector1.get("Name"):
        parts.append(str(sector1["Name"]))
    sectors = payload.get("sectors")
    if isinstance(sectors, list):
        for sec in sectors:
            if isinstance(sec, dict) and sec.get("Name"):
                parts.append(str(sec["Name"]))
    mjtheme = payload.get("mjtheme_namecode")
    if isinstance(mjtheme, list):
        for th in mjtheme:
            if isinstance(th, dict) and th.get("name"):
                parts.append(str(th["name"]))
    hay = " ".join(parts)
    for sector, pattern in _SECTOR_MAP_RULES:
        if pattern.search(hay):
            return sector
    return "infrastructure"


def _unique_institution_slug(session: Session, name: str) -> str:
    base_slug = slugify(name)[:120].strip("-") or "institution"
    existing = set(
        session.exec(select(Institution.slug).where(Institution.slug.like(f"{base_slug}%")))
    )
    if base_slug not in existing:
        return base_slug
    suffix = 2
    while f"{base_slug}-{suffix}" in existing:
        suffix += 1
    return f"{base_slug}-{suffix}"


def _resolve_or_create_world_bank(session: Session) -> Institution:
    inst = session.exec(
        select(Institution).where(Institution.slug == "world-bank-group")
    ).first()
    if inst is not None:
        return inst

    norm_wb = normalize_name("World Bank")
    inst = session.exec(
        select(Institution).where(Institution.normalized_name == norm_wb)
    ).first()
    if inst is not None:
        return inst

    inst = Institution(
        slug=_unique_institution_slug(session, "world-bank-group"),
        name="World Bank",
        normalized_name=norm_wb,
        kind="dfi",
        country_code="NG",
        website="https://projects.worldbank.org",
        active=True,
    )
    session.add(inst)
    session.flush()
    return inst


def _resolve_or_create_agency(session: Session, agency_name: str) -> Institution | None:
    clean_name = " ".join((agency_name or "").split()).strip()
    if clean_name.lower() in _EMPTY_AGENCY_VALUES:
        return None

    target_slug = slugify(clean_name)[:120].strip("-")
    if target_slug:
        existing = session.exec(
            select(Institution).where(Institution.slug == target_slug)
        ).first()
        if existing is not None:
            return existing

    norm_name = normalize_name(clean_name)
    if norm_name:
        existing = session.exec(
            select(Institution).where(Institution.normalized_name == norm_name)
        ).first()
        if existing is not None:
            return existing

    kind = "ministry" if "ministry" in clean_name.lower() else "agency"
    inst = Institution(
        slug=_unique_institution_slug(session, clean_name),
        name=clean_name,
        normalized_name=norm_name or clean_name.lower(),
        kind=kind,
        country_code="NG",
        active=True,
    )
    session.add(inst)
    session.flush()
    return inst


def _record_worldbank_financing_idempotent(
    session: Session,
    *,
    project_id: int,
    amount_usd: float,
    fx_rate_usd_to_ngn: float,
    valuation_date: date | None,
    fiscal_year: int | None,
    source_url: str,
) -> bool:
    existing_items = list(
        session.exec(
            select(ProjectFinancialItem).where(
                ProjectFinancialItem.project_id == project_id,
                ProjectFinancialItem.stage_kind == "financing_secured",
                ProjectFinancialItem.currency == "USD",
                ProjectFinancialItem.is_current.is_(True),  # type: ignore[union-attr]
            )
        )
    )
    for item in existing_items:
        same_amount = abs(float(item.amount_original) - amount_usd) <= 1e-6
        same_fx = (
            item.fx_rate_to_ngn is not None
            and abs(float(item.fx_rate_to_ngn) - fx_rate_usd_to_ngn) <= 1e-6
        )
        if same_amount and same_fx:
            return False

    record_financial_item(
        session,
        project_id,
        stage_kind="financing_secured",
        amount_original=amount_usd,
        currency="USD",
        fx_rate_to_ngn=fx_rate_usd_to_ngn,
        valuation_date=valuation_date,
        fiscal_year=fiscal_year,
        verification_status="verified_documentary",
        source_name="World Bank",
        source_url=source_url,
    )
    return True


def ingest_worldbank_nigeria_projects(
    session: Session,
    *,
    rows: int = 25,
    fetcher: Callable[[str], dict[str, Any]] | None = None,
    fx_rate_usd_to_ngn: float = 1500.0,
) -> dict[str, Any]:
    """Fetch World Bank Nigeria projects, upsert documents/projects/financing/org roles, and track source health."""
    fx_val = float(fx_rate_usd_to_ngn)
    if not math.isfinite(fx_val) or fx_val <= 0:
        raise ValueError(f"fx_rate_usd_to_ngn must be positive and finite, got {fx_rate_usd_to_ngn!r}")

    safe_rows = max(1, int(rows))
    url = (
        WORLDBANK_NG_PROJECTS_URL
        if safe_rows == 25
        else f"https://search.worldbank.org/api/v2/projects?format=json&countrycode_exact=NG&rows={safe_rows}"
    )

    wb_source = session.exec(
        select(Source).where(Source.slug == "worldbank-projects-ng")
    ).first()

    stats: dict[str, Any] = {
        "fetched": 0,
        "created": 0,
        "updated": 0,
        "financial_items_created": 0,
        "errors": [],
    }

    http_status: int | None = None
    try:
        if fetcher is not None:
            data = fetcher(url)
            http_status = 200
        else:
            response = httpx.get(
                url,
                timeout=_TIMEOUT_SECONDS,
                follow_redirects=True,
                headers={"User-Agent": _USER_AGENT},
            )
            http_status = response.status_code
            response.raise_for_status()
            data = response.json()
    except httpx.HTTPStatusError as exc:
        err_msg = f"HTTP {exc.response.status_code}: {exc}"[:200]
        log.warning("World Bank API fetch failed: %s", err_msg)
        if wb_source is not None:
            record_source_fetch_result(
                session,
                wb_source,
                ok=False,
                http_status=exc.response.status_code,
                error=err_msg,
            )
        stats["errors"].append(err_msg)
        session.commit()
        return stats
    except Exception as exc:  # noqa: BLE001
        err_msg = f"{type(exc).__name__}: {exc}"[:200]
        log.warning("World Bank API ingest failed: %s", err_msg)
        if wb_source is not None:
            record_source_fetch_result(
                session,
                wb_source,
                ok=False,
                http_status=http_status,
                error=err_msg,
            )
        stats["errors"].append(err_msg)
        session.commit()
        return stats

    if wb_source is not None:
        record_source_fetch_result(session, wb_source, ok=True, http_status=http_status)

    projects_raw = data.get("projects") if isinstance(data, dict) else None
    if not isinstance(projects_raw, dict):
        session.commit()
        return stats

    wb_inst = _resolve_or_create_world_bank(session)

    for proj_key, payload in projects_raw.items():
        if not isinstance(payload, dict):
            continue
        stats["fetched"] += 1

        try:
            wb_id = str(payload.get("id") or proj_key or "").strip()
            title = " ".join(str(payload.get("project_name") or "").split()).strip()
            if not title:
                title = f"World Bank Nigeria Project {wb_id}" if wb_id else ""
            if not title:
                stats["errors"].append(f"Skipping project {proj_key}: missing project_name")
                continue

            raw_status = str(payload.get("status") or "").strip()
            mapped_status = _WB_STATUS_MAP.get(raw_status.lower(), "announced")

            doc_url = str(payload.get("url") or "").strip()
            if not doc_url:
                doc_url = (
                    f"https://projects.worldbank.org/en/projects-operations/project-detail/{wb_id}"
                    if wb_id
                    else f"{url}#{slugify(title)}"
                )

            approval_date = _parse_wb_date(payload.get("boardapprovaldate"))
            closing_date = _parse_wb_date(payload.get("closingdate"))
            abstract_text = _extract_abstract(payload)
            sector = _extract_sector(payload, title)
            commitment_kind = (
                sector if sector in _VALID_COMMITMENT_KINDS else "infrastructure"
            )

            imp_agency_name = str(payload.get("impagency") or "").strip()
            imp_inst = _resolve_or_create_agency(session, imp_agency_name)

            doc, _, _ = upsert_public_document(
                session,
                url=doc_url,
                title=title,
                raw_text=json.dumps(payload, sort_keys=True, ensure_ascii=False),
                mime_type="application/json",
                doc_kind="project_report",
                source_id=wb_source.id if wb_source is not None else None,
                institution_id=wb_inst.id,
                published_on=approval_date,
                summary=abstract_text,
                country_code="NG",
            )

            aliases = [wb_id] if wb_id else []
            project, was_created = resolve_or_create_project(
                session,
                title=title,
                aliases=aliases,
                commitment_kind=commitment_kind,
                sector=sector,
                institution_id=imp_inst.id if imp_inst is not None else wb_inst.id,
                country_code="NG",
                source_name="World Bank",
                source_url=doc_url,
                status=mapped_status,
                announced_on=approval_date,
                signed_on=approval_date,
                expected_completion_on=closing_date,
                fiscal_year=approval_date.year if approval_date is not None else None,
                financing_structure="World Bank DFI Financing",
                summary=abstract_text,
            )

            if not was_created and project.id is not None and project.status != mapped_status:
                if is_valid_transition(project.status, mapped_status):
                    record_status_event(
                        session,
                        project.id,
                        to_status=mapped_status,
                        title=f"World Bank status updated to {raw_status or mapped_status}",
                        event_date=approval_date,
                        source_name="World Bank",
                        source_url=doc_url,
                        verification_status="verified_documentary",
                    )
                else:
                    project.status = mapped_status
                    session.add(project)
                    session.flush()

            if was_created:
                stats["created"] += 1
            else:
                stats["updated"] += 1

            if doc.id is not None and project.id is not None:
                link_document_entity(
                    session,
                    document_id=doc.id,
                    entity_kind="project",
                    entity_id=project.id,
                )

            if project.id is not None and wb_inst.id is not None:
                attribute_organization(
                    session,
                    project.id,
                    wb_inst.id,
                    "funding_institution",
                    is_binding_contract=True,
                    source_name="World Bank",
                    source_url=doc_url,
                )
            if project.id is not None and imp_inst is not None and imp_inst.id is not None:
                attribute_organization(
                    session,
                    project.id,
                    imp_inst.id,
                    "implementing_authority",
                    source_name="World Bank",
                    source_url=doc_url,
                )

            amount_usd = _extract_commitment_usd(payload)
            if project.id is not None and amount_usd is not None:
                created_fin = _record_worldbank_financing_idempotent(
                    session,
                    project_id=project.id,
                    amount_usd=amount_usd,
                    fx_rate_usd_to_ngn=fx_val,
                    valuation_date=approval_date,
                    fiscal_year=approval_date.year if approval_date is not None else None,
                    source_url=doc_url,
                )
                if created_fin:
                    stats["financial_items_created"] += 1
        except Exception as exc:  # noqa: BLE001
            err = f"Project {proj_key}: {type(exc).__name__}: {exc}"[:200]
            log.warning("World Bank project %s failed: %s", proj_key, err)
            stats["errors"].append(err)

    session.commit()
    return stats


def _parse_indicator_year(raw_date: Any) -> int | None:
    text = str(raw_date or "").strip()
    if len(text) == 4 and text.isdigit():
        return int(text)
    return None


def _parse_indicator_value(raw_value: Any) -> float | None:
    if raw_value is None or isinstance(raw_value, bool):
        return None
    try:
        val = float(raw_value)
    except (TypeError, ValueError):
        return None
    return val if math.isfinite(val) else None


def ingest_worldbank_indicators(
    session: Session,
    *,
    indicator_codes: Sequence[str] | None = None,
    per_page: int = 10,
    fetcher: Callable[[str], list[Any]] | None = None,
) -> dict[str, Any]:
    """Fetch World Bank Nigeria macro indicators, upsert ``RegionalIndicator`` rows, and track source health."""
    safe_per_page = max(1, int(per_page))
    raw_codes = (
        [item[0] for item in DEFAULT_NG_INDICATORS]
        if indicator_codes is None
        else list(indicator_codes)
    )
    codes: list[str] = []
    seen_codes: set[str] = set()
    for raw_code in raw_codes:
        clean_code = str(raw_code or "").strip()
        if clean_code and clean_code not in seen_codes:
            seen_codes.add(clean_code)
            codes.append(clean_code)

    wb_source = session.exec(
        select(Source).where(Source.slug == "worldbank-indicators-ng")
    ).first()

    stats: dict[str, Any] = {
        "indicators_checked": len(codes),
        "created": 0,
        "updated": 0,
        "skipped_null": 0,
        "errors": [],
    }
    if not codes:
        session.commit()
        return stats

    last_ok_status: int | None = None
    last_err_status: int | None = None

    for code in codes:
        url = (
            f"https://api.worldbank.org/v2/country/NGA/indicator/{code}"
            f"?format=json&per_page={safe_per_page}"
        )
        http_status: int | None = None
        try:
            if fetcher is not None:
                payload = fetcher(url)
                http_status = 200
            else:
                response = httpx.get(
                    url,
                    timeout=_TIMEOUT_SECONDS,
                    follow_redirects=True,
                    headers={"User-Agent": _USER_AGENT},
                )
                http_status = response.status_code
                response.raise_for_status()
                payload = response.json()
        except httpx.HTTPStatusError as exc:
            last_err_status = exc.response.status_code
            err_msg = f"{code}: HTTP {exc.response.status_code}: {exc}"[:200]
            log.warning("World Bank indicator fetch failed: %s", err_msg)
            stats["errors"].append(err_msg)
            continue
        except Exception as exc:  # noqa: BLE001
            last_err_status = http_status or last_err_status
            err_msg = f"{code}: {type(exc).__name__}: {exc}"[:200]
            log.warning("World Bank indicator ingest failed: %s", err_msg)
            stats["errors"].append(err_msg)
            continue

        if not isinstance(payload, list) or len(payload) < 2 or not isinstance(payload[1], list):
            if (
                isinstance(payload, list)
                and len(payload) == 1
                and isinstance(payload[0], dict)
                and payload[0].get("message")
            ):
                err_msg = f"{code}: API error {payload[0]['message']}"[:200]
                stats["errors"].append(err_msg)
            else:
                stats["errors"].append(f"{code}: unexpected World Bank response format")
            continue

        last_ok_status = http_status or 200
        meta = _DEFAULT_INDICATOR_MAP.get(code)
        default_name = meta[0] if meta is not None else code
        domain = meta[1] if meta is not None and meta[1] in _VALID_INDICATOR_DOMAINS else "economy"
        unit = meta[2] if meta is not None else ""
        per_capita = meta[3] if meta is not None else False
        now = utcnow()

        for row in payload[1]:
            if not isinstance(row, dict):
                continue
            if row.get("value") is None:
                stats["skipped_null"] += 1
                continue

            val = _parse_indicator_value(row.get("value"))
            year_int = _parse_indicator_year(row.get("date"))
            if val is None or year_int is None:
                continue

            ind_obj = row.get("indicator")
            api_ind_name = (
                str(ind_obj.get("value") or "").strip()
                if isinstance(ind_obj, dict)
                else ""
            )
            ind_name = api_ind_name or default_name

            existing = session.exec(
                select(RegionalIndicator).where(
                    RegionalIndicator.country_code == "NG",
                    RegionalIndicator.region_id.is_(None),  # type: ignore[union-attr]
                    RegionalIndicator.indicator_code == code,
                    RegionalIndicator.year == year_int,
                )
            ).first()

            if existing is not None:
                existing.indicator_name = ind_name
                existing.domain = domain
                existing.value = val
                existing.unit = unit
                existing.per_capita_applicable = per_capita
                existing.source_name = "World Bank"
                existing.source_url = url
                existing.fetched_at = now
                session.add(existing)
                session.flush()
                stats["updated"] += 1
            else:
                record = RegionalIndicator(
                    region_id=None,
                    country_code="NG",
                    indicator_code=code,
                    indicator_name=ind_name,
                    domain=domain,
                    year=year_int,
                    value=val,
                    unit=unit,
                    per_capita_applicable=per_capita,
                    source_name="World Bank",
                    source_url=url,
                    fetched_at=now,
                )
                session.add(record)
                session.flush()
                stats["created"] += 1

    if wb_source is not None:
        if stats["errors"]:
            record_source_fetch_result(
                session,
                wb_source,
                ok=False,
                http_status=last_err_status or last_ok_status,
                error="; ".join(stats["errors"])[:450],
            )
        else:
            record_source_fetch_result(
                session,
                wb_source,
                ok=True,
                http_status=last_ok_status or 200,
            )

    session.commit()
    return stats
