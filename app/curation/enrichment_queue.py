"""Persistent enrichment queue discovery and processing for officials and seats."""
from __future__ import annotations

import inspect
import logging
import re
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlmodel import Session, select

from app.curation.wikidata_officials import (
    WIKIDATA_API_ENDPOINT,
    collect_referenced_qids,
    parse_wikidata_entity,
    resolve_qids,
    upsert_wikidata_official,
)
from app.curation.wikipedia_bio import (
    _clean_wikitext_fragment,
    _extract_infobox_fields,
    enrich_official_from_wikipedia,
)
from app.media.portraits import MAX_PORTRAIT_BYTES, cache_official_portrait
from app.models import (
    EnrichmentTask,
    GovernmentProject,
    Institution,
    OfficeSeat,
    Official,
    Position,
    PositionEvidence,
    utcnow,
)

log = logging.getLogger("curation.enrichment_queue")

_FEDERAL_INSTITUTION_KINDS = frozenset({"ministry", "presidency", "court", "judiciary", "legislature", "agency"})
_LGA_INSTITUTION_KINDS = frozenset({"local_government", "lga_council"})
_LGA_BRANCHES = frozenset({"local", "local_government"})
_FEDERAL_BRANCHES = frozenset({"judicial", "legislative"})
_STALE_CONFIRMATION_DAYS = 90
_HEADING_SPLIT_RE = re.compile(r"\n\s*==.+?==\s*\n")


def _ensure_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _append_log(existing: str, entry: str) -> str:
    clean_entry = entry.strip()
    if not clean_entry:
        return existing
    if not existing:
        return clean_entry[:2000]
    combined = f"{existing.rstrip()}\n{clean_entry}"
    return combined[-2000:]


def _score_role_priority(branch: str | None, inst_kind: str | None, title: str | None) -> int:
    branch_low = (branch or "").strip().lower()
    kind_low = (inst_kind or "").strip().lower()
    title_low = (title or "").strip().lower()

    if branch_low in _LGA_BRANCHES or kind_low in _LGA_INSTITUTION_KINDS:
        return 60
    if kind_low in _FEDERAL_INSTITUTION_KINDS or branch_low in _FEDERAL_BRANCHES:
        return 90
    if kind_low == "state_government" or any(
        kw in title_low for kw in ("governor", "deputy governor", "commissioner")
    ):
        return 80
    return 50


def _priority_for_seat(session: Session, seat: OfficeSeat) -> int:
    inst = session.get(Institution, seat.institution_id) if seat.institution_id is not None else None
    return _score_role_priority(seat.branch, inst.kind if inst else None, seat.title)


def _priority_for_official(session: Session, official_id: int) -> int:
    positions = list(session.exec(select(Position).where(Position.official_id == official_id)))
    if not positions:
        return 50

    current = [p for p in positions if p.ended_on is None and p.temporal_status == "current"]
    candidates = current or positions

    inst_ids = {p.institution_id for p in candidates if p.institution_id is not None}
    insts = (
        {i.id: i for i in session.exec(select(Institution).where(Institution.id.in_(list(inst_ids))))}
        if inst_ids
        else {}
    )
    seat_ids = {p.seat_id for p in candidates if p.seat_id is not None}
    seats = (
        {s.id: s for s in session.exec(select(OfficeSeat).where(OfficeSeat.id.in_(list(seat_ids))))}
        if seat_ids
        else {}
    )

    best = 50
    for pos in candidates:
        seat = seats.get(pos.seat_id) if pos.seat_id is not None else None
        inst = insts.get(pos.institution_id)
        if seat is not None:
            score = _score_role_priority(seat.branch, inst.kind if inst else None, seat.title)
        else:
            score = _score_role_priority(pos.branch, inst.kind if inst else None, pos.title)
        if score > best:
            best = score
    return best


def _wrap_portrait_fetcher(
    portrait_fetcher: Callable[..., bytes | None],
) -> tuple[Callable[[str, int], bytes | None], list[BaseException]]:
    """Wrap portrait_fetcher to preserve original exceptions swallowed by cache_official_portrait."""
    accepts_two_args = False
    try:
        pos_params = [
            p
            for p in inspect.signature(portrait_fetcher).parameters.values()
            if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]
        accepts_two_args = len(pos_params) >= 2
    except (TypeError, ValueError):
        accepts_two_args = False

    captured: list[BaseException] = []

    def _capturing_fetcher(url: str, max_bytes: int = MAX_PORTRAIT_BYTES) -> bytes | None:
        try:
            if accepts_two_args:
                return portrait_fetcher(url, max_bytes)
            return portrait_fetcher(url)
        except BaseException as exc:
            captured.append(exc)
            raise

    return _capturing_fetcher, captured


