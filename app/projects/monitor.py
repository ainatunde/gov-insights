"""Adaptive project follow-up monitoring, local/external evidence checks, and historical backfill."""
from __future__ import annotations

import json
import re
from collections.abc import Callable
from datetime import date, datetime, timedelta, timezone
from typing import Any

from sqlmodel import Session, select

from app.models import (
    INSTITUTION_KINDS,
    PROJECT_VERIFICATION_STATUSES,
    AdminRegion,
    CuratedItem,
    EnrichmentTask,
    GovernmentProject,
    Institution,
    Official,
    ProjectFinancialItem,
    ProjectMonitoringRun,
    ProjectOfficialAttribution,
    ProjectOrganizationRole,
    ProjectStatusEvent,
    utcnow,
)
from app.people.normalize import fold_ascii, normalize_name, slugify
from app.projects.registry import (
    attribute_official,
    attribute_organization,
    is_valid_transition,
    link_projects,
    record_financial_item,
    record_status_event,
    reporting_origin,
    resolve_or_create_project,
)

_TERMINAL_CADENCE_STATUSES = frozenset(
    {
        "completed",
        "operational",
        "delivering_benefits",
        "cancelled",
        "abandoned",
        "mou_expired",
    }
)
_HIGH_VALUE_ACTIVE_STATUSES = frozenset(
    {
        "under_implementation",
        "in_progress",
        "mobilisation",
        "contract_awarded",
        "delayed",
        "partially_completed",
        "procurement",
    }
)
_ACTIVE_CADENCE_STATUSES = _HIGH_VALUE_ACTIVE_STATUSES | frozenset(
    {
        "financing_secured",
        "suspended",
        "stalled",
    }
)
_HIGH_VALUE_THRESHOLD_NGN = 50_000_000_000.0
_VALID_INSTITUTION_KINDS = frozenset(INSTITUTION_KINDS)
_VALID_VERIFICATION_STATUSES = frozenset(PROJECT_VERIFICATION_STATUSES)

_SPACE_RE = re.compile(r"\s+")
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
}
_SUBUNIT_RE = re.compile(
    r"\b(phase|lot|section|part|stage|tranche|tier|package|segment|unit)\s+([0-9]+|[ivx]+)\b",
    re.IGNORECASE,
)
_QUERY_STOPWORDS = frozenset(
    {
        "project",
        "projects",
        "federal",
        "state",
        "nigeria",
        "nigerian",
        "ministry",
        "construction",
        "rehabilitation",
        "upgrade",
        "expansion",
        "development",
        "programme",
        "program",
        "scheme",
        "phase",
        "road",
        "highway",
        "bridge",
        "power",
        "plant",
        "mou",
        "agreement",
        "contract",
        "under",
        "with",
        "from",
        "that",
        "this",
        "into",
    }
)


def _ensure_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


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


def _max_project_value_ngn(session: Session, project: GovernmentProject) -> float:
    max_val = float(project.budgeted_ngn or 0.0)
    if project.id is None:
        return max_val
    items = session.exec(
        select(ProjectFinancialItem).where(
            ProjectFinancialItem.project_id == project.id,
            ProjectFinancialItem.is_current.is_(True),
        )
    )
    for item in items:
        if item.amount_ngn_equivalent is not None and item.amount_ngn_equivalent > max_val:
            max_val = float(item.amount_ngn_equivalent)
    return max_val


def _cadence_priority(cadence_days: int) -> int:
    if cadence_days <= 7:
        return 90
    if cadence_days <= 14:
        return 75
    if cadence_days <= 30:
        return 60
    return 40


def compute_adaptive_cadence_days(
    project: GovernmentProject,
    *,
    now: datetime | None = None,
    max_value_ngn: float = 0.0,
) -> int:
    """Compute adaptive monitoring interval (7, 14, 30, or 90 days) for a project."""
    ref = (_ensure_utc(now) or utcnow()).date()
    status = (project.status or "announced").strip().lower()

    if status in _TERMINAL_CADENCE_STATUSES:
        return 90

    effective_completion = (
        project.revised_completion_on
        or project.original_completion_on
        or project.expected_completion_on
    )
    deadlines = [d for d in (effective_completion, project.mou_expires_on) if d is not None]
    if deadlines:
        nearest = min(deadlines)
        if (nearest - ref).days <= 60:
            return 7

    effective_value = max(float(max_value_ngn or 0.0), float(project.budgeted_ngn or 0.0))
    if effective_value >= _HIGH_VALUE_THRESHOLD_NGN and status in _HIGH_VALUE_ACTIVE_STATUSES:
        return 7

    if status in _ACTIVE_CADENCE_STATUSES:
        return 14
    if project.mou_expires_on is not None and (project.mou_expires_on - ref).days <= 120:
        return 14

    return 30


