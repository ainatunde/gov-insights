"""Weekly governance change detection and deterministic citation-grounded civic Q&A."""
from __future__ import annotations

import json
import re
from collections import defaultdict
from collections.abc import Iterable, Sequence
from datetime import date, datetime, timedelta, timezone
from typing import Any

from sqlmodel import Session, select

from app.embeddings.store import semantic_search
from app.models import (
    ActivityEvent,
    AdminRegion,
    BudgetAllocation,
    ElectionResult,
    GovernmentDecision,
    GovernmentProject,
    Institution,
    OfficeMove,
    OfficeSeat,
    Official,
    PolicyRegulation,
    Position,
    ProcurementAward,
    ProjectOfficialAttribution,
    ProjectOrganizationRole,
    ProjectStatusEvent,
    TextEmbedding,
    utcnow,
)
from app.people.temporal import judicial_retirement_alerts
from app.projects.registry import project_financial_breakdown

SAMPLE_ASK_QUERIES: tuple[str, ...] = (
    "Who has served as Governor of Lagos State?",
    "Which governors have served in the Senate?",
    "Chief Justice of Nigeria",
    "Recent LGA leadership changes",
)

_STOP_WORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "any",
        "are",
        "as",
        "at",
        "be",
        "been",
        "between",
        "by",
        "current",
        "currently",
        "did",
        "do",
        "does",
        "for",
        "former",
        "from",
        "had",
        "has",
        "have",
        "held",
        "holding",
        "how",
        "in",
        "into",
        "is",
        "it",
        "latest",
        "list",
        "many",
        "nigeria",
        "nigerian",
        "now",
        "of",
        "on",
        "or",
        "past",
        "previous",
        "previously",
        "recent",
        "serve",
        "served",
        "serving",
        "show",
        "state",
        "tell",
        "than",
        "that",
        "the",
        "their",
        "these",
        "those",
        "to",
        "was",
        "were",
        "what",
        "when",
        "where",
        "which",
        "who",
        "whom",
        "whose",
        "with",
    }
)

_WEEKLY_LIMITATIONS: tuple[str, ...] = (
    "Unverified seats (incumbent_unknown or awaiting_verification) remain excluded from incumbency and vacancy claims until source-verified.",
    "Civic activity records with status='allegation' reflect reported proceedings or allegations, not adjudicated guilt or final court verdicts.",
    "Only active, publication-verified official records appear in public change summaries; pending office moves require editorial approval before updating tenures.",
)

_ASK_LIMITATIONS_TEXT = (
    "Answers are grounded strictly in verified, source-attributed records in Gov Insights; "
    "pending, rejected, or merged profiles are excluded. Unverified seats (incumbent_unknown or "
    "awaiting_verification) are excluded from incumbency claims, and items marked 'allegation' "
    "reflect reported proceedings rather than adjudicated guilt."
)


def _aware_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _iso_date(val: date | None) -> str | None:
    return val.isoformat() if val is not None else None


def _iso_dt(val: datetime | None) -> str | None:
    aware = _aware_utc(val)
    return aware.isoformat() if aware is not None else None


def _verified_officials_map(session: Session) -> dict[int, Official]:
    return {
        o.id: o
        for o in session.exec(
            select(Official).where(
                Official.active == True,  # noqa: E712
                Official.publication_status == "verified",
            )
        )
        if o.id is not None
    }


def _dedupe_citations(pairs: Iterable[tuple[str | None, str | None]]) -> list[dict[str, str | None]]:
    seen: set[tuple[str, str]] = set()
    citations: list[dict[str, str | None]] = []
    for raw_name, raw_url in pairs:
        name = (raw_name or "").strip()
        url = (raw_url or "").strip() or None
        if not name and not url:
            continue
        key = (name.lower(), (url or "").lower())
        if key in seen:
            continue
        seen.add(key)
        citations.append({"source_name": name or (url or "Source"), "source_url": url})
    return citations


def _tokenize(text: str, *, include_stop: bool = False) -> list[str]:
    tokens = re.findall(r"[a-z0-9]+", (text or "").lower())
    if include_stop:
        return tokens
    return [tok for tok in tokens if len(tok) >= 2 and tok not in _STOP_WORDS]


def _format_tenure_span(pos: Position) -> str:
    start = pos.started_on.isoformat() if pos.started_on else "unknown start"
    if pos.ended_on is not None:
        end = pos.ended_on.isoformat()
    elif pos.temporal_status == "current":
        end = "present"
    else:
        end = "unknown end"
    return f"{start} to {end}"


def _position_sort_key(pos: Position) -> tuple[date, date, int]:
    return (
        pos.started_on or date.min,
        pos.ended_on or date.max,
        pos.id or 0,
    )


def _match_region_ids(
    ql: str,
    regions: dict[int, AdminRegion],
) -> set[int]:
    """Identify AdminRegion IDs (including child LGAs of matched states) mentioned in query."""
    matched: set[int] = set()
    matched_state_ids: set[int] = set()
    for reg in regions.values():
        if reg.id is None:
            continue
        name_l = reg.name.lower().strip()
        if not name_l:
            continue
        # Strip trailing ' state' or ' lga' for matching if present
        base_name = re.sub(r"\s+(state|lga|local government)$", "", name_l).strip()
        candidates = {name_l}
        if base_name and len(base_name) >= 3:
            candidates.add(base_name)
        if any(re.search(rf"\b{re.escape(c)}\b", ql) for c in candidates):
            matched.add(reg.id)
            if reg.kind == "state":
                matched_state_ids.add(reg.id)

    if matched_state_ids:
        for reg in regions.values():
            if reg.id is not None and reg.parent_id in matched_state_ids:
                matched.add(reg.id)
    return matched


def _detect_role_facets(ql: str) -> list[str]:
    facets: list[str] = []
    if "deputy governor" in ql:
        facets.append("deputy_governor")
    elif re.search(r"\bgovernors?\b", ql):
        facets.append("governor")

    if re.search(r"\b(senate|senators?)\b", ql):
        facets.append("senate")
    if "house of representatives" in ql or "house of reps" in ql or re.search(r"\brepresentatives?\b", ql):
        facets.append("house_of_reps")
    if re.search(r"\bministers?\b", ql) or "federal executive council" in ql:
        facets.append("minister")
    if re.search(r"\b(judges?|justices?|judiciary|bench)\b", ql):
        facets.append("judge")
    if "attorney general" in ql or "attorney-general" in ql:
        facets.append("attorney_general")
    if re.search(r"\blga\b", ql) and re.search(r"\bchairm[ae]n\b", ql):
        facets.append("lga_chairman")
    elif "local government chairman" in ql or "local government chairmen" in ql:
        facets.append("lga_chairman")
    if re.search(r"\bspeaker\b", ql):
        facets.append("speaker")
    return facets


def _position_matches_facet(
    pos: Position,
    inst: Institution | None,
    facet: str,
) -> bool:
    title_l = (pos.title or "").lower()
    inst_l = (inst.name if inst else "").lower()
    inst_kind = (inst.kind if inst else "").lower()
    branch = (pos.branch or "").lower()

    if facet == "governor":
        return "governor" in title_l and "deputy" not in title_l
    if facet == "deputy_governor":
        return "deputy governor" in title_l
    if facet == "senate":
        return "senator" in title_l or "senate" in title_l or "senate" in inst_l
    if facet == "house_of_reps":
        return (
            "house of representatives" in inst_l
            or "house of representatives" in title_l
            or ("member" in title_l and "representative" in title_l)
            or title_l.startswith("representative")
        )
    if facet == "minister":
        return "minister" in title_l and "prime minister" not in title_l
    if facet == "judge":
        return (
            branch == "judicial"
            or inst_kind == "judiciary"
            or "justice" in title_l
            or "judge" in title_l
        )
    if facet == "attorney_general":
        return "attorney general" in title_l or "attorney-general" in title_l
    if facet == "lga_chairman":
        return (
            branch == "local_government"
            or inst_kind == "local_government"
            or ("chairman" in title_l and ("lga" in title_l or "council" in inst_l or "local government" in inst_l))
        )
    if facet == "speaker":
        return "speaker" in title_l
    return False