def _extract_lead_summary(wikitext: str, *, max_chars: int = 500) -> str | None:
    if not wikitext:
        return None
    _, prose = _extract_infobox_fields(wikitext)
    cleaned = _clean_wikitext_fragment(prose)
    lead_block = _HEADING_SPLIT_RE.split(cleaned, maxsplit=1)[0]
    lead = re.sub(r"\s+", " ", lead_block).strip()
    if not lead:
        return None
    if len(lead) <= max_chars:
        return lead
    return lead[: max_chars - 3].rstrip() + "..."


def _fetch_wikidata_entity(wikidata_client: Any, qid: str) -> tuple[dict[str, Any] | None, dict[str, str]]:
    if callable(wikidata_client):
        entity = wikidata_client(qid)
        if not isinstance(entity, dict) or entity.get("missing") is not None:
            return None, {}
        return entity, {}

    resp = wikidata_client.get(
        WIKIDATA_API_ENDPOINT,
        params={
            "action": "wbgetentities",
            "ids": qid,
            "props": "labels|claims|sitelinks",
            "languages": "en",
            "format": "json",
        },
    )
    resp.raise_for_status()
    entities = resp.json().get("entities") or {}
    entity = entities.get(qid)
    if not isinstance(entity, dict) or entity.get("missing") is not None:
        return None, {}

    ref_qids = collect_referenced_qids([entity])
    label_map = resolve_qids(ref_qids, client=wikidata_client) if ref_qids else {}
    return entity, label_map


def _has_fresh_official_confirmation(session: Session, official_id: int, cutoff: datetime) -> bool:
    current_positions = list(
        session.exec(
            select(Position).where(
                Position.official_id == official_id,
                Position.ended_on.is_(None),  # type: ignore[union-attr]
                Position.temporal_status == "current",
            )
        )
    )
    if not current_positions:
        return False

    pos_ids = [p.id for p in current_positions if p.id is not None]
    corroborated_ids: set[int] = set()
    if pos_ids:
        for ev in session.exec(
            select(PositionEvidence).where(
                PositionEvidence.position_id.in_(pos_ids),
                PositionEvidence.stance == "corroborates_current",
            )
        ):
            ev_ts = _ensure_utc(ev.retrieved_at) or _ensure_utc(ev.published_at)
            if ev_ts is not None and ev_ts >= cutoff:
                corroborated_ids.add(ev.position_id)

    for pos in current_positions:
        confirmed_at = _ensure_utc(pos.last_confirmed_at)
        if confirmed_at is not None and confirmed_at >= cutoff:
            continue
        if pos.id is not None and pos.id in corroborated_ids:
            continue
        return False
    return True


def _has_fresh_seat_confirmation(session: Session, seat: OfficeSeat, cutoff: datetime) -> bool:
    if seat.occupancy_status not in ("incumbent_unknown", "awaiting_verification"):
        return True
    verified_at = _ensure_utc(seat.last_verified_at)
    if verified_at is not None and verified_at >= cutoff:
        return True
    if seat.id is None:
        return False

    seat_pos_ids = [
        p.id
        for p in session.exec(
            select(Position).where(
                Position.seat_id == seat.id,
                Position.ended_on.is_(None),  # type: ignore[union-attr]
                Position.temporal_status == "current",
            )
        )
        if p.id is not None
    ]
    if not seat_pos_ids:
        return False

    for ev in session.exec(
        select(PositionEvidence).where(
            PositionEvidence.position_id.in_(seat_pos_ids),
            PositionEvidence.stance == "corroborates_current",
        )
    ):
        ev_ts = _ensure_utc(ev.retrieved_at) or _ensure_utc(ev.published_at)
        if ev_ts is not None and ev_ts >= cutoff:
            return True
    return False