def build_project_search_query(session: Session, project: GovernmentProject) -> str:
    """Construct a focused follow-up search query from project title, alias, region, contractor, and official."""
    parts: list[str] = []
    seen_norms: set[str] = set()

    def _add_part(text: str | None) -> None:
        cleaned = _SPACE_RE.sub(" ", (text or "").strip())
        if not cleaned:
            return
        norm = normalize_name(cleaned) or cleaned.casefold()
        if norm in seen_norms:
            return
        seen_norms.add(norm)
        parts.append(cleaned)

    _add_part(project.title)

    aliases = _parse_aliases(project.aliases_json)
    if aliases:
        _add_part(aliases[0])

    if project.region_id is not None:
        region = session.get(AdminRegion, project.region_id)
        if region is not None:
            _add_part(region.name)

    if project.id is not None:
        contractor_role = session.exec(
            select(ProjectOrganizationRole)
            .where(ProjectOrganizationRole.project_id == project.id)
            .order_by(
                ProjectOrganizationRole.is_binding_contract.desc(),  # type: ignore[union-attr]
                ProjectOrganizationRole.id.asc(),  # type: ignore[union-attr]
            )
        ).first()
        if contractor_role is not None:
            org = session.get(Institution, contractor_role.institution_id)
            if org is not None:
                _add_part(org.name)
        elif project.contractor_name:
            _add_part(project.contractor_name)

        attr = session.exec(
            select(ProjectOfficialAttribution)
            .where(ProjectOfficialAttribution.project_id == project.id)
            .order_by(ProjectOfficialAttribution.id.asc())  # type: ignore[union-attr]
        ).first()
        if attr is not None:
            official = session.get(Official, attr.official_id)
            if official is not None:
                _add_part(official.name)
        elif project.overseeing_official_id is not None:
            official = session.get(Official, project.overseeing_official_id)
            if official is not None:
                _add_part(official.name)

    return " ".join(parts)