def weekly_governance_changes(
    session: Session,
    *,
    days: int = 7,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Detect verified weekly governance changes and editorial items requiring attention."""
    ref_now = _aware_utc(now) or utcnow()
    window_days = max(1, int(days))
    cutoff = ref_now - timedelta(days=window_days)
    cutoff_date = cutoff.date()
    stale_cutoff = ref_now - timedelta(days=90)

    verified_officials = _verified_officials_map(session)
    insts = {i.id: i for i in session.exec(select(Institution)) if i.id is not None}

    # 1. Recent approved/auto-approved moves on verified active officials
    approved_moves = list(
        session.exec(
            select(OfficeMove).where(OfficeMove.status.in_(["approved", "auto_approved"]))
        )
    )
    filtered_moves: list[tuple[datetime, OfficeMove]] = []
    for move in approved_moves:
        if move.official_id not in verified_officials:
            continue
        ts = _aware_utc(move.reviewed_at or move.created_at)
        if ts is None or ts < cutoff:
            continue
        filtered_moves.append((ts, move))
    filtered_moves.sort(
        key=lambda pair: (pair[0], pair[1].effective_on or date.min, pair[1].id or 0),
        reverse=True,
    )

    recent_appointments_and_moves: list[dict[str, Any]] = []
    citation_pairs: list[tuple[str | None, str | None]] = []
    for ts, move in filtered_moves[:15]:
        off = verified_officials[move.official_id]
        inst = insts.get(move.to_institution_id) if move.to_institution_id is not None else None
        recent_appointments_and_moves.append(
            {
                "id": move.id,
                "official_id": off.id,
                "official_name": off.name,
                "official_slug": off.slug,
                "move_kind": move.move_kind,
                "to_title": move.to_title or "",
                "to_seat_slug": move.to_seat_slug,
                "to_is_acting": bool(move.to_is_acting),
                "institution_name": inst.name if inst else None,
                "effective_on": _iso_date(move.effective_on),
                "reviewed_at": ts.isoformat(),
                "source_name": move.source_name,
                "source_url": move.source_url,
            }
        )
        citation_pairs.append((move.source_name, move.source_url))

    # 2. Recent civic activities on verified active officials
    all_activities = list(session.exec(select(ActivityEvent)))
    filtered_activities: list[tuple[date, datetime, ActivityEvent]] = []
    for ev in all_activities:
        if ev.official_id not in verified_officials:
            continue
        ev_created = _aware_utc(ev.created_at)
        in_window = (ev_created is not None and ev_created >= cutoff) or (
            ev.event_date is not None and ev.event_date >= cutoff_date
        )
        if not in_window:
            continue
        sort_d = ev.event_date or (ev_created.date() if ev_created else cutoff_date)
        filtered_activities.append((sort_d, ev_created or cutoff, ev))
    filtered_activities.sort(key=lambda item: (item[0], item[1], item[2].id or 0), reverse=True)

    recent_civic_activities: list[dict[str, Any]] = []
    for _, _, ev in filtered_activities[:15]:
        off = verified_officials[ev.official_id]
        inst = insts.get(ev.institution_id) if ev.institution_id is not None else None
        recent_civic_activities.append(
            {
                "id": ev.id,
                "official_id": off.id,
                "official_name": off.name,
                "official_slug": off.slug,
                "institution_name": inst.name if inst else None,
                "kind": ev.kind,
                "status": ev.status,
                "is_allegation": ev.status == "allegation",
                "title": ev.title,
                "summary": ev.summary,
                "event_date": _iso_date(ev.event_date),
                "source_name": ev.source_name,
                "source_url": ev.source_url,
            }
        )
        citation_pairs.append((ev.source_name, ev.source_url))

    # 3. Newly verified seats & current verified position lookup
    all_seats = list(session.exec(select(OfficeSeat)))
    verified_positions = (
        list(
            session.exec(
                select(Position).where(Position.official_id.in_(list(verified_officials)))
            )
        )
        if verified_officials
        else []
    )

    current_by_seat_id: dict[int, Position] = {}
    current_by_seat_slug: dict[str, Position] = {}
    stale_positions_count = 0
    for pos in verified_positions:
        if pos.ended_on is None and pos.temporal_status == "current":
            confirmed_at = _aware_utc(pos.last_confirmed_at)
            if confirmed_at is None or confirmed_at < stale_cutoff:
                stale_positions_count += 1
            if pos.seat_id is not None and pos.seat_id not in current_by_seat_id:
                current_by_seat_id[pos.seat_id] = pos
            if pos.seat_slug and pos.seat_slug not in current_by_seat_slug:
                current_by_seat_slug[pos.seat_slug] = pos

    recent_seats: list[tuple[datetime, OfficeSeat]] = []
    unverified_seats_count = 0
    for seat in all_seats:
        if seat.occupancy_status in ("incumbent_unknown", "awaiting_verification"):
            unverified_seats_count += 1
        if seat.occupancy_status in ("occupied_verified", "occupied_acting"):
            v_at = _aware_utc(seat.last_verified_at)
            if v_at is not None and v_at >= cutoff:
                recent_seats.append((v_at, seat))

    recent_seats.sort(key=lambda pair: (pair[0], pair[1].id or 0), reverse=True)
    newly_verified_seats: list[dict[str, Any]] = []
    for v_at, seat in recent_seats[:15]:
        inst = insts.get(seat.institution_id)
        holder_pos = (
            current_by_seat_id.get(seat.id) if seat.id is not None else None
        ) or current_by_seat_slug.get(seat.slug)
        holder_off = verified_officials.get(holder_pos.official_id) if holder_pos else None
        newly_verified_seats.append(
            {
                "id": seat.id,
                "slug": seat.slug,
                "title": seat.title,
                "branch": seat.branch,
                "occupancy_status": seat.occupancy_status,
                "institution_name": inst.name if inst else None,
                "holder_name": holder_off.name if holder_off else None,
                "holder_slug": holder_off.slug if holder_off else None,
                "last_verified_at": v_at.isoformat(),
                "source_name": holder_pos.source_name if holder_pos else None,
                "source_url": holder_pos.source_url if holder_pos else None,
            }
        )
        if holder_pos is not None:
            citation_pairs.append((holder_pos.source_name, holder_pos.source_url))

    # 4. Requires attention
    pending_moves_rows = list(
        session.exec(select(OfficeMove).where(OfficeMove.status == "pending"))
    )
    pending_moves_rows.sort(
        key=lambda m: (_aware_utc(m.created_at) or ref_now, m.id or 0),
        reverse=True,
    )
    pending_moves: list[dict[str, Any]] = []
    for m in pending_moves_rows[:10]:
        off = verified_officials.get(m.official_id)
        inst = insts.get(m.to_institution_id) if m.to_institution_id is not None else None
        pending_moves.append(
            {
                "id": m.id,
                "official_name": off.name if off else "Pending-review official",
                "official_slug": off.slug if off else None,
                "move_kind": m.move_kind,
                "to_title": m.to_title or "",
                "institution_name": inst.name if inst else None,
                "effective_on": _iso_date(m.effective_on),
                "source_name": m.source_name,
                "source_url": m.source_url,
                "status": m.status,
            }
        )

    raw_retirement_alerts = judicial_retirement_alerts(session)
    retirement_alerts: list[dict[str, Any]] = []
    for alert in raw_retirement_alerts:
        off_id = alert.get("official_id")
        if off_id not in verified_officials:
            continue
        enriched = dict(alert)
        enriched["official_slug"] = verified_officials[off_id].slug
        retirement_alerts.append(enriched)

    # 5. Recent project lifecycle events & project attention indicators (verified projects only)
    ref_today = ref_now.date()
    mou_expiry_horizon = ref_today + timedelta(days=90)
    project_terminal_statuses = frozenset(
        {
            "completed",
            "commissioned",
            "operational",
            "delivering_benefits",
            "cancelled",
            "abandoned",
            "mou_expired",
        }
    )
    verified_projects = list(
        session.exec(
            select(GovernmentProject).where(GovernmentProject.publication_status == "verified")
        )
    )
    verified_projects_by_id: dict[int, GovernmentProject] = {
        p.id: p for p in verified_projects if p.id is not None
    }
    overdue_projects_count = 0
    mous_expiring_90d_count = 0
    for proj in verified_projects:
        if proj.status not in project_terminal_statuses:
            deadline = (
                proj.revised_completion_on
                or proj.original_completion_on
                or proj.expected_completion_on
            )
            if deadline is not None and deadline < ref_today:
                overdue_projects_count += 1
        if (
            proj.status == "mou_signed"
            and proj.mou_expires_on is not None
            and ref_today <= proj.mou_expires_on <= mou_expiry_horizon
        ):
            mous_expiring_90d_count += 1

    project_events = (
        list(
            session.exec(
                select(ProjectStatusEvent).where(
                    ProjectStatusEvent.project_id.in_(list(verified_projects_by_id))
                )
            )
        )
        if verified_projects_by_id
        else []
    )
    filtered_project_events: list[tuple[date, datetime, ProjectStatusEvent]] = []
    conflicting_project_events_count = 0
    for pev in project_events:
        if pev.verification_status == "conflicting":
            conflicting_project_events_count += 1
        pev_ts = _aware_utc(pev.published_at or pev.created_at)
        in_window = (pev_ts is not None and pev_ts >= cutoff) or (
            pev.event_date is not None and pev.event_date >= cutoff_date
        )
        if not in_window:
            continue
        sort_d = pev.event_date or (pev_ts.date() if pev_ts else cutoff_date)
        filtered_project_events.append((sort_d, pev_ts or cutoff, pev))

    filtered_project_events.sort(key=lambda item: (item[0], item[1], item[2].id or 0), reverse=True)
    recent_project_events: list[dict[str, Any]] = []
    for _, pev_ts, pev in filtered_project_events[:15]:
        proj = verified_projects_by_id[pev.project_id]
        recent_project_events.append(
            {
                "id": pev.id,
                "project_id": proj.id,
                "canonical_uid": proj.canonical_uid,
                "project_slug": proj.slug,
                "project_title": proj.title,
                "commitment_kind": proj.commitment_kind,
                "event_kind": pev.event_kind,
                "from_status": pev.from_status,
                "to_status": pev.to_status,
                "title": pev.title,
                "summary": pev.summary,
                "event_date": _iso_date(pev.event_date),
                "published_at": pev_ts.isoformat(),
                "verification_status": pev.verification_status,
                "source_name": pev.source_name,
                "source_url": pev.source_url,
            }
        )
        citation_pairs.append((pev.source_name, pev.source_url))

    # 6. Recent verified government decisions & policy/regulatory circulars
    verified_decisions = list(
        session.exec(
            select(GovernmentDecision).where(GovernmentDecision.publication_status == "verified")
        )
    )
    filtered_decisions: list[tuple[date, datetime, GovernmentDecision]] = []
    decisions_followup_due_count = 0
    for dec in verified_decisions:
        followup_dt = _aware_utc(dec.next_followup_at)
        if followup_dt is not None and followup_dt <= ref_now:
            decisions_followup_due_count += 1
        dec_created = _aware_utc(dec.created_at)
        dec_updated = _aware_utc(dec.updated_at)
        in_window = (
            (dec_created is not None and dec_created >= cutoff)
            or (dec_updated is not None and dec_updated >= cutoff)
            or (dec.decision_date is not None and dec.decision_date >= cutoff_date)
        )
        if not in_window:
            continue
        sort_d = dec.decision_date or (dec_created.date() if dec_created else cutoff_date)
        filtered_decisions.append((sort_d, dec_updated or dec_created or cutoff, dec))

    filtered_decisions.sort(key=lambda item: (item[0], item[1], item[2].id or 0), reverse=True)
    recent_decisions: list[dict[str, Any]] = []
    for _, _, dec in filtered_decisions[:15]:
        inst = insts.get(dec.institution_id) if dec.institution_id is not None else None
        recent_decisions.append(
            {
                "id": dec.id,
                "canonical_uid": dec.canonical_uid,
                "slug": dec.slug,
                "title": dec.title,
                "decision_kind": dec.decision_kind,
                "announcing_authority": dec.announcing_authority,
                "institution_name": inst.name if inst else None,
                "sector": dec.sector,
                "decision_date": _iso_date(dec.decision_date),
                "effective_on": _iso_date(dec.effective_on),
                "implementation_status": dec.implementation_status,
                "summary": dec.summary,
                "verification_status": dec.verification_status,
                "source_name": dec.source_name,
                "source_url": dec.source_url,
                "url": f"/decisions/{dec.slug}",
            }
        )
        citation_pairs.append((dec.source_name, dec.source_url))

    verified_policies = list(
        session.exec(
            select(PolicyRegulation).where(PolicyRegulation.publication_status == "verified")
        )
    )
    filtered_policies: list[tuple[date, datetime, PolicyRegulation]] = []
    policies_followup_due_count = 0
    for pol in verified_policies:
        followup_dt = _aware_utc(pol.next_followup_at)
        if followup_dt is not None and followup_dt <= ref_now:
            policies_followup_due_count += 1
        pol_created = _aware_utc(pol.created_at)
        pol_updated = _aware_utc(pol.updated_at)
        in_window = (
            (pol_created is not None and pol_created >= cutoff)
            or (pol_updated is not None and pol_updated >= cutoff)
            or (pol.announced_on is not None and pol.announced_on >= cutoff_date)
            or (pol.effective_on is not None and pol.effective_on >= cutoff_date)
        )
        if not in_window:
            continue
        sort_d = pol.announced_on or pol.effective_on or (pol_created.date() if pol_created else cutoff_date)
        filtered_policies.append((sort_d, pol_updated or pol_created or cutoff, pol))

    filtered_policies.sort(key=lambda item: (item[0], item[1], item[2].id or 0), reverse=True)
    recent_policies: list[dict[str, Any]] = []
    for _, _, pol in filtered_policies[:15]:
        reg = insts.get(pol.regulator_institution_id) if pol.regulator_institution_id is not None else None
        recent_policies.append(
            {
                "id": pol.id,
                "canonical_uid": pol.canonical_uid,
                "slug": pol.slug,
                "title": pol.title,
                "policy_kind": pol.policy_kind,
                "reference_code": pol.reference_code,
                "regulator_name": reg.name if reg else None,
                "sector": pol.sector,
                "status": pol.status,
                "announced_on": _iso_date(pol.announced_on),
                "effective_on": _iso_date(pol.effective_on),
                "what_changed": pol.what_changed,
                "who_is_affected": pol.who_is_affected,
                "summary": pol.summary,
                "verification_status": pol.verification_status,
                "source_name": pol.source_name,
                "source_url": pol.source_url,
                "url": f"/policies/{pol.slug}",
            }
        )
        citation_pairs.append((pol.source_name, pol.source_url))

    return {
        "window_days": window_days,
        "as_of": ref_now.isoformat(),
        "cutoff": cutoff.isoformat(),
        "summary": {
            "appointments_and_moves_count": len(recent_appointments_and_moves),
            "civic_activities_count": len(recent_civic_activities),
            "newly_verified_seats_count": len(newly_verified_seats),
            "project_events_count": len(recent_project_events),
            "recent_decisions_count": len(recent_decisions),
            "recent_policies_count": len(recent_policies),
        },
        "what_changed": {
            "recent_appointments_and_moves": recent_appointments_and_moves,
            "recent_civic_activities": recent_civic_activities,
            "newly_verified_seats": newly_verified_seats,
            "recent_project_events": recent_project_events,
            "recent_decisions": recent_decisions,
            "recent_policies": recent_policies,
        },
        "recent_decisions": recent_decisions,
        "recent_policies": recent_policies,
        "requires_attention": {
            "pending_moves_count": len(pending_moves_rows),
            "pending_moves": pending_moves,
            "judicial_retirement_alerts": retirement_alerts,
            "stale_positions_count": stale_positions_count,
            "unverified_seats_count": unverified_seats_count,
            "overdue_projects_count": overdue_projects_count,
            "mous_expiring_90d_count": mous_expiring_90d_count,
            "conflicting_project_events_count": conflicting_project_events_count,
            "decisions_followup_due_count": decisions_followup_due_count,
            "policies_followup_due_count": policies_followup_due_count,
            "recent_decisions_count": len(recent_decisions),
            "recent_policies_count": len(recent_policies),
        },
        "limitations": list(_WEEKLY_LIMITATIONS),
        "citations": _dedupe_citations(citation_pairs),
    }


def _classify_intent(ql: str) -> tuple[str, list[str]]:
    facets = _detect_role_facets(ql)
    if len(facets) >= 2:
        return "cross_institution_overlap", facets

    tokens = set(_tokenize(ql, include_stop=True))
    activity_triggers = {
        "bill",
        "bills",
        "ruling",
        "rulings",
        "tribunal",
        "tribunals",
        "hearing",
        "hearings",
        "probe",
        "probes",
        "judgment",
        "judgement",
        "allegation",
        "allegations",
        "indictment",
        "declaration",
        "declarations",
        "trial",
        "petition",
    }
    if tokens & activity_triggers or (
        "court" in tokens
        and not any(p in ql for p in ("chief justice", "president of the court", "justice of the"))
    ):
        return "civic_activities", facets

    finance_triggers = {
        "budget",
        "budgets",
        "procurement",
        "procurements",
        "contract",
        "contracts",
        "project",
        "projects",
        "contractor",
        "contractors",
        "expenditure",
        "expenditures",
        "allocation",
        "allocations",
        "ngn",
        "naira",
        "mou",
        "mous",
        "memorandum",
        "memoranda",
        "agreement",
        "agreements",
        "commitment",
        "commitments",
        "fdi",
        "ppp",
        "highway",
        "highways",
        "bridge",
        "bridges",
        "rail",
        "railway",
        "port",
        "ports",
        "dam",
        "dams",
        "hydro",
        "investment",
        "investments",
        "commissioned",
        "stalled",
    }
    if tokens & finance_triggers or any(
        re.search(rf"\b{kw}", ql)
        for kw in (
            "budget",
            "procurement",
            "contract",
            "project",
            "contractor",
            "expenditure",
            "allocation",
            "naira",
            "memorand",
            "agreement",
            "commitment",
            "highway",
            "bridge",
            "railway",
            "investment",
            "commissioned",
            "stalled",
        )
    ):
        return "public_finance", facets

    electoral_triggers = {
        "election",
        "elections",
        "votes",
        "vote",
        "constituency",
        "constituencies",
        "winner",
        "winners",
        "turnout",
        "inec",
        "ballot",
        "ballots",
    }
    if tokens & electoral_triggers or any(
        re.search(rf"\b{kw}", ql)
        for kw in ("election", "constituenc", "winner", "turnout", "inec", "ballot")
    ):
        return "electoral_history", facets

    if (
        "lga" in tokens
        or "lgas" in tokens
        or "local government" in ql
        or any(w in tokens for w in ("vacant", "vacancy", "vacancies", "acting", "chairmanship", "chairmanships", "chairmen"))
    ):
        return "lga_and_seats", facets

    timeline_phrases = (
        "who has served",
        "who served",
        "who is",
        "who was",
        "succession",
        "predecessor",
        "successor",
        "chief justice",
        "governor of",
        "deputy governor of",
        "chairman of",
        "minister of",
        "senate president",
        "speaker of",
        "president of nigeria",
    )
    if ql.startswith("who") or any(p in ql for p in timeline_phrases):
        return "officeholder_timeline", facets

    return "general_lookup", facets


def _answer_cross_institution(
    q: str,
    ql: str,
    facets: list[str],
    verified_officials: dict[int, Official],
    positions_by_official: dict[int, list[Position]],
    insts: dict[int, Institution],
    regions: dict[int, AdminRegion],
    limit: int,
) -> dict[str, Any]:
    target_facets = facets[:2]
    matched_region_ids = _match_region_ids(ql, regions)

    matches: list[tuple[int, Official, list[Position]]] = []
    for off_id, off in verified_officials.items():
        pos_list = positions_by_official.get(off_id, [])
        if not pos_list:
            continue
        facet_hits: dict[str, list[Position]] = {}
        for facet in target_facets:
            matched_pos = [
                p for p in pos_list if _position_matches_facet(p, insts.get(p.institution_id), facet)
            ]
            if matched_pos:
                facet_hits[facet] = matched_pos
        if len(facet_hits) < len(target_facets):
            continue

        combined: list[Position] = []
        seen_pid: set[int | None] = set()
        for facet in target_facets:
            for p in facet_hits[facet]:
                if p.id not in seen_pid:
                    seen_pid.add(p.id)
                    combined.append(p)
        combined.sort(key=_position_sort_key)

        region_bonus = 0
        if matched_region_ids:
            if off.state_region_id in matched_region_ids or off.lga_region_id in matched_region_ids:
                region_bonus += 2
            for p in combined:
                inst = insts.get(p.institution_id)
                if inst and inst.region_id in matched_region_ids:
                    region_bonus += 2
            if region_bonus == 0:
                continue

        matches.append((region_bonus, off, combined))

    matches.sort(key=lambda item: (-item[0], item[1].name.lower()))
    selected = matches[:limit]

    facts: list[dict[str, Any]] = []
    citation_pairs: list[tuple[str | None, str | None]] = []
    for _, off, pos_list in selected:
        parts: list[str] = []
        serialized_positions: list[dict[str, Any]] = []
        for p in pos_list:
            inst = insts.get(p.institution_id)
            inst_label = f" ({inst.name})" if inst else ""
            parts.append(f"{p.title}{inst_label} [{_format_tenure_span(p)}, {p.temporal_status}]")
            citation_pairs.append((p.source_name, p.source_url))
            serialized_positions.append(
                {
                    "title": p.title,
                    "institution_name": inst.name if inst else None,
                    "started_on": _iso_date(p.started_on),
                    "ended_on": _iso_date(p.ended_on),
                    "temporal_status": p.temporal_status,
                    "source_name": p.source_name,
                    "source_url": p.source_url,
                }
            )
        primary_pos = pos_list[-1]
        facts.append(
            {
                "title": off.name,
                "detail": " | ".join(parts),
                "url": f"/officials/{off.slug}",
                "source_name": primary_pos.source_name,
                "source_url": primary_pos.source_url,
                "badge": "Cross-Institution",
                "positions": serialized_positions,
            }
        )

    facet_labels = " and ".join(f.replace("_", " ") for f in target_facets)
    if facts:
        answer = (
            f"Found {len(matches)} verified official(s) with recorded roles across both {facet_labels}; "
            f"showing {len(facts)}."
        )
    else:
        answer = f"No verified officials in the database currently show recorded positions across both {facet_labels}."

    return {
        "query": q,
        "intent": "cross_institution_overlap",
        "answer": answer,
        "facts": facts,
        "citations": _dedupe_citations(citation_pairs),
        "limitations": _ASK_LIMITATIONS_TEXT,
    }


def _general_lookup_facts(
    q: str,
    ql: str,
    verified_officials: dict[int, Official],
    positions_by_official: dict[int, list[Position]],
    insts: dict[int, Institution],
    seats: list[OfficeSeat],
    activities: list[ActivityEvent],
    limit: int,
    *,
    projects: list[GovernmentProject] | None = None,
    decisions: list[GovernmentDecision] | None = None,
    policies: list[PolicyRegulation] | None = None,
    session: Session | None = None,
) -> tuple[list[dict[str, Any]], list[tuple[str | None, str | None]]]:
    tokens = _tokenize(q)
    if not tokens:
        tokens = _tokenize(q, include_stop=True)

    scored: list[tuple[int, dict[str, Any], tuple[str | None, str | None]]] = []

    for off_id, off in verified_officials.items():
        haystack = " ".join(
            [
                off.name,
                off.normalized_name,
                off.summary or "",
                off.hometown or "",
                off.party_slug or "",
            ]
        ).lower()
        score = sum(2 if tok in off.name.lower() else 1 for tok in tokens if tok in haystack)
        if ql and ql in off.name.lower():
            score += 4
        if score <= 0:
            continue
        pos_list = sorted(positions_by_official.get(off_id, []), key=_position_sort_key)
        current_pos = next(
            (p for p in reversed(pos_list) if p.ended_on is None and p.temporal_status == "current"),
            pos_list[-1] if pos_list else None,
        )
        if current_pos:
            inst = insts.get(current_pos.institution_id)
            detail = f"{current_pos.title}" + (f" · {inst.name}" if inst else "") + f" ({current_pos.temporal_status})"
            src_name, src_url = current_pos.source_name, current_pos.source_url
            badge = current_pos.temporal_status
        else:
            detail = off.summary or "Verified public official record."
            src_name, src_url = "Gov Insights Verified Registry", None
            badge = "Verified Official"
        scored.append(
            (
                score,
                {
                    "title": off.name,
                    "detail": detail,
                    "url": f"/officials/{off.slug}",
                    "source_name": src_name,
                    "source_url": src_url,
                    "badge": badge,
                },
                (src_name, src_url),
            )
        )

    for seat in seats:
        inst = insts.get(seat.institution_id)
        haystack = f"{seat.title} {seat.slug} {inst.name if inst else ''}".lower()
        score = sum(1 for tok in tokens if tok in haystack)
        if score <= 0:
            continue
        scored.append(
            (
                score,
                {
                    "title": seat.title,
                    "detail": f"{inst.name if inst else 'Public Office'} · Seat status: {seat.occupancy_status.replace('_', ' ')}",
                    "url": f"/seats?seat={seat.slug}",
                    "source_name": "Gov Insights Seat Registry",
                    "source_url": None,
                    "badge": seat.occupancy_status,
                },
                ("Gov Insights Seat Registry", None),
            )
        )

    for inst in insts.values():
        haystack = f"{inst.name} {inst.description or ''}".lower()
        score = sum(1 for tok in tokens if tok in haystack)
        if score <= 0:
            continue
        scored.append(
            (
                score,
                {
                    "title": inst.name,
                    "detail": f"{inst.kind.replace('_', ' ').title()} · {inst.description or 'Verified institutional record.'}",
                    "url": f"/institutions/{inst.slug}",
                    "source_name": "Gov Insights Institutional Registry",
                    "source_url": inst.website,
                    "badge": inst.kind.replace("_", " "),
                },
                ("Gov Insights Institutional Registry", inst.website),
            )
        )

    for ev in activities:
        if ev.official_id not in verified_officials:
            continue
        off = verified_officials[ev.official_id]
        haystack = f"{ev.title} {ev.summary or ''} {off.name}".lower()
        score = sum(1 for tok in tokens if tok in haystack)
        if score <= 0:
            continue
        scored.append(
            (
                score,
                {
                    "title": f"{ev.title} ({off.name})",
                    "detail": ev.summary or f"{ev.kind} ({ev.status})",
                    "url": f"/officials/{off.slug}",
                    "source_name": ev.source_name,
                    "source_url": ev.source_url,
                    "badge": "allegation" if ev.status == "allegation" else f"{ev.kind} · {ev.status}",
                },
                (ev.source_name, ev.source_url),
            )
        )

    for proj in projects or []:
        haystack = " ".join(
            [
                proj.title,
                proj.aliases_json or "",
                proj.canonical_uid or "",
                proj.commitment_kind or "",
                proj.sector or "",
                proj.location_text or "",
                proj.summary or "",
                proj.administration_label or "",
            ]
        ).lower()
        score = sum(2 if tok in proj.title.lower() else 1 for tok in tokens if tok in haystack)
        if ql and ql in proj.title.lower():
            score += 4
        if score <= 0:
            continue
        detail = (
            f"{(proj.commitment_kind or 'project').replace('_', ' ').title()} · "
            f"Status: {(proj.status or 'unknown').replace('_', ' ')}"
            + (f" · {proj.canonical_uid}" if proj.canonical_uid else "")
            + (f" · {proj.summary}" if proj.summary else "")
        )
        scored.append(
            (
                score,
                {
                    "title": proj.title,
                    "detail": detail[:320],
                    "url": f"/projects/{proj.slug}",
                    "source_name": proj.source_name,
                    "source_url": proj.source_url,
                    "badge": f"project · {(proj.status or 'unknown').replace('_', ' ')}",
                },
                (proj.source_name, proj.source_url),
            )
        )

    decision_rows = (
        decisions
        if decisions is not None
        else (
            list(
                session.exec(
                    select(GovernmentDecision).where(
                        GovernmentDecision.publication_status == "verified"
                    )
                )
            )
            if session is not None
            else []
        )
    )
    for dec in decision_rows:
        if dec.publication_status != "verified":
            continue
        inst = insts.get(dec.institution_id) if dec.institution_id is not None else None
        haystack = " ".join(
            [
                dec.title,
                dec.canonical_uid or "",
                dec.decision_kind or "",
                dec.announcing_authority or "",
                dec.sector or "",
                dec.summary or "",
                dec.implementation_requirements or "",
                dec.administration_label or "",
                inst.name if inst else "",
            ]
        ).lower()
        score = sum(2 if tok in dec.title.lower() else 1 for tok in tokens if tok in haystack)
        if ql and ql in dec.title.lower():
            score += 4
        if score <= 0:
            continue
        detail = (
            f"{(dec.decision_kind or 'decision').replace('_', ' ').title()} · "
            f"{dec.announcing_authority} · "
            f"Status: {(dec.implementation_status or 'announced').replace('_', ' ')}"
            + (f" · Date: {dec.decision_date.isoformat()}" if dec.decision_date else "")
            + (f" · {dec.summary}" if dec.summary else "")
        )
        scored.append(
            (
                score,
                {
                    "title": dec.title,
                    "detail": detail[:320],
                    "url": f"/decisions/{dec.slug}",
                    "source_name": dec.source_name,
                    "source_url": dec.source_url,
                    "badge": f"decision · {(dec.implementation_status or 'announced').replace('_', ' ')}",
                },
                (dec.source_name, dec.source_url),
            )
        )

    policy_rows = (
        policies
        if policies is not None
        else (
            list(
                session.exec(
                    select(PolicyRegulation).where(
                        PolicyRegulation.publication_status == "verified"
                    )
                )
            )
            if session is not None
            else []
        )
    )
    for pol in policy_rows:
        if pol.publication_status != "verified":
            continue
        reg = insts.get(pol.regulator_institution_id) if pol.regulator_institution_id is not None else None
        haystack = " ".join(
            [
                pol.title,
                pol.canonical_uid or "",
                pol.policy_kind or "",
                pol.reference_code or "",
                pol.sector or "",
                pol.what_changed or "",
                pol.why_it_matters or "",
                pol.who_is_affected or "",
                pol.summary or "",
                reg.name if reg else "",
            ]
        ).lower()
        score = sum(2 if tok in pol.title.lower() else 1 for tok in tokens if tok in haystack)
        if pol.reference_code and ql and ql in pol.reference_code.lower():
            score += 4
        if ql and ql in pol.title.lower():
            score += 4
        if score <= 0:
            continue
        detail = (
            f"{(pol.policy_kind or 'policy').replace('_', ' ').title()}"
            + (f" ({pol.reference_code})" if pol.reference_code else "")
            + f" · Status: {(pol.status or 'proposed').replace('_', ' ')}"
            + (f" · Effective: {pol.effective_on.isoformat()}" if pol.effective_on else "")
            + (
                f" · {pol.what_changed}"
                if pol.what_changed
                else (f" · {pol.summary}" if pol.summary else "")
            )
        )
        scored.append(
            (
                score,
                {
                    "title": pol.title,
                    "detail": detail[:320],
                    "url": f"/policies/{pol.slug}",
                    "source_name": pol.source_name,
                    "source_url": pol.source_url,
                    "badge": f"policy · {(pol.status or 'proposed').replace('_', ' ')}",
                },
                (pol.source_name, pol.source_url),
            )
        )

    scored.sort(key=lambda item: (-item[0], item[1]["title"].lower()))
    top = scored[:limit]
    return [item[1] for item in top], [item[2] for item in top]


def _answer_officeholder_timeline(
    q: str,
    ql: str,
    verified_officials: dict[int, Official],
    positions: list[Position],
    positions_by_official: dict[int, list[Position]],
    insts: dict[int, Institution],
    regions: dict[int, AdminRegion],
    seats: list[OfficeSeat],
    activities: list[ActivityEvent],
    limit: int,
) -> dict[str, Any]:
    tokens = _tokenize(q)
    matched_region_ids = _match_region_ids(ql, regions)
    wants_deputy = "deputy" in ql

    # 1. Score canonical seats
    best_seat: OfficeSeat | None = None
    best_seat_score = 0
    for seat in seats:
        inst = insts.get(seat.institution_id)
        reg = regions.get(seat.region_id) if seat.region_id is not None else None
        seat_text = " ".join(
            [seat.title, seat.slug.replace("-", " "), inst.name if inst else "", reg.name if reg else ""]
        ).lower()
        if not wants_deputy and "deputy" in seat.title.lower():
            continue
        score = sum(2 if tok in seat.title.lower() else 1 for tok in tokens if tok in seat_text)
        if matched_region_ids and (
            seat.region_id in matched_region_ids or (inst and inst.region_id in matched_region_ids)
        ):
            score += 3
        if score > best_seat_score:
            best_seat_score = score
            best_seat = seat

    # Require at least meaningful overlap on the seat title if tokens exist
    matched_positions: list[Position] = []
    if best_seat is not None and best_seat_score >= max(2, len(tokens)):
        seat_positions = [
            p
            for p in positions
            if p.seat_id == best_seat.id or (best_seat.slug and p.seat_slug == best_seat.slug)
        ]
        matched_positions.extend(seat_positions)

    # 2. Also match verified Position titles / Institutions / Regions when seat link wasn't populated
    if not matched_positions and tokens:
        scored_pos: list[tuple[int, Position]] = []
        for pos in positions:
            if not wants_deputy and "deputy" in (pos.title or "").lower():
                continue
            inst = insts.get(pos.institution_id)
            reg = regions.get(inst.region_id) if inst and inst.region_id is not None else None
            pos_text = " ".join(
                [pos.title or "", inst.name if inst else "", reg.name if reg else ""]
            ).lower()
            hits = [tok for tok in tokens if tok in pos_text]
            if not hits:
                continue
            score = len(hits)
            if all(tok in pos_text for tok in tokens):
                score += 3
            if matched_region_ids and inst and inst.region_id in matched_region_ids:
                score += 2
            # Require at least half of significant tokens (or >=2 tokens, or 1 if only 1 token)
            min_required = 1 if len(tokens) == 1 else max(2, (len(tokens) + 1) // 2)
            if len(hits) >= min_required:
                scored_pos.append((score, pos))

        if scored_pos:
            max_score = max(s for s, _ in scored_pos)
            matched_positions = [p for s, p in scored_pos if s >= max(1, max_score - 1)]

    # Deduplicate and sort chronologically
    seen_ids: set[int | None] = set()
    unique_positions: list[Position] = []
    for pos in matched_positions:
        if pos.id in seen_ids:
            continue
        seen_ids.add(pos.id)
        unique_positions.append(pos)
    unique_positions.sort(key=_position_sort_key)

    if unique_positions:
        windowed = unique_positions[-limit:]
        facts: list[dict[str, Any]] = []
        citation_pairs: list[tuple[str | None, str | None]] = []
        current_holders: list[str] = []

        for pos in windowed:
            off = verified_officials.get(pos.official_id)
            if off is None:
                continue
            inst = insts.get(pos.institution_id)
            span = _format_tenure_span(pos)
            if pos.ended_on is None and pos.temporal_status == "current":
                current_holders.append(off.name)
            badge = "Acting" if pos.is_acting else pos.temporal_status
            facts.append(
                {
                    "title": f"{off.name} — {pos.title}",
                    "detail": f"{inst.name if inst else 'Public Office'} · {span} · Status: {pos.temporal_status}",
                    "url": f"/officials/{off.slug}",
                    "source_name": pos.source_name,
                    "source_url": pos.source_url,
                    "badge": badge,
                    "started_on": _iso_date(pos.started_on),
                    "ended_on": _iso_date(pos.ended_on),
                    "temporal_status": pos.temporal_status,
                }
            )
            citation_pairs.append((pos.source_name, pos.source_url))

        if current_holders:
            answer = (
                f"Current verified officeholder: {', '.join(current_holders)}. "
                f"Showing {len(facts)} chronological tenure record(s) from verified sources."
            )
        elif best_seat and best_seat.occupancy_status == "confirmed_vacant":
            answer = (
                f"{best_seat.title} is currently confirmed vacant. "
                f"Showing {len(facts)} historical verified holder(s)."
            )
        else:
            answer = (
                f"Found {len(unique_positions)} verified tenure record(s) matching '{q}' "
                f"(no confirmed current incumbent on record)."
            )

        return {
            "query": q,
            "intent": "officeholder_timeline",
            "answer": answer,
            "facts": facts,
            "citations": _dedupe_citations(citation_pairs),
            "limitations": _ASK_LIMITATIONS_TEXT,
        }

    # 3. If a seat matched without verified position holders (e.g. vacant or unverified seat)
    if best_seat is not None and best_seat_score >= max(2, len(tokens)):
        inst = insts.get(best_seat.institution_id)
        if best_seat.occupancy_status in ("incumbent_unknown", "awaiting_verification"):
            answer = (
                f"{best_seat.title} is currently marked '{best_seat.occupancy_status}' "
                "and has no verified incumbent on record."
            )
        else:
            answer = (
                f"{best_seat.title} is marked '{best_seat.occupancy_status}' with no verified holder entries."
            )
        return {
            "query": q,
            "intent": "officeholder_timeline",
            "answer": answer,
            "facts": [
                {
                    "title": best_seat.title,
                    "detail": f"{inst.name if inst else 'Public Office'} · Seat status: {best_seat.occupancy_status.replace('_', ' ')}",
                    "url": f"/seats?seat={best_seat.slug}",
                    "source_name": "Gov Insights Seat Registry",
                    "source_url": None,
                    "badge": best_seat.occupancy_status,
                }
            ],
            "citations": [{"source_name": "Gov Insights Seat Registry", "source_url": None}],
            "limitations": _ASK_LIMITATIONS_TEXT,
        }

    # 4. Fallback to verified official/entity lookup (e.g. "Who is <Name>?")
    fallback_facts, fallback_cites = _general_lookup_facts(
        q, ql, verified_officials, positions_by_official, insts, seats, activities, limit
    )
    answer = (
        f"Found {len(fallback_facts)} verified record(s) matching '{q}'."
        if fallback_facts
        else f"No verified officeholder or tenure records matched '{q}'."
    )
    return {
        "query": q,
        "intent": "officeholder_timeline",
        "answer": answer,
        "facts": fallback_facts,
        "citations": _dedupe_citations(fallback_cites),
        "limitations": _ASK_LIMITATIONS_TEXT,
    }


def _answer_lga_and_seats(
    session: Session,
    q: str,
    ql: str,
    verified_officials: dict[int, Official],
    positions: list[Position],
    insts: dict[int, Institution],
    regions: dict[int, AdminRegion],
    seats: list[OfficeSeat],
    limit: int,
) -> dict[str, Any]:
    matched_region_ids = _match_region_ids(ql, regions)
    tokens = _tokenize(q)

    wants_lga = "lga" in ql or "local government" in ql or "chairm" in ql
    wants_vacant = "vacant" in ql or "vacanc" in ql
    wants_acting = "acting" in ql

    current_by_seat_id: dict[int, Position] = {}
    current_by_seat_slug: dict[str, Position] = {}
    for pos in positions:
        if pos.ended_on is None and pos.temporal_status == "current":
            if pos.seat_id is not None and pos.seat_id not in current_by_seat_id:
                current_by_seat_id[pos.seat_id] = pos
            if pos.seat_slug and pos.seat_slug not in current_by_seat_slug:
                current_by_seat_slug[pos.seat_slug] = pos

    candidate_seats: list[OfficeSeat] = []
    for seat in seats:
        inst = insts.get(seat.institution_id)
        is_lga = seat.branch == "local_government" or seat.slug.startswith("chairman-")
        if wants_lga and not is_lga:
            continue
        if wants_vacant and seat.occupancy_status != "confirmed_vacant":
            continue
        if wants_acting and seat.occupancy_status != "occupied_acting":
            continue
        if matched_region_ids:
            in_region = seat.region_id in matched_region_ids or (
                inst is not None and inst.region_id in matched_region_ids
            )
            if not in_region:
                continue
        candidate_seats.append(seat)

    # Recent approved moves on verified officials (matching LGA/state if requested)
    approved_moves = list(
        session.exec(
            select(OfficeMove).where(OfficeMove.status.in_(["approved", "auto_approved"]))
        )
    )
    relevant_moves: list[OfficeMove] = []
    for mv in approved_moves:
        if mv.official_id not in verified_officials:
            continue
        inst = insts.get(mv.to_institution_id) if mv.to_institution_id is not None else None
        is_lga_move = (
            (mv.to_branch == "local_government")
            or (inst is not None and inst.kind == "local_government")
            or (mv.to_seat_slug or "").startswith("chairman-")
            or "lga" in (mv.to_title or "").lower()
            or "local government" in (mv.to_title or "").lower()
        )
        if wants_lga and not is_lga_move:
            continue
        if wants_acting and not mv.to_is_acting:
            continue
        if matched_region_ids:
            off = verified_officials[mv.official_id]
            in_region = (
                (inst is not None and inst.region_id in matched_region_ids)
                or off.state_region_id in matched_region_ids
                or off.lga_region_id in matched_region_ids
            )
            if not in_region:
                continue
        relevant_moves.append(mv)
    relevant_moves.sort(
        key=lambda m: (_aware_utc(m.reviewed_at or m.created_at) or datetime.min.replace(tzinfo=timezone.utc), m.id or 0),
        reverse=True,
    )

    facts: list[dict[str, Any]] = []
    citation_pairs: list[tuple[str | None, str | None]] = []

    for mv in relevant_moves[: max(1, limit // 2)]:
        off = verified_officials[mv.official_id]
        inst = insts.get(mv.to_institution_id) if mv.to_institution_id is not None else None
        eff = f"Effective {mv.effective_on.isoformat()}" if mv.effective_on else "Effective date unrecorded"
        facts.append(
            {
                "title": f"{off.name} — {mv.to_title or mv.move_kind.replace('_', ' ').title()}",
                "detail": f"{inst.name if inst else 'Public Office'} · {mv.move_kind.replace('_', ' ')} · {eff}",
                "url": f"/officials/{off.slug}",
                "source_name": mv.source_name,
                "source_url": mv.source_url,
                "badge": f"Move · {mv.move_kind}",
            }
        )
        citation_pairs.append((mv.source_name, mv.source_url))

    # Prioritize verified occupied / acting / confirmed vacant seats over unverified ones
    status_rank = {
        "confirmed_vacant": 0,
        "occupied_acting": 1,
        "occupied_verified": 2,
        "disputed": 3,
        "awaiting_verification": 4,
        "incumbent_unknown": 5,
        "abolished": 6,
    }
    candidate_seats.sort(
        key=lambda s: (
            status_rank.get(s.occupancy_status, 9),
            -sum(1 for tok in tokens if tok in f"{s.title} {s.slug}".lower()),
            s.title.lower(),
        )
    )

    remaining_slots = max(0, limit - len(facts))
    for seat in candidate_seats[:remaining_slots]:
        inst = insts.get(seat.institution_id)
        holder_pos = (
            current_by_seat_id.get(seat.id) if seat.id is not None else None
        ) or current_by_seat_slug.get(seat.slug)
        holder_off = verified_officials.get(holder_pos.official_id) if holder_pos else None

        if seat.occupancy_status in ("occupied_verified", "occupied_acting") and holder_off:
            detail = (
                f"{inst.name if inst else 'Public Office'} · Verified holder: {holder_off.name}"
                + (" (Acting)" if seat.occupancy_status == "occupied_acting" else "")
            )
            src_name = holder_pos.source_name if holder_pos else "Gov Insights Seat Registry"
            src_url = holder_pos.source_url if holder_pos else None
        elif seat.occupancy_status in ("incumbent_unknown", "awaiting_verification"):
            detail = (
                f"{inst.name if inst else 'Public Office'} · Unverified seat "
                "(excluded from incumbency claims until verified)"
            )
            src_name = "Gov Insights Seat Registry"
            src_url = None
        else:
            detail = f"{inst.name if inst else 'Public Office'} · Status: {seat.occupancy_status.replace('_', ' ')}"
            src_name = "Gov Insights Seat Registry"
            src_url = None

        facts.append(
            {
                "title": seat.title,
                "detail": detail,
                "url": f"/seats?seat={seat.slug}",
                "source_name": src_name,
                "source_url": src_url,
                "badge": seat.occupancy_status,
            }
        )
        citation_pairs.append((src_name, src_url))

    verified_occupied_ct = sum(
        1 for s in candidate_seats if s.occupancy_status in ("occupied_verified", "occupied_acting")
    )
    vacant_ct = sum(1 for s in candidate_seats if s.occupancy_status == "confirmed_vacant")
    unverified_ct = sum(
        1 for s in candidate_seats if s.occupancy_status in ("incumbent_unknown", "awaiting_verification")
    )

    if facts:
        answer = (
            f"Found {len(relevant_moves)} verified office move(s) and {len(candidate_seats)} matching seat(s) "
            f"({verified_occupied_ct} verified/acting occupied, {vacant_ct} confirmed vacant, "
            f"{unverified_ct} unverified excluded from incumbency claims)."
        )
    else:
        answer = f"No verified LGA or seat records matched '{q}'."

    return {
        "query": q,
        "intent": "lga_and_seats",
        "answer": answer,
        "facts": facts,
        "citations": _dedupe_citations(citation_pairs),
        "limitations": _ASK_LIMITATIONS_TEXT,
    }


def _answer_civic_activities(
    q: str,
    ql: str,
    verified_officials: dict[int, Official],
    insts: dict[int, Institution],
    activities: list[ActivityEvent],
    limit: int,
) -> dict[str, Any]:
    tokens = _tokenize(q)
    kind_map = {
        "bill": "bill",
        "bills": "bill",
        "hearing": "hearing",
        "hearings": "hearing",
        "ruling": "ruling",
        "rulings": "ruling",
        "judgment": "ruling",
        "judgement": "ruling",
        "tribunal": "tribunal",
        "tribunals": "tribunal",
        "probe": "probe",
        "probes": "probe",
        "declaration": "declaration",
        "declarations": "declaration",
    }
    requested_kinds = {kind_map[tok] for tok in _tokenize(ql, include_stop=True) if tok in kind_map}
    if "court" in ql and not requested_kinds:
        requested_kinds = {"ruling", "tribunal", "hearing"}

    generic_activity_words = set(kind_map) | {"court", "courts", "activity", "activities", "allegation", "allegations"}
    narrow_tokens = [tok for tok in tokens if tok not in generic_activity_words]

    matched: list[tuple[int, date, datetime, ActivityEvent]] = []
    for ev in activities:
        if ev.official_id not in verified_officials:
            continue
        off = verified_officials[ev.official_id]
        inst = insts.get(ev.institution_id) if ev.institution_id is not None else None
        haystack = f"{ev.title} {ev.summary or ''} {off.name} {inst.name if inst else ''}".lower()

        if requested_kinds and ev.kind not in requested_kinds and "court" not in haystack:
            continue
        if "allegation" in ql and ev.status != "allegation" and "allegation" not in haystack:
            continue
        if narrow_tokens and not any(tok in haystack for tok in narrow_tokens):
            continue

        score = sum(1 for tok in narrow_tokens if tok in haystack)
        sort_d = ev.event_date or (_aware_utc(ev.created_at).date() if ev.created_at else date.min)
        sort_dt = _aware_utc(ev.created_at) or datetime.min.replace(tzinfo=timezone.utc)
        matched.append((score, sort_d, sort_dt, ev))

    matched.sort(key=lambda item: (-item[0], -item[1].toordinal(), -item[2].timestamp(), -(item[3].id or 0)))

    facts: list[dict[str, Any]] = []
    citation_pairs: list[tuple[str | None, str | None]] = []
    for _, _, _, ev in matched[:limit]:
        off = verified_officials[ev.official_id]
        inst = insts.get(ev.institution_id) if ev.institution_id is not None else None
        date_str = ev.event_date.isoformat() if ev.event_date else "Date unrecorded"
        detail_parts = [f"{ev.kind.title()} ({ev.status})", date_str]
        if inst:
            detail_parts.append(inst.name)
        if ev.summary:
            detail_parts.append(ev.summary)
        if ev.status == "allegation":
            detail_parts.append("Reported allegation/proceeding — not adjudicated guilt.")
        facts.append(
            {
                "title": f"{ev.title} ({off.name})",
                "detail": " · ".join(detail_parts),
                "url": f"/officials/{off.slug}",
                "source_name": ev.source_name,
                "source_url": ev.source_url,
                "badge": "allegation" if ev.status == "allegation" else f"{ev.kind} · {ev.status}",
                "kind": ev.kind,
                "status": ev.status,
                "event_date": _iso_date(ev.event_date),
            }
        )
        citation_pairs.append((ev.source_name, ev.source_url))

    if facts:
        answer = f"Found {len(matched)} verified civic activity record(s); showing {len(facts)}."
    else:
        answer = f"No verified bills, rulings, tribunals, probes, or hearings matched '{q}'."

    return {
        "query": q,
        "intent": "civic_activities",
        "answer": answer,
        "facts": facts,
        "citations": _dedupe_citations(citation_pairs),
        "limitations": _ASK_LIMITATIONS_TEXT,
    }


_FINANCE_GENERIC_WORDS = frozenset(
    {
        "budget",
        "budgets",
        "budgeted",
        "procurement",
        "procurements",
        "contract",
        "contracts",
        "contracted",
        "project",
        "projects",
        "contractor",
        "contractors",
        "expenditure",
        "expenditures",
        "allocation",
        "allocations",
        "ngn",
        "naira",
        "public",
        "finance",
        "spending",
        "award",
        "awards",
    }
)

_ELECTION_GENERIC_WORDS = frozenset(
    {
        "election",
        "elections",
        "electoral",
        "vote",
        "votes",
        "constituency",
        "constituencies",
        "winner",
        "winners",
        "won",
        "turnout",
        "inec",
        "ballot",
        "ballots",
        "result",
        "results",
        "poll",
        "polls",
        "disputed",
    }
)


def _format_project_stage_amount(item: dict[str, Any]) -> str:
    currency = item.get("currency") or "NGN"
    amount_orig = float(item.get("amount_original") or 0.0)
    amount_ngn = item.get("amount_ngn_equivalent")
    if currency == "NGN":
        return f"NGN {amount_orig:,.2f}"
    if amount_ngn is not None:
        return f"{currency} {amount_orig:,.2f} (NGN {float(amount_ngn):,.2f})"
    return f"{currency} {amount_orig:,.2f}"


def _parse_project_aliases(raw: str | None) -> list[str]:
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except Exception:
        return []
    if not isinstance(parsed, list):
        return []
    return [str(x).strip() for x in parsed if isinstance(x, str) and x.strip()]


def _answer_public_finance(
    session: Session,
    q: str,
    ql: str,
    verified_officials: dict[int, Official],
    insts: dict[int, Institution],
    regions: dict[int, AdminRegion],
    limit: int,
) -> dict[str, Any]:
    matched_region_ids = _match_region_ids(ql, regions)
    region_tokens = {
        tok
        for rid in matched_region_ids
        if rid in regions
        for tok in _tokenize(regions[rid].name)
    }
    years = {int(y) for y in re.findall(r"\b(19\d{2}|20\d{2})\b", ql)}
    year_strs = {str(y) for y in years}

    specific_tokens = [
        tok
        for tok in _tokenize(q)
        if tok not in _FINANCE_GENERIC_WORDS and tok not in region_tokens and tok not in year_strs
    ]

    def _in_region(row_region_id: int | None, row_inst_id: int | None, haystack: str) -> bool:
        if not matched_region_ids:
            return True
        if row_region_id in matched_region_ids:
            return True
        inst = insts.get(row_inst_id) if row_inst_id is not None else None
        if row_region_id is None and inst is not None and inst.region_id in matched_region_ids:
            return True
        return any(
            re.search(rf"\b{re.escape(regions[rid].name.lower())}\b", haystack)
            for rid in matched_region_ids
            if rid in regions
        )

    scored: list[tuple[int, float, dict[str, Any], list[tuple[str | None, str | None]]]] = []

    for b in session.exec(select(BudgetAllocation)):
        if years and b.fiscal_year not in years:
            continue
        inst = insts.get(b.institution_id) if b.institution_id is not None else None
        reg = regions.get(b.region_id) if b.region_id is not None else None
        haystack = " ".join(
            [
                b.title,
                b.sector,
                b.budget_code or "",
                inst.name if inst else "",
                reg.name if reg else "",
            ]
        ).lower()
        if not _in_region(b.region_id, b.institution_id, haystack):
            continue
        if specific_tokens and not any(tok in haystack for tok in specific_tokens):
            continue
        score = sum(1 for tok in specific_tokens if tok in haystack) + (
            2 if "budget" in ql or "allocation" in ql or "expenditure" in ql else 0
        )
        detail_parts = [
            inst.name if inst else (reg.name if reg else "Public Budget"),
            f"Allocated: NGN {b.allocated_ngn:,.2f}",
        ]
        if b.released_ngn is not None:
            detail_parts.append(f"Released: NGN {b.released_ngn:,.2f}")
        if b.expended_ngn is not None:
            detail_parts.append(f"Expended: NGN {b.expended_ngn:,.2f}")
        detail_parts.append(f"Sector: {b.sector}")
        scored.append(
            (
                score,
                float(b.allocated_ngn or 0.0),
                {
                    "title": f"{b.title} (FY {b.fiscal_year})",
                    "detail": " · ".join(detail_parts),
                    "url": f"/institutions/{inst.slug}" if inst else "/finance",
                    "source_name": b.source_name,
                    "source_url": b.source_url,
                    "badge": f"Budget · FY {b.fiscal_year}",
                    "record_kind": "budget",
                },
                [(b.source_name, b.source_url)],
            )
        )

    for a in session.exec(select(ProcurementAward)):
        if years and (a.award_date is None or a.award_date.year not in years):
            continue
        inst = insts.get(a.institution_id) if a.institution_id is not None else None
        reg = regions.get(a.region_id) if a.region_id is not None else None
        approver = (
            verified_officials.get(a.approving_official_id)
            if a.approving_official_id is not None
            else None
        )
        haystack = " ".join(
            [
                a.title,
                a.contractor_name,
                a.contractor_rc_number or "",
                a.reference_code or "",
                inst.name if inst else "",
                reg.name if reg else "",
                approver.name if approver else "",
            ]
        ).lower()
        if not _in_region(a.region_id, a.institution_id, haystack):
            continue
        if specific_tokens and not any(tok in haystack for tok in specific_tokens):
            continue
        score = sum(1 for tok in specific_tokens if tok in haystack) + (
            2 if "procurement" in ql or "contract" in ql or "contractor" in ql else 0
        )
        detail_parts = [
            inst.name if inst else (reg.name if reg else "Public Procurement"),
            f"Award: NGN {a.amount_ngn:,.2f}",
        ]
        if a.contractor_rc_number:
            detail_parts.append(f"RC: {a.contractor_rc_number}")
        if a.award_date:
            detail_parts.append(f"Awarded: {a.award_date.isoformat()}")
        detail_parts.append(f"Method: {a.procurement_method.replace('_', ' ')}")
        scored.append(
            (
                score,
                float(a.amount_ngn or 0.0),
                {
                    "title": f"{a.title} — {a.contractor_name}",
                    "detail": " · ".join(detail_parts),
                    "url": f"/institutions/{inst.slug}" if inst else "/finance",
                    "source_name": a.source_name,
                    "source_url": a.source_url,
                    "badge": f"Procurement · {a.status}",
                    "record_kind": "procurement",
                },
                [(a.source_name, a.source_url)],
            )
        )

    verified_projects = list(
        session.exec(
            select(GovernmentProject).where(GovernmentProject.publication_status == "verified")
        )
    )
    verified_proj_ids = [p.id for p in verified_projects if p.id is not None]
    proj_official_links: dict[int, list[ProjectOfficialAttribution]] = defaultdict(list)
    proj_org_links: dict[int, list[ProjectOrganizationRole]] = defaultdict(list)
    if verified_proj_ids:
        for attr in session.exec(
            select(ProjectOfficialAttribution).where(
                ProjectOfficialAttribution.project_id.in_(verified_proj_ids)
            )
        ):
            proj_official_links[attr.project_id].append(attr)
        for org_role in session.exec(
            select(ProjectOrganizationRole).where(
                ProjectOrganizationRole.project_id.in_(verified_proj_ids)
            )
        ):
            proj_org_links[org_role.project_id].append(org_role)

    project_intent_boost_terms = (
        "project",
        "stalled",
        "abandoned",
        "mou",
        "memorandum",
        "agreement",
        "commitment",
        "fdi",
        "ppp",
        "highway",
        "bridge",
        "rail",
        "port",
        "dam",
        "hydro",
        "investment",
        "commissioned",
    )

    for p in verified_projects:
        proj_year = (
            p.fiscal_year
            or (p.announced_on.year if p.announced_on else None)
            or (p.signed_on.year if p.signed_on else None)
        )
        if years and proj_year not in years:
            continue
        inst = insts.get(p.institution_id) if p.institution_id is not None else None
        reg = regions.get(p.region_id) if p.region_id is not None else None
        overseer = (
            verified_officials.get(p.overseeing_official_id)
            if p.overseeing_official_id is not None
            else None
        )
        proj_citations: list[tuple[str | None, str | None]] = [(p.source_name, p.source_url)]

        linked_official_names: list[str] = []
        seen_officials: set[str] = set()
        if overseer is not None:
            linked_official_names.append(overseer.name)
            seen_officials.add(overseer.name.lower())
        for attr in proj_official_links.get(p.id or -1, []):
            off = verified_officials.get(attr.official_id)
            if off is not None and off.name.lower() not in seen_officials:
                linked_official_names.append(off.name)
                seen_officials.add(off.name.lower())
            proj_citations.append((attr.source_name, attr.source_url))

        linked_org_names: list[str] = []
        seen_orgs: set[str] = set()
        if inst is not None:
            linked_org_names.append(inst.name)
            seen_orgs.add(inst.name.lower())
        for org_role in proj_org_links.get(p.id or -1, []):
            linked_inst = insts.get(org_role.institution_id)
            if linked_inst is not None and linked_inst.name.lower() not in seen_orgs:
                linked_org_names.append(linked_inst.name)
                seen_orgs.add(linked_inst.name.lower())
            proj_citations.append((org_role.source_name, org_role.source_url))

        kind_synonym_bits: list[str] = []
        if p.commitment_kind == "mou" or p.status in ("mou_signed", "mou_expired"):
            kind_synonym_bits.append("mou memorandum agreement")
        if p.commitment_kind == "bilateral_agreement":
            kind_synonym_bits.append("bilateral agreement")
        if p.commitment_kind == "fdi_commitment":
            kind_synonym_bits.append("fdi foreign direct investment commitment")
        if p.commitment_kind == "ppp":
            kind_synonym_bits.append("ppp public private partnership")

        aliases = _parse_project_aliases(p.aliases_json)
        haystack = " ".join(
            [
                p.canonical_uid or "",
                p.title,
                *aliases,
                p.commitment_kind,
                p.commitment_kind.replace("_", " "),
                p.sector,
                p.sector.replace("_", " "),
                p.status,
                p.status.replace("_", " "),
                *kind_synonym_bits,
                p.location_text or "",
                p.administration_label or "",
                p.contractor_name or "",
                p.summary or "",
                p.deliverables or "",
                p.financing_structure or "",
                reg.name if reg else "",
                *linked_official_names,
                *linked_org_names,
            ]
        ).lower()
        if not _in_region(p.region_id, p.institution_id, haystack):
            continue
        if specific_tokens and not any(tok in haystack for tok in specific_tokens):
            continue

        score = sum(1 for tok in specific_tokens if tok in haystack) + (
            2 if any(term in ql for term in project_intent_boost_terms) else 0
        )

        breakdown = (
            project_financial_breakdown(session, p.id)
            if p.id is not None
            else {"current_by_stage": {}, "revisions": [], "currency_totals_ngn": {}}
        )
        current_by_stage = breakdown["current_by_stage"]
        announced_item = current_by_stage.get("announced_investment")
        pledged_item = current_by_stage.get("financing_pledged")
        estimated_item = current_by_stage.get("estimated_cost")
        revised_item = current_by_stage.get("revised_cost")
        contract_item = current_by_stage.get("contract_award")
        secured_item = current_by_stage.get("financing_secured")
        disbursed_item = current_by_stage.get("released_disbursed")

        for item in current_by_stage.values():
            if item is not None:
                proj_citations.append((item.get("source_name"), item.get("source_url")))

        detail_parts = [
            p.canonical_uid or "Project",
            f"Kind: {p.commitment_kind.replace('_', ' ')}",
            f"Status: {p.status.replace('_', ' ')}",
            inst.name if inst else (reg.name if reg else "Public Project"),
        ]
        if announced_item:
            detail_parts.append(
                f"Announced (non-binding): {_format_project_stage_amount(announced_item)}"
            )
        if pledged_item:
            detail_parts.append(f"Pledged: {_format_project_stage_amount(pledged_item)}")
        if estimated_item:
            detail_parts.append(f"Estimated cost: {_format_project_stage_amount(estimated_item)}")
        if revised_item:
            detail_parts.append(f"Revised cost: {_format_project_stage_amount(revised_item)}")
        if contract_item:
            detail_parts.append(f"Contract award: {_format_project_stage_amount(contract_item)}")
        if secured_item:
            detail_parts.append(
                f"Secured financing: {_format_project_stage_amount(secured_item)}"
            )
        if disbursed_item:
            detail_parts.append(f"Disbursed: {_format_project_stage_amount(disbursed_item)}")
        if not any(
            (announced_item, pledged_item, estimated_item, revised_item, contract_item, secured_item, disbursed_item)
        ):
            detail_parts.append(f"Budgeted: NGN {p.budgeted_ngn:,.2f}")
            if p.disbursed_ngn is not None:
                detail_parts.append(f"Disbursed: NGN {p.disbursed_ngn:,.2f}")

        detail_parts.append(f"Completion: {p.completion_pct}%")
        if p.contractor_name:
            detail_parts.append(f"Contractor: {p.contractor_name}")
        if linked_official_names:
            detail_parts.append(f"Officials: {', '.join(linked_official_names[:4])}")
        if linked_org_names:
            detail_parts.append(f"Organizations: {', '.join(linked_org_names[:4])}")

        financial_highlights = {
            "announced_ngn": (
                announced_item.get("amount_ngn_equivalent") if announced_item else None
            ),
            "pledged_ngn": pledged_item.get("amount_ngn_equivalent") if pledged_item else None,
            "estimated_cost_ngn": (
                estimated_item.get("amount_ngn_equivalent")
                if estimated_item
                else (float(p.budgeted_ngn) if p.budgeted_ngn else None)
            ),
            "revised_cost_ngn": (
                revised_item.get("amount_ngn_equivalent") if revised_item else None
            ),
            "contract_award_ngn": (
                contract_item.get("amount_ngn_equivalent") if contract_item else None
            ),
            "secured_ngn": secured_item.get("amount_ngn_equivalent") if secured_item else None,
            "released_disbursed_ngn": (
                disbursed_item.get("amount_ngn_equivalent")
                if disbursed_item
                else p.disbursed_ngn
            ),
            "current_stages": {
                stage: {
                    "amount_original": item["amount_original"],
                    "currency": item["currency"],
                    "amount_ngn_equivalent": item["amount_ngn_equivalent"],
                    "verification_status": item["verification_status"],
                    "source_name": item["source_name"],
                    "source_url": item["source_url"],
                }
                for stage, item in current_by_stage.items()
                if item is not None
            },
        }
        stage_amounts = [
            float(item["amount_ngn_equivalent"])
            for item in current_by_stage.values()
            if item is not None and item.get("amount_ngn_equivalent") is not None
        ]
        sort_value = max([float(p.budgeted_ngn or 0.0), *stage_amounts])

        scored.append(
            (
                score,
                sort_value,
                {
                    "title": p.title,
                    "canonical_uid": p.canonical_uid,
                    "commitment_kind": p.commitment_kind,
                    "status": p.status,
                    "detail": " · ".join(detail_parts),
                    "financial_highlights": financial_highlights,
                    "linked_officials": linked_official_names,
                    "linked_organizations": linked_org_names,
                    "url": f"/institutions/{inst.slug}" if inst else "/finance",
                    "source_name": p.source_name,
                    "source_url": p.source_url,
                    "badge": f"Project · {p.status}",
                    "record_kind": "project",
                },
                proj_citations,
            )
        )

    scored.sort(key=lambda item: (-item[0], -item[1], item[2]["title"].lower()))
    top = scored[:limit]
    facts = [item[2] for item in top]
    citations = _dedupe_citations(pair for item in top for pair in item[3])

    if facts:
        answer = (
            f"Found {len(scored)} public finance, procurement, or project record(s) matching '{q}'; "
            f"showing {len(facts)}."
        )
    else:
        answer = f"No verified public budget, procurement, or project records matched '{q}'."

    return {
        "query": q,
        "intent": "public_finance",
        "answer": answer,
        "facts": facts,
        "citations": citations,
        "limitations": _ASK_LIMITATIONS_TEXT,
    }


def _answer_electoral_history(
    session: Session,
    q: str,
    ql: str,
    verified_officials: dict[int, Official],
    insts: dict[int, Institution],
    regions: dict[int, AdminRegion],
    seats: list[OfficeSeat],
    limit: int,
) -> dict[str, Any]:
    matched_region_ids = _match_region_ids(ql, regions)
    region_tokens = {
        tok
        for rid in matched_region_ids
        if rid in regions
        for tok in _tokenize(regions[rid].name)
    }
    years = {int(y) for y in re.findall(r"\b(19\d{2}|20\d{2})\b", ql)}
    year_strs = {str(y) for y in years}

    requested_kinds: set[str] = set()
    kind_hints: tuple[tuple[str, str], ...] = (
        ("presidential", "presidential"),
        ("gubernatorial", "gubernatorial"),
        ("governor", "gubernatorial"),
        ("senatorial", "senatorial"),
        ("senate", "senatorial"),
        ("house of reps", "house_of_reps"),
        ("house of representatives", "house_of_reps"),
        ("state assembly", "state_assembly"),
        ("chairmanship", "lga_chairmanship"),
        ("lga", "lga_chairmanship"),
        ("bye-election", "bye_election"),
        ("bye election", "bye_election"),
    )
    hint_tokens: set[str] = set()
    for phrase, kind in kind_hints:
        if phrase in ql:
            requested_kinds.add(kind)
            hint_tokens.update(_tokenize(phrase))

    specific_tokens = [
        tok
        for tok in _tokenize(q)
        if tok not in _ELECTION_GENERIC_WORDS
        and tok not in region_tokens
        and tok not in year_strs
        and tok not in hint_tokens
    ]
    wants_disputed = "disputed" in ql
    seats_by_id = {s.id: s for s in seats if s.id is not None}

    scored: list[tuple[int, int, int, int, dict[str, Any], tuple[str | None, str | None]]] = []
    for row in session.exec(select(ElectionResult)):
        if years and row.election_year not in years:
            continue
        if requested_kinds and row.election_kind not in requested_kinds:
            continue
        if wants_disputed and not row.disputed:
            continue

        reg = regions.get(row.region_id) if row.region_id is not None else None
        seat = seats_by_id.get(row.seat_id) if row.seat_id is not None else None
        seat_inst = insts.get(seat.institution_id) if seat is not None else None

        if matched_region_ids:
            in_region = row.region_id in matched_region_ids
            if not in_region and seat is not None:
                in_region = seat.region_id in matched_region_ids or (
                    seat.region_id is None
                    and seat_inst is not None
                    and seat_inst.region_id in matched_region_ids
                )
            if not in_region:
                const_l = row.constituency.lower()
                in_region = any(
                    re.search(rf"\b{re.escape(regions[rid].name.lower())}\b", const_l)
                    for rid in matched_region_ids
                    if rid in regions
                )
            if not in_region:
                continue

        haystack = " ".join(
            [
                row.constituency,
                row.candidate_name,
                row.party_slug,
                row.election_kind,
                reg.name if reg else "",
                seat.title if seat else "",
            ]
        ).lower()
        if specific_tokens and not any(tok in haystack for tok in specific_tokens):
            continue

        score = sum(1 for tok in specific_tokens if tok in haystack)
        official = (
            verified_officials.get(row.official_id)
            if row.official_id is not None
            else None
        )
        url = (
            f"/officials/{official.slug}"
            if official is not None
            else (f"/seats?seat={seat.slug}" if seat is not None else "/elections")
        )
        detail_parts = [
            row.election_kind.replace("_", " ").title(),
            f"Votes: {row.votes:,}",
        ]
        if row.vote_share_pct is not None:
            detail_parts.append(f"Share: {row.vote_share_pct:.1f}%")
        if row.turnout_pct is not None:
            detail_parts.append(f"Turnout: {row.turnout_pct:.1f}%")
        if row.is_winner:
            detail_parts.append("Winner")
        if row.disputed:
            detail_parts.append("Disputed")

        badge = (
            "Winner · Disputed"
            if (row.is_winner and row.disputed)
            else ("Winner" if row.is_winner else ("Disputed" if row.disputed else row.election_kind))
        )

        scored.append(
            (
                score,
                row.election_year,
                1 if row.is_winner else 0,
                int(row.votes),
                {
                    "title": f"{row.candidate_name} ({row.party_slug.upper()}) — {row.constituency} ({row.election_year})",
                    "detail": " · ".join(detail_parts),
                    "url": url,
                    "source_name": row.source_name,
                    "source_url": row.source_url,
                    "badge": badge,
                    "election_year": row.election_year,
                    "election_kind": row.election_kind,
                    "party_slug": row.party_slug,
                    "is_winner": row.is_winner,
                    "disputed": row.disputed,
                },
                (row.source_name, row.source_url),
            )
        )

    scored.sort(key=lambda item: (-item[0], -item[1], -item[2], -item[3], item[4]["title"].lower()))
    top = scored[:limit]
    facts = [item[4] for item in top]
    citations = _dedupe_citations([item[5] for item in top])

    if facts:
        answer = (
            f"Found {len(scored)} recorded election result(s) matching '{q}'; "
            f"showing {len(facts)}."
        )
    else:
        answer = f"No election results in Gov Insights matched '{q}'."

    return {
        "query": q,
        "intent": "electoral_history",
        "answer": answer,
        "facts": facts,
        "citations": citations,
        "limitations": _ASK_LIMITATIONS_TEXT,
    }


def _maybe_attach_semantic_matches(
    session: Session,
    result: dict[str, Any],
    *,
    query_vector: Sequence[float] | None,
    embedding_model: str | None,
    limit: int,
) -> dict[str, Any]:
    if query_vector is None or not embedding_model:
        return result
    cleaned_model = embedding_model.strip()
    if not cleaned_model or not query_vector:
        return result
    has_embeddings = (
        session.exec(
            select(TextEmbedding.id)
            .where(TextEmbedding.model == cleaned_model)
            .limit(1)
        ).first()
        is not None
    )
    if not has_embeddings:
        return result
    try:
        matches = semantic_search(
            session,
            query_vector,
            model=cleaned_model,
            top_k=limit,
        )
    except ValueError:
        return result
    result["semantic_matches"] = matches
    return result


def ask_gov_insights(
    session: Session,
    query: str,
    *,
    limit: int = 8,
    query_vector: Sequence[float] | None = None,
    embedding_model: str | None = None,
) -> dict[str, Any]:
    """Answer civic questions deterministically using verified, source-attributed DB records only."""
    q = (query or "").strip()
    if not q:
        return {
            "query": "",
            "intent": "empty",
            "answer": (
                "Enter a question about Nigerian public officeholders, succession timelines, "
                "cross-institution careers, 774 LGAs, or verified bills and rulings."
            ),
            "facts": [],
            "citations": [],
            "sample_queries": list(SAMPLE_ASK_QUERIES),
            "limitations": _ASK_LIMITATIONS_TEXT,
        }

    safe_limit = max(1, int(limit))
    ql = q.lower()
    intent, facets = _classify_intent(ql)

    verified_officials = _verified_officials_map(session)
    insts = {i.id: i for i in session.exec(select(Institution)) if i.id is not None}
    regions = {r.id: r for r in session.exec(select(AdminRegion)) if r.id is not None}
    seats = list(session.exec(select(OfficeSeat)))
    positions = (
        list(session.exec(select(Position).where(Position.official_id.in_(list(verified_officials)))))
        if verified_officials
        else []
    )
    positions_by_official: dict[int, list[Position]] = defaultdict(list)
    for pos in positions:
        positions_by_official[pos.official_id].append(pos)

    if intent == "cross_institution_overlap":
        result = _answer_cross_institution(
            q, ql, facets, verified_officials, positions_by_official, insts, regions, safe_limit
        )
    elif intent == "lga_and_seats":
        result = _answer_lga_and_seats(
            session, q, ql, verified_officials, positions, insts, regions, seats, safe_limit
        )
    else:
        activities = (
            list(session.exec(select(ActivityEvent).where(ActivityEvent.official_id.in_(list(verified_officials)))))
            if verified_officials
            else []
        )

        if intent == "civic_activities":
            result = _answer_civic_activities(q, ql, verified_officials, insts, activities, safe_limit)
        elif intent == "public_finance":
            result = _answer_public_finance(
                session, q, ql, verified_officials, insts, regions, safe_limit
            )
        elif intent == "electoral_history":
            result = _answer_electoral_history(
                session, q, ql, verified_officials, insts, regions, seats, safe_limit
            )
        elif intent == "officeholder_timeline":
            result = _answer_officeholder_timeline(
                q, ql, verified_officials, positions, positions_by_official, insts, regions, seats, activities, safe_limit
            )
        else:
            verified_projects = list(
                session.exec(
                    select(GovernmentProject).where(GovernmentProject.publication_status == "verified")
                )
            )
            verified_decisions = list(
                session.exec(
                    select(GovernmentDecision).where(GovernmentDecision.publication_status == "verified")
                )
            )
            verified_policies = list(
                session.exec(
                    select(PolicyRegulation).where(PolicyRegulation.publication_status == "verified")
                )
            )
            facts, citation_pairs = _general_lookup_facts(
                q,
                ql,
                verified_officials,
                positions_by_official,
                insts,
                seats,
                activities,
                safe_limit,
                projects=verified_projects,
                decisions=verified_decisions,
                policies=verified_policies,
            )
            answer = (
                f"Found {len(facts)} verified record(s) matching '{q}'."
                if facts
                else f"No verified records in Gov Insights matched '{q}'."
            )
            result = {
                "query": q,
                "intent": "general_lookup",
                "answer": answer,
                "facts": facts,
                "citations": _dedupe_citations(citation_pairs),
                "limitations": _ASK_LIMITATIONS_TEXT,
            }

    return _maybe_attach_semantic_matches(
        session,
        result,
        query_vector=query_vector,
        embedding_model=embedding_model,
        limit=safe_limit,
    )