def discover_enrichment_gaps(
    session: Session,
    *,
    limit: int = 100,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Scan officials and seats for missing/stale data and enqueue persistent EnrichmentTask rows."""
    ref_now = _ensure_utc(now) or utcnow()
    stale_cutoff = ref_now - timedelta(days=_STALE_CONFIRMATION_DAYS)

    if limit <= 0:
        return {"created": 0, "skipped_existing": 0, "by_kind": {}}

    active_tasks = list(
        session.exec(
            select(EnrichmentTask).where(EnrichmentTask.status.in_(["pending", "in_progress"]))
        )
    )
    active_official_keys: set[tuple[int, str]] = {
        (t.official_id, t.task_kind)
        for t in active_tasks
        if t.official_id is not None
    }
    active_seat_keys: set[tuple[int, str]] = {
        (t.seat_id, t.task_kind)
        for t in active_tasks
        if t.seat_id is not None
    }

    created = 0
    skipped_existing = 0
    by_kind: dict[str, int] = {}

    def _enqueue(
        *,
        target_kind: str,
        task_kind: str,
        priority: int,
        official_id: int | None = None,
        seat_id: int | None = None,
    ) -> bool:
        nonlocal created, skipped_existing
        if created >= limit:
            return False
        if official_id is not None:
            key = (official_id, task_kind)
            if key in active_official_keys:
                skipped_existing += 1
                return False
            active_official_keys.add(key)
        elif seat_id is not None:
            key = (seat_id, task_kind)
            if key in active_seat_keys:
                skipped_existing += 1
                return False
            active_seat_keys.add(key)

        session.add(
            EnrichmentTask(
                target_kind=target_kind,
                official_id=official_id,
                seat_id=seat_id,
                task_kind=task_kind,
                status="pending",
                priority=priority,
                created_at=ref_now,
                updated_at=ref_now,
            )
        )
        created += 1
        by_kind[task_kind] = by_kind.get(task_kind, 0) + 1
        return True

    officials = list(
        session.exec(
            select(Official)
            .where(
                Official.active == True,  # noqa: E712
                Official.publication_status == "verified",
            )
            .order_by(Official.id)
        )
    )

    for official in officials:
        if created >= limit:
            break
        if official.id is None:
            continue

        priority = _priority_for_official(session, official.id)

        if not official.summary or not official.wikipedia_title:
            _enqueue(
                target_kind="official",
                official_id=official.id,
                task_kind="wikipedia_bio",
                priority=priority,
            )
        if created >= limit:
            break

        if official.portrait_url and not official.portrait_path:
            _enqueue(
                target_kind="official",
                official_id=official.id,
                task_kind="portrait_cache",
                priority=priority,
            )
        if created >= limit:
            break

        if not official.wikidata_qid:
            _enqueue(
                target_kind="official",
                official_id=official.id,
                task_kind="wikidata_sync",
                priority=priority,
            )
        if created >= limit:
            break

        current_positions = list(
            session.exec(
                select(Position).where(
                    Position.official_id == official.id,
                    Position.ended_on.is_(None),  # type: ignore[union-attr]
                    Position.temporal_status == "current",
                )
            )
        )
        needs_verification = False
        for pos in current_positions:
            confirmed_at = _ensure_utc(pos.last_confirmed_at)
            if confirmed_at is None or confirmed_at < stale_cutoff:
                needs_verification = True
                break
        if needs_verification:
            _enqueue(
                target_kind="official",
                official_id=official.id,
                task_kind="source_verification",
                priority=priority,
            )

    if created < limit:
        seats = list(
            session.exec(
                select(OfficeSeat)
                .where(OfficeSeat.occupancy_status.in_(["incumbent_unknown", "awaiting_verification"]))
                .order_by(OfficeSeat.id)
            )
        )
        for seat in seats:
            if created >= limit:
                break
            if seat.id is None:
                continue
            priority = _priority_for_seat(session, seat)
            _enqueue(
                target_kind="seat",
                seat_id=seat.id,
                task_kind="source_verification",
                priority=priority,
            )

    session.commit()
    return {
        "created": created,
        "skipped_existing": skipped_existing,
        "by_kind": by_kind,
    }


def process_enrichment_queue(
    session: Session,
    *,
    limit: int = 10,
    now: datetime | None = None,
    wikipedia_fetcher: Callable[[Official], tuple[str, str] | None] | None = None,
    portrait_fetcher: Callable[..., bytes | None] | None = None,
    wikidata_client: Any = None,
    source_verifier: Callable[[Session, EnrichmentTask], tuple[bool, str]] | None = None,
) -> dict[str, Any]:
    """Pop highest-priority eligible EnrichmentTask rows and execute them with exponential backoff."""
    ref_now = _ensure_utc(now) or utcnow()
    stale_cutoff = ref_now - timedelta(days=_STALE_CONFIRMATION_DAYS)

    if limit <= 0:
        return {"processed": 0, "completed": 0, "retried": 0, "failed": 0, "skipped": 0}

    pending_rows = list(
        session.exec(
            select(EnrichmentTask)
            .where(EnrichmentTask.status == "pending")
            .order_by(EnrichmentTask.priority.desc(), EnrichmentTask.created_at.asc())  # type: ignore[union-attr]
        )
    )
    due_tasks: list[EnrichmentTask] = []
    for row in pending_rows:
        next_at = _ensure_utc(row.next_attempt_at)
        if next_at is None or next_at <= ref_now:
            due_tasks.append(row)
            if len(due_tasks) >= limit:
                break

    processed = 0
    completed = 0
    retried = 0
    failed = 0
    skipped = 0

    for task in due_tasks:
        processed += 1
        task.status = "in_progress"
        task.attempts += 1
        task.last_attempted_at = ref_now
        task.updated_at = ref_now
        session.add(task)
        session.flush()

        task_id = task.id
        attempts_snapshot = task.attempts
        max_attempts_snapshot = task.max_attempts
        existing_log = task.decision_log

        try:
            outcome_status = "completed"
            note = ""

            if task.task_kind == "wikipedia_bio":
                official = session.get(Official, task.official_id) if task.official_id is not None else None
                if official is None:
                    outcome_status = "skipped"
                    note = "Official not found"
                elif wikipedia_fetcher is None:
                    outcome_status = "skipped"
                    note = "No wikipedia_fetcher provided (offline mode)"
                else:
                    res = wikipedia_fetcher(official)
                    if res is None:
                        outcome_status = "skipped"
                        note = "No Wikipedia page found"
                    else:
                        wikitext, page_url = res
                        bio_result = enrich_official_from_wikipedia(
                            session,
                            official,
                            wikitext=wikitext,
                            page_url=page_url,
                        )
                        summary_updated = False
                        if not official.summary:
                            lead_summary = _extract_lead_summary(wikitext)
                            if lead_summary:
                                official.summary = lead_summary
                                official.updated_at = ref_now
                                session.add(official)
                                summary_updated = True
                        note = (
                            f"Enriched from Wikipedia ({page_url}): "
                            f"fields={bio_result.get('updated_fields')}, "
                            f"edu={bio_result.get('education_added')}, "
                            f"party={bio_result.get('party_memberships_added')}, "
                            f"summary={summary_updated}"
                        )

            elif task.task_kind == "portrait_cache":
                official = session.get(Official, task.official_id) if task.official_id is not None else None
                if official is None:
                    outcome_status = "skipped"
                    note = "Official not found"
                elif not (official.portrait_url or "").strip():
                    outcome_status = "skipped"
                    note = "No portrait_url on official"
                else:
                    captured: list[BaseException] = []
                    wrapped_fetcher: Callable[[str, int], bytes | None] | None = None
                    if portrait_fetcher is not None:
                        wrapped_fetcher, captured = _wrap_portrait_fetcher(portrait_fetcher)

                    cached_path = cache_official_portrait(session, official, fetcher=wrapped_fetcher)
                    if cached_path:
                        note = f"Cached portrait at {cached_path}"
                    elif captured:
                        raise captured[0]
                    else:
                        raise RuntimeError("Portrait fetch or image validation returned None")

            elif task.task_kind == "wikidata_sync":
                official = session.get(Official, task.official_id) if task.official_id is not None else None
                if official is None:
                    outcome_status = "skipped"
                    note = "Official not found"
                elif wikidata_client is None or not (official.wikidata_qid or "").strip():
                    outcome_status = "skipped"
                    note = "No QID or live client provided"
                else:
                    qid = official.wikidata_qid.strip()
                    entity, label_map = _fetch_wikidata_entity(wikidata_client, qid)
                    if entity is None:
                        outcome_status = "skipped"
                        note = f"Wikidata entity {qid} not found"
                    else:
                        parsed = parse_wikidata_entity(entity, label_map=label_map)
                        upsert_wikidata_official(session, parsed)
                        note = f"Synced Wikidata entity {qid} ({len(parsed.get('positions') or [])} positions)"

            elif task.task_kind == "source_verification":
                if source_verifier is not None:
                    ok, verifier_note = source_verifier(session, task)
                    if ok:
                        note = verifier_note or "Verified via source_verifier callback"
                    else:
                        raise RuntimeError(verifier_note or "Source verification returned False")
                else:
                    fresh = False
                    if task.target_kind == "official" and task.official_id is not None:
                        fresh = _has_fresh_official_confirmation(session, task.official_id, stale_cutoff)
                    elif task.target_kind == "seat" and task.seat_id is not None:
                        seat = session.get(OfficeSeat, task.seat_id)
                        fresh = _has_fresh_seat_confirmation(session, seat, stale_cutoff) if seat else False

                    if fresh:
                        note = "Verified via existing fresh confirmation/PositionEvidence"
                    else:
                        outcome_status = "skipped"
                        note = "Requires authoritative verifier callback"

            elif task.task_kind in ("project_followup", "project_backfill"):
                project = (
                    session.get(GovernmentProject, task.project_id)
                    if task.project_id is not None
                    else None
                )
                if project is None:
                    outcome_status = "skipped"
                    note = "Project not found"
                else:
                    import app.projects.monitor as project_monitor

                    batch_fn = project_monitor.run_project_followup_batch
                    kwargs: dict[str, Any] = {"limit": 1, "now": ref_now}
                    try:
                        if "project_id" in inspect.signature(batch_fn).parameters:
                            kwargs["project_id"] = project.id
                    except (TypeError, ValueError):
                        pass
                    batch_res = batch_fn(session, **kwargs)
                    monitored_count = int((batch_res or {}).get("monitored", 0))
                    if monitored_count > 0:
                        outcome_status = "completed"
                        note = (
                            f"Project {project.id} monitored ({task.task_kind}): "
                            f"new_evidence={batch_res.get('new_evidence', 0)}, "
                            f"material_changes={batch_res.get('material_changes', 0)}, "
                            f"no_new_evidence={batch_res.get('no_new_evidence', 0)}, "
                            f"conflicts={batch_res.get('conflicts', 0)}"
                        )
                    else:
                        outcome_status = "skipped"
                        note = f"Project {project.id} skipped or ineligible for followup"

            else:
                outcome_status = "skipped"
                note = f"Unknown task_kind: {task.task_kind}"

            task.status = outcome_status
            task.updated_at = ref_now
            task.next_attempt_at = None
            task.last_error = None
            if outcome_status == "completed":
                task.completed_at = ref_now
                completed += 1
            else:
                skipped += 1
            task.decision_log = _append_log(task.decision_log, f"[{outcome_status}] {note}")
            session.add(task)
            session.commit()

        except Exception as exc:  # noqa: BLE001
            session.rollback()
            err_msg = f"{type(exc).__name__}: {exc}"[:400]
            persisted = session.get(EnrichmentTask, task_id) if task_id is not None else task
            if persisted is None:
                persisted = task
            persisted.attempts = attempts_snapshot
            persisted.last_attempted_at = ref_now
            persisted.last_error = err_msg
            persisted.updated_at = ref_now

            if attempts_snapshot >= max_attempts_snapshot:
                persisted.status = "failed"
                persisted.next_attempt_at = None
                failed += 1
                log_entry = f"[failed attempt {attempts_snapshot}/{max_attempts_snapshot}] {err_msg}"
            else:
                delay = timedelta(minutes=15 * (2**attempts_snapshot))
                persisted.status = "pending"
                persisted.next_attempt_at = ref_now + delay
                retried += 1
                log_entry = (
                    f"[retry scheduled attempt {attempts_snapshot}/{max_attempts_snapshot} "
                    f"at {persisted.next_attempt_at.isoformat()}] {err_msg}"
                )

            persisted.decision_log = _append_log(existing_log, log_entry)
            session.add(persisted)
            session.commit()

    return {
        "processed": processed,
        "completed": completed,
        "retried": retried,
        "failed": failed,
        "skipped": skipped,
    }