def discover_project_monitoring_tasks(
    session: Session,
    *,
    limit: int = 50,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Find due GovernmentProject rows and enqueue deduplicated project_followup EnrichmentTask items."""
    ref_now = _ensure_utc(now) or utcnow()
    if limit <= 0:
        return {"created": 0, "skipped_existing": 0}

    active_project_ids: set[int] = {
        task.project_id
        for task in session.exec(
            select(EnrichmentTask).where(
                EnrichmentTask.target_kind == "project",
                EnrichmentTask.task_kind == "project_followup",
                EnrichmentTask.status.in_(["pending", "in_progress"]),
                EnrichmentTask.project_id.is_not(None),  # type: ignore[union-attr]
            )
        )
        if task.project_id is not None
    }

    candidates = list(
        session.exec(
            select(GovernmentProject).where(
                GovernmentProject.publication_status.notin_(["rejected", "merged"])  # type: ignore[union-attr]
            )
        )
    )
    due_projects: list[GovernmentProject] = []
    for proj in candidates:
        next_at = _ensure_utc(proj.next_monitor_at)
        if next_at is None or next_at <= ref_now:
            due_projects.append(proj)

    due_projects.sort(
        key=lambda p: (
            0 if p.next_monitor_at is None else 1,
            _ensure_utc(p.next_monitor_at) or ref_now,
            -(p.budgeted_ngn or 0.0),
            p.id or 0,
        )
    )

    created = 0
    skipped_existing = 0

    for proj in due_projects:
        if created >= limit:
            break
        if proj.id is None:
            continue
        if proj.id in active_project_ids:
            skipped_existing += 1
            continue

        max_val = _max_project_value_ngn(session, proj)
        cadence = compute_adaptive_cadence_days(proj, now=ref_now, max_value_ngn=max_val)
        priority = _cadence_priority(cadence)

        session.add(
            EnrichmentTask(
                target_kind="project",
                project_id=proj.id,
                task_kind="project_followup",
                status="pending",
                priority=priority,
                created_at=ref_now,
                updated_at=ref_now,
            )
        )
        active_project_ids.add(proj.id)
        created += 1

    session.commit()
    return {"created": created, "skipped_existing": skipped_existing}


def _coerce_date(value: Any) -> date | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        return date.fromisoformat(text[:10])
    raise ValueError(f"Cannot parse date value: {value!r}")


def _coerce_datetime(value: Any) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return _ensure_utc(value)
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day, tzinfo=timezone.utc)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        return _ensure_utc(datetime.fromisoformat(text))
    raise ValueError(f"Cannot parse datetime value: {value!r}")


def _extract_subunit_markers(text: str) -> dict[str, str]:
    markers: dict[str, str] = {}
    for kind, raw_num in _SUBUNIT_RE.findall(fold_ascii(text or "").lower()):
        norm_num = _ROMAN_TO_INT.get(
            raw_num.lower(),
            str(int(raw_num)) if raw_num.isdigit() else raw_num.lower(),
        )
        markers[kind.lower()] = norm_num
    return markers


def _search_local_curated_items(
    session: Session,
    project: GovernmentProject,
    existing_urls: set[str],
    existing_titles: set[tuple[str, str]],
) -> tuple[list[dict[str, Any]], int]:
    phrases = [
        norm
        for norm in (normalize_name(p) for p in [project.title, *_parse_aliases(project.aliases_json)])
        if norm and len(norm) >= 6
    ]
    raw_tokens = [t for t in normalize_name(project.title).split() if len(t) >= 4]
    sig_tokens = [t for t in raw_tokens if t not in _QUERY_STOPWORDS]
    if not sig_tokens:
        sig_tokens = raw_tokens
    proj_markers = _extract_subunit_markers(project.title)

    recent_items = list(
        session.exec(
            select(CuratedItem)
            .order_by(CuratedItem.published_at.desc(), CuratedItem.fetched_at.desc(), CuratedItem.id.desc())  # type: ignore[union-attr]
            .limit(250)
        )
    )

    matches: list[dict[str, Any]] = []
    for item in recent_items:
        url_key = (item.url or "").strip()
        src_name = (item.publisher_domain or "Curated News").strip() or "Curated News"
        if url_key and url_key in existing_urls:
            continue
        if (src_name.casefold(), item.title.strip().casefold()) in existing_titles:
            continue

        raw_item_text = f"{item.title} {item.summary or ''}"
        haystack = normalize_name(raw_item_text)
        if not haystack:
            continue

        matched = any(phrase in haystack for phrase in phrases)
        if not matched and len(sig_tokens) >= 2:
            item_markers = _extract_subunit_markers(raw_item_text)
            if (proj_markers or item_markers) and proj_markers != item_markers:
                continue
            haystack_tokens = set(haystack.split())
            hit_count = sum(1 for tok in sig_tokens if tok in haystack_tokens)
            required = 2 if len(sig_tokens) <= 3 else max(2, (len(sig_tokens) + 1) // 2)
            matched = hit_count >= required

        if not matched:
            continue

        pub_dt = _ensure_utc(item.published_at) or _ensure_utc(item.fetched_at)
        matches.append(
            {
                "title": item.title,
                "summary": item.summary,
                "excerpt": item.summary or item.title,
                "source_name": src_name,
                "source_url": url_key or None,
                "published_at": pub_dt,
                "event_date": pub_dt.date() if pub_dt is not None else None,
                "event_kind": "progress_update",
                "verification_status": "unverified",
                "confidence": 0.65,
            }
        )

    return matches, len(recent_items)


def _record_conflict_event(
    session: Session,
    project: GovernmentProject,
    *,
    title: str,
    summary: str,
    event_date: date | None,
    published_at: datetime | None,
    source_name: str,
    source_url: str | None,
    excerpt: str | None,
    confidence: float,
) -> ProjectStatusEvent:
    assert project.id is not None
    event = ProjectStatusEvent(
        project_id=project.id,
        event_kind="status_conflict",
        from_status=project.status,
        to_status=project.status,
        title=title or f"Conflicting status report for {project.title}",
        summary=summary,
        event_date=event_date,
        published_at=published_at,
        source_name=source_name,
        source_url=source_url,
        reporting_origin_key=reporting_origin(source_name, source_url, excerpt),
        verification_status="conflicting",
        confidence=max(0.0, min(1.0, float(confidence))),
        excerpt=excerpt,
    )
    session.add(event)
    session.flush()
    return event


def run_project_followup_batch(
    session: Session,
    *,
    limit: int = 10,
    now: datetime | None = None,
    search_fetcher: Callable[[GovernmentProject, str], list[dict[str, Any]]] | None = None,
    project_id: int | None = None,
) -> dict[str, Any]:
    """Check due projects for new evidence, record status events/conflicts, and update adaptive cadences."""
    ref_now = _ensure_utc(now) or utcnow()
    if limit <= 0:
        return {
            "monitored": 0,
            "new_evidence": 0,
            "material_changes": 0,
            "no_new_evidence": 0,
            "conflicts": 0,
        }

    if project_id is not None:
        target = session.get(GovernmentProject, project_id)
        due_projects = (
            [target]
            if target is not None and target.publication_status not in ("rejected", "merged")
            else []
        )
    else:
        candidates = list(
            session.exec(
                select(GovernmentProject).where(
                    GovernmentProject.publication_status.notin_(["rejected", "merged"])  # type: ignore[union-attr]
                )
            )
        )
        due_projects = [
            p
            for p in candidates
            if p.next_monitor_at is None or (_ensure_utc(p.next_monitor_at) or ref_now) <= ref_now
        ]
        due_projects.sort(
            key=lambda p: (
                0 if p.next_monitor_at is None else 1,
                _ensure_utc(p.next_monitor_at) or ref_now,
                -(p.budgeted_ngn or 0.0),
                p.id or 0,
            )
        )
        due_projects = due_projects[:limit]

    monitored = 0
    new_evidence = 0
    material_changes = 0
    no_new_evidence = 0
    conflicts = 0

    for project in due_projects:
        if project.id is None:
            continue
        monitored += 1
        query = build_project_search_query(session, project)

        existing_events = list(
            session.exec(
                select(ProjectStatusEvent).where(ProjectStatusEvent.project_id == project.id)
            )
        )
        existing_urls = {ev.source_url.strip() for ev in existing_events if ev.source_url and ev.source_url.strip()}
        existing_titles = {
            (ev.source_name.strip().casefold(), ev.title.strip().casefold())
            for ev in existing_events
            if ev.source_name and ev.title
        }

        if search_fetcher is not None:
            raw_findings = list(search_fetcher(project, query) or [])
            sources_checked = max(1, len(raw_findings))
            findings = [
                f
                for f in raw_findings
                if isinstance(f, dict)
                and not (
                    (str(f.get("source_url") or f.get("url") or "").strip()) in existing_urls
                    and (str(f.get("source_url") or f.get("url") or "").strip()) != ""
                )
            ]
        else:
            findings, sources_checked = _search_local_curated_items(
                session,
                project,
                existing_urls,
                existing_titles,
            )

        has_material_change = False
        has_new_evidence = False
        recorded_findings: list[dict[str, Any]] = []

        for finding in findings:
            f_title = str(finding.get("title") or "").strip() or f"Follow-up update for {project.title}"
            f_summary = (
                str(finding.get("summary")).strip()
                if isinstance(finding.get("summary"), str) and finding.get("summary").strip()
                else None
            )
            f_excerpt = (
                str(finding.get("excerpt") or finding.get("summary") or "").strip() or None
            )
            f_source_name = str(finding.get("source_name") or "Public Record").strip() or "Public Record"
            raw_url = finding.get("source_url") or finding.get("url")
            f_source_url = str(raw_url).strip() if isinstance(raw_url, str) and raw_url.strip() else None
            f_event_date = _coerce_date(finding.get("event_date"))
            f_published_at = _coerce_datetime(finding.get("published_at"))
            f_confidence = float(finding.get("confidence", 0.7))
            f_verification = str(finding.get("verification_status") or "official_claim").strip().lower()
            if f_verification not in _VALID_VERIFICATION_STATUSES:
                f_verification = "unverified"

            proposed_raw = finding.get("to_status") or finding.get("status")
            proposed_status = (
                str(proposed_raw).strip().lower()
                if isinstance(proposed_raw, str) and proposed_raw.strip()
                else None
            )

            if f_verification == "conflicting":
                conflict_note = (
                    f_summary
                    or f"Conflicting status evidence received (claimed {proposed_status or project.status!r} "
                    f"against current {project.status!r})."
                )
                ev = _record_conflict_event(
                    session,
                    project,
                    title=f_title,
                    summary=conflict_note,
                    event_date=f_event_date,
                    published_at=f_published_at,
                    source_name=f_source_name,
                    source_url=f_source_url,
                    excerpt=f_excerpt,
                    confidence=f_confidence,
                )
                conflicts += 1
                has_new_evidence = True
                recorded_findings.append(
                    {
                        "event_id": ev.id,
                        "title": ev.title,
                        "to_status": ev.to_status,
                        "verification_status": ev.verification_status,
                    }
                )
            elif proposed_status and proposed_status != project.status:
                if is_valid_transition(project.status, proposed_status):
                    ev = record_status_event(
                        session,
                        project.id,
                        to_status=proposed_status,
                        title=f_title,
                        event_kind=str(finding.get("event_kind") or "status_change"),
                        summary=f_summary,
                        event_date=f_event_date,
                        published_at=f_published_at,
                        source_name=f_source_name,
                        source_url=f_source_url,
                        excerpt=f_excerpt,
                        verification_status=f_verification,
                        confidence=f_confidence,
                    )
                    has_material_change = True
                    has_new_evidence = True
                    recorded_findings.append(
                        {
                            "event_id": ev.id,
                            "title": ev.title,
                            "from_status": ev.from_status,
                            "to_status": ev.to_status,
                            "verification_status": ev.verification_status,
                        }
                    )
                else:
                    conflict_note = (
                        f"Conflicting status claim ({proposed_status!r}) is not a valid transition from "
                        f"current status {project.status!r}."
                    )
                    if f_summary:
                        conflict_note = f"{f_summary} ({conflict_note})"
                    ev = _record_conflict_event(
                        session,
                        project,
                        title=f_title,
                        summary=conflict_note,
                        event_date=f_event_date,
                        published_at=f_published_at,
                        source_name=f_source_name,
                        source_url=f_source_url,
                        excerpt=f_excerpt,
                        confidence=f_confidence,
                    )
                    conflicts += 1
                    has_new_evidence = True
                    recorded_findings.append(
                        {
                            "event_id": ev.id,
                            "title": ev.title,
                            "claimed_status": proposed_status,
                            "to_status": ev.to_status,
                            "verification_status": ev.verification_status,
                        }
                    )
            else:
                ev = record_status_event(
                    session,
                    project.id,
                    to_status=project.status,
                    title=f_title,
                    event_kind=str(finding.get("event_kind") or "progress_update"),
                    summary=f_summary,
                    event_date=f_event_date,
                    published_at=f_published_at,
                    source_name=f_source_name,
                    source_url=f_source_url,
                    excerpt=f_excerpt,
                    verification_status=f_verification,
                    confidence=f_confidence,
                )
                has_new_evidence = True
                recorded_findings.append(
                    {
                        "event_id": ev.id,
                        "title": ev.title,
                        "to_status": ev.to_status,
                        "verification_status": ev.verification_status,
                    }
                )

            if f_source_url:
                existing_urls.add(f_source_url)
            existing_titles.add((f_source_name.casefold(), f_title.casefold()))

        if has_material_change:
            outcome = "material_change"
            material_changes += 1
        elif has_new_evidence:
            outcome = "new_evidence"
            new_evidence += 1
        else:
            outcome = "no_new_evidence"
            no_new_evidence += 1

        max_val = _max_project_value_ngn(session, project)
        cadence = compute_adaptive_cadence_days(project, now=ref_now, max_value_ngn=max_val)
        next_at = ref_now + timedelta(days=cadence)

        project.last_monitored_at = ref_now
        project.monitor_cadence_days = cadence
        project.next_monitor_at = next_at
        session.add(project)

        run_row = ProjectMonitoringRun(
            project_id=project.id,
            search_query=query,
            sources_checked=sources_checked,
            outcome=outcome,
            findings_json=json.dumps(
                {"findings": recorded_findings},
                ensure_ascii=False,
                default=str,
            ),
            next_monitor_at=next_at,
            ran_at=ref_now,
        )
        session.add(run_row)

    session.commit()
    return {
        "monitored": monitored,
        "new_evidence": new_evidence,
        "material_changes": material_changes,
        "no_new_evidence": no_new_evidence,
        "conflicts": conflicts,
    }


def _resolve_region_id(session: Session, rec: dict[str, Any]) -> int | None:
    if rec.get("region_id") is not None:
        return int(rec["region_id"])
    region_slug = rec.get("region_slug")
    if isinstance(region_slug, str) and region_slug.strip():
        region = session.exec(select(AdminRegion).where(AdminRegion.slug == region_slug.strip())).first()
        if region is not None:
            return region.id
    region_name = rec.get("region_name")
    if isinstance(region_name, str) and region_name.strip():
        clean = region_name.strip()
        region = session.exec(select(AdminRegion).where(AdminRegion.name == clean)).first()
        if region is not None:
            return region.id
        target_norm = normalize_name(clean)
        for cand in session.exec(select(AdminRegion)):
            if normalize_name(cand.name) == target_norm:
                return cand.id
    return None


def _resolve_or_create_institution(
    session: Session,
    org: dict[str, Any],
) -> Institution:
    if org.get("institution_id") is not None:
        inst = session.get(Institution, int(org["institution_id"]))
        if inst is not None:
            return inst

    raw_slug = str(org.get("slug") or "").strip()
    if raw_slug:
        inst = session.exec(select(Institution).where(Institution.slug == raw_slug)).first()
        if inst is not None:
            return inst

    clean_name = _SPACE_RE.sub(" ", str(org.get("name") or "").strip())
    if not clean_name:
        raise ValueError("Organization entry must include name, slug, or institution_id.")

    norm_name = normalize_name(clean_name)
    if norm_name:
        inst = session.exec(select(Institution).where(Institution.normalized_name == norm_name)).first()
        if inst is not None:
            return inst

    base_slug = raw_slug or slugify(clean_name)
    inst = session.exec(select(Institution).where(Institution.slug == base_slug)).first()
    if inst is not None:
        return inst

    role_low = str(org.get("role") or "").strip().lower()
    default_kind = "company" if role_low in ("contractor", "subcontractor", "investor", "joint_venture_partner") else "other"
    kind = str(org.get("kind") or default_kind).strip().lower() or default_kind
    if kind not in _VALID_INSTITUTION_KINDS:
        raise ValueError(f"Unsupported institution kind: {kind!r}")

    existing_slugs = set(
        session.exec(select(Institution.slug).where(Institution.slug.like(f"{base_slug}%")))
    )
    unique_slug = base_slug
    suffix = 2
    while unique_slug in existing_slugs:
        unique_slug = f"{base_slug}-{suffix}"
        suffix += 1

    inst = Institution(
        slug=unique_slug,
        name=clean_name,
        normalized_name=norm_name or clean_name.casefold(),
        kind=kind,
        country_code=(str(org.get("country_code") or "NG").strip().upper() or "NG"),
        domicile_country_code=(
            str(org["domicile_country_code"]).strip().upper()
            if isinstance(org.get("domicile_country_code"), str) and org["domicile_country_code"].strip()
            else None
        ),
        registration_number=(
            str(org["registration_number"]).strip()
            if isinstance(org.get("registration_number"), str) and org["registration_number"].strip()
            else None
        ),
        website=(
            str(org["website"]).strip()
            if isinstance(org.get("website"), str) and org["website"].strip()
            else None
        ),
    )
    session.add(inst)
    session.flush()
    return inst


def _resolve_verified_official(session: Session, spec: dict[str, Any]) -> Official | None:
    if spec.get("official_id") is not None:
        off = session.get(Official, int(spec["official_id"]))
        if off is not None and off.publication_status == "verified":
            return off
        return None

    slug = str(spec.get("slug") or spec.get("official_slug") or "").strip()
    if slug:
        return session.exec(
            select(Official).where(
                Official.slug == slug,
                Official.publication_status == "verified",
            )
        ).first()

    raw_name = str(spec.get("name") or spec.get("official_name") or "").strip()
    if not raw_name:
        return None
    norm = normalize_name(raw_name)
    if not norm:
        return None
    matches = list(
        session.exec(
            select(Official).where(
                Official.normalized_name == norm,
                Official.publication_status == "verified",
                Official.active == True,  # noqa: E712
            )
        )
    )
    if len(matches) == 1:
        return matches[0]
    return None


def _resolve_project_reference(
    session: Session,
    *,
    project_id: Any = None,
    canonical_uid: Any = None,
    slug: Any = None,
    title: Any = None,
) -> GovernmentProject | None:
    if project_id is not None:
        return session.get(GovernmentProject, int(project_id))
    if isinstance(canonical_uid, str) and canonical_uid.strip():
        found = session.exec(
            select(GovernmentProject).where(GovernmentProject.canonical_uid == canonical_uid.strip())
        ).first()
        if found is not None:
            return found
    if isinstance(slug, str) and slug.strip():
        found = session.exec(
            select(GovernmentProject).where(GovernmentProject.slug == slug.strip())
        ).first()
        if found is not None:
            return found
    if isinstance(title, str) and title.strip():
        target_slug = slugify(title.strip())
        found = session.exec(
            select(GovernmentProject).where(GovernmentProject.slug == target_slug)
        ).first()
        if found is not None:
            return found
        norm_target = normalize_name(title.strip())
        for cand in session.exec(select(GovernmentProject)):
            if normalize_name(cand.title) == norm_target:
                return cand
    return None


def run_historical_backfill_batch(
    session: Session,
    *,
    records: list[dict[str, Any]],
    batch_size: int = 25,
) -> dict[str, Any]:
    """Idempotently ingest historical projects, status events, financials, attributions, organizations, and relations."""
    batch = records[: max(1, batch_size)]
    processed = 0
    created = 0
    matched = 0
    events_added = 0
    financials_added = 0
    attributions_added = 0
    errors: list[str] = []

    pending_relations: list[tuple[int, int, dict[str, Any], str, str | None]] = []

    for idx, rec in enumerate(batch):
        if not isinstance(rec, dict):
            errors.append(f"record[{idx}]: expected dict, got {type(rec).__name__}")
            continue

        try:
            with session.begin_nested():
                rec_source_name = str(rec.get("source_name") or "Public Record").strip() or "Public Record"
                rec_source_url = (
                    str(rec["source_url"]).strip()
                    if isinstance(rec.get("source_url"), str) and rec["source_url"].strip()
                    else None
                )
                region_id = _resolve_region_id(session, rec)
                institution_id = int(rec["institution_id"]) if rec.get("institution_id") is not None else None
                if institution_id is None and (rec.get("institution_name") or rec.get("institution_slug")):
                    inst = _resolve_or_create_institution(
                        session,
                        {
                            "name": rec.get("institution_name"),
                            "slug": rec.get("institution_slug"),
                            "kind": rec.get("institution_kind") or "ministry",
                        },
                    )
                    institution_id = inst.id

                extra_fields: dict[str, Any] = {}
                for date_field in (
                    "announced_on",
                    "signed_on",
                    "original_completion_on",
                    "revised_completion_on",
                    "expected_completion_on",
                    "mou_expires_on",
                ):
                    if date_field in rec and rec[date_field] is not None:
                        extra_fields[date_field] = _coerce_date(rec[date_field])

                for passthrough in (
                    "location_text",
                    "status",
                    "budgeted_ngn",
                    "disbursed_ngn",
                    "completion_pct",
                    "fiscal_year",
                    "deliverables",
                    "beneficiaries",
                    "financing_structure",
                    "contractor_name",
                    "summary",
                    "publication_status",
                    "counts_toward_totals",
                    "latitude",
                    "longitude",
                ):
                    if passthrough in rec and rec[passthrough] is not None:
                        extra_fields[passthrough] = rec[passthrough]

                project, was_created = resolve_or_create_project(
                    session,
                    title=str(rec.get("title") or ""),
                    aliases=rec.get("aliases") if isinstance(rec.get("aliases"), list) else None,
                    commitment_kind=str(rec.get("commitment_kind") or "infrastructure"),
                    sector=str(rec.get("sector") or "infrastructure"),
                    region_id=region_id,
                    institution_id=institution_id,
                    administration_label=rec.get("administration_label"),
                    country_code=str(rec.get("country_code") or "NG"),
                    source_name=rec_source_name,
                    source_url=rec_source_url,
                    canonical_uid=rec.get("canonical_uid"),
                    **extra_fields,
                )
                assert project.id is not None

                # Status events
                existing_events = list(
                    session.exec(
                        select(ProjectStatusEvent).where(ProjectStatusEvent.project_id == project.id)
                    )
                )
                seen_event_keys: set[tuple[str, str, date | None, str]] = {
                    (
                        ev.to_status,
                        ev.title.strip().casefold(),
                        ev.event_date,
                        (ev.source_url or ev.source_name).strip().casefold(),
                    )
                    for ev in existing_events
                }
                for ev in rec.get("status_events") or []:
                    if not isinstance(ev, dict):
                        continue
                    ev_to = str(ev.get("to_status") or project.status).strip().lower()
                    ev_title = str(ev.get("title") or f"Status updated to {ev_to}").strip()
                    ev_date = _coerce_date(ev.get("event_date"))
                    ev_pub = _coerce_datetime(ev.get("published_at"))
                    ev_source_name = str(ev.get("source_name") or rec_source_name).strip() or rec_source_name
                    ev_source_url = (
                        str(ev["source_url"]).strip()
                        if isinstance(ev.get("source_url"), str) and ev["source_url"].strip()
                        else rec_source_url
                    )
                    dedupe_key = (
                        ev_to,
                        ev_title.casefold(),
                        ev_date,
                        (ev_source_url or ev_source_name).casefold(),
                    )
                    if dedupe_key in seen_event_keys:
                        continue
                    record_status_event(
                        session,
                        project.id,
                        to_status=ev_to,
                        title=ev_title,
                        event_kind=str(ev.get("event_kind") or "status_change"),
                        summary=ev.get("summary"),
                        event_date=ev_date,
                        published_at=ev_pub,
                        source_name=ev_source_name,
                        source_url=ev_source_url,
                        excerpt=ev.get("excerpt"),
                        verification_status=str(ev.get("verification_status") or "official_claim"),
                        confidence=float(ev.get("confidence", 0.7)),
                        force=bool(ev.get("force", False)),
                    )
                    seen_event_keys.add(dedupe_key)
                    events_added += 1

                # Financial items
                existing_financials = list(
                    session.exec(
                        select(ProjectFinancialItem).where(ProjectFinancialItem.project_id == project.id)
                    )
                )
                seen_fin_keys: set[tuple[str, float, str, date | None, str]] = {
                    (
                        fi.stage_kind,
                        round(float(fi.amount_original), 2),
                        fi.currency,
                        fi.valuation_date,
                        (fi.source_url or fi.source_name).strip().casefold(),
                    )
                    for fi in existing_financials
                }
                for fi in rec.get("financial_items") or []:
                    if not isinstance(fi, dict):
                        continue
                    stage_kind = str(fi.get("stage_kind") or "estimated_cost").strip().lower()
                    amount = float(fi.get("amount_original", 0.0))
                    currency = str(fi.get("currency") or "NGN").strip().upper() or "NGN"
                    val_date = _coerce_date(fi.get("valuation_date"))
                    fi_source_name = str(fi.get("source_name") or rec_source_name).strip() or rec_source_name
                    fi_source_url = (
                        str(fi["source_url"]).strip()
                        if isinstance(fi.get("source_url"), str) and fi["source_url"].strip()
                        else rec_source_url
                    )
                    fin_key = (
                        stage_kind,
                        round(amount, 2),
                        currency,
                        val_date,
                        (fi_source_url or fi_source_name).casefold(),
                    )
                    if fin_key in seen_fin_keys:
                        continue
                    record_financial_item(
                        session,
                        project.id,
                        stage_kind=stage_kind,
                        amount_original=amount,
                        currency=currency,
                        fx_rate_to_ngn=float(fi["fx_rate_to_ngn"]) if fi.get("fx_rate_to_ngn") is not None else None,
                        valuation_date=val_date,
                        fiscal_year=int(fi["fiscal_year"]) if fi.get("fiscal_year") is not None else project.fiscal_year,
                        verification_status=str(fi.get("verification_status") or "official_claim"),
                        source_name=fi_source_name,
                        source_url=fi_source_url,
                        excerpt=fi.get("excerpt"),
                        supersede_current=bool(fi.get("supersede_current", True)),
                    )
                    seen_fin_keys.add(fin_key)
                    financials_added += 1

                # Official attributions
                for off_spec in rec.get("officials") or []:
                    if not isinstance(off_spec, dict):
                        continue
                    official = _resolve_verified_official(session, off_spec)
                    if official is None or official.id is None:
                        continue
                    role = str(off_spec.get("role") or "announced_by").strip().lower()
                    existing_attr = session.exec(
                        select(ProjectOfficialAttribution).where(
                            ProjectOfficialAttribution.project_id == project.id,
                            ProjectOfficialAttribution.official_id == official.id,
                            ProjectOfficialAttribution.role == role,
                        )
                    ).first()
                    attribute_official(
                        session,
                        project.id,
                        official.id,
                        role,
                        event_date=_coerce_date(off_spec.get("event_date")) or project.announced_on,
                        administration_label=off_spec.get("administration_label") or project.administration_label,
                        responsibility_scope=str(
                            off_spec.get("responsibility_scope") or "historical_participation"
                        ),
                        source_name=str(off_spec.get("source_name") or rec_source_name),
                        source_url=off_spec.get("source_url") or rec_source_url,
                        excerpt=off_spec.get("excerpt"),
                    )
                    if existing_attr is None:
                        attributions_added += 1

                # Organization roles
                for org_spec in rec.get("organizations") or []:
                    if not isinstance(org_spec, dict):
                        continue
                    inst = _resolve_or_create_institution(session, org_spec)
                    if inst.id is None:
                        continue
                    attribute_organization(
                        session,
                        project.id,
                        inst.id,
                        role=str(org_spec.get("role") or "contractor"),
                        is_binding_contract=org_spec.get("is_binding_contract"),
                        share_pct=float(org_spec["share_pct"]) if org_spec.get("share_pct") is not None else None,
                        source_name=str(org_spec.get("source_name") or rec_source_name),
                        source_url=org_spec.get("source_url") or rec_source_url,
                        notes=org_spec.get("notes"),
                    )

                for rel in rec.get("relations") or []:
                    if isinstance(rel, dict):
                        pending_relations.append((idx, project.id, rel, rec_source_name, rec_source_url))

                if was_created:
                    created += 1
                else:
                    matched += 1
                processed += 1

        except Exception as exc:  # noqa: BLE001
            errors.append(f"record[{idx}] ({rec.get('title', '?')}): {type(exc).__name__}: {exc}"[:300])

    for idx, project_id, rel, rec_source_name, rec_source_url in pending_relations:
        try:
            with session.begin_nested():
                rel_kind = str(rel.get("relation_kind") or "").strip().lower()
                direction = str(rel.get("direction") or "outgoing").strip().lower()
                has_source_ref = any(
                    rel.get(k) is not None
                    for k in ("source_project_id", "source_canonical_uid", "source_slug", "source_title")
                )
                if direction == "incoming" or has_source_ref:
                    other = _resolve_project_reference(
                        session,
                        project_id=rel.get("source_project_id"),
                        canonical_uid=rel.get("source_canonical_uid"),
                        slug=rel.get("source_slug"),
                        title=rel.get("source_title"),
                    )
                    if other is None or other.id is None:
                        raise ValueError("Source project reference not found for relation.")
                    src_id, dst_id = other.id, project_id
                else:
                    other = _resolve_project_reference(
                        session,
                        project_id=rel.get("target_project_id"),
                        canonical_uid=rel.get("target_canonical_uid"),
                        slug=rel.get("target_slug"),
                        title=rel.get("target_title"),
                    )
                    if other is None or other.id is None:
                        raise ValueError("Target project reference not found for relation.")
                    src_id, dst_id = project_id, other.id

                link_projects(
                    session,
                    src_id,
                    dst_id,
                    rel_kind,
                    notes=rel.get("notes"),
                    source_name=str(rel.get("source_name") or rec_source_name),
                    source_url=rel.get("source_url") or rec_source_url,
                )
        except Exception as exc:  # noqa: BLE001
            errors.append(f"record[{idx}] relation: {type(exc).__name__}: {exc}"[:300])

    session.commit()
    return {
        "processed": processed,
        "created": created,
        "matched": matched,
        "events_added": events_added,
        "financials_added": financials_added,
        "attributions_added": attributions_added,
        "errors": errors,
    }
