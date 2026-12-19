"""End-to-end curation pipeline orchestration for gov-insights."""
from __future__ import annotations

import importlib
import json
import logging
from collections.abc import Callable
from typing import Any

from sqlmodel import Session

from app.alerts.service import (
    dispatch_alerts_for_recent_items,
    dispatch_project_event_alerts,
)
from app.curation.career_news import process_curated_moves
from app.curation.civic_activities import extract_civic_activities_from_items
from app.curation.enrichment_queue import discover_enrichment_gaps, process_enrichment_queue
from app.curation.gdelt_gkg import ingest_gdelt_latest
from app.curation.google_news import ingest_google_news_beats, ingest_google_news_targeted
from app.curation.rss import ingest_rss_sources
from app.curation.wikidata_officials import sync_wikidata_batch
from app.documents.service import ingest_official_rss_documents
from app.governance.decisions import extract_decisions_from_documents_and_items
from app.governance.policies import extract_policies_from_documents_and_items
from app.governance.specialized import extract_specialized_from_documents_and_items
from app.models import OperationalRun, utcnow
from app.people.succession import reconcile_seat_statuses
from app.people.temporal import reconcile as reconcile_temporal
from app.projects.discovery import discover_projects_from_items
from app.relationships.inference import reconcile_relationships

log = logging.getLogger("curation.pipeline")


def run_all_curation(
    session: Session,
    *,
    include_wikidata: bool = False,
    wikidata_limit: int = 30,
    include_enrichment: bool = False,
    enrichment_batch_size: int = 10,
    include_activities: bool = True,
    include_project_discovery: bool = True,
    include_project_monitoring: bool = False,
    include_documents: bool = True,
    include_governance: bool = True,
    include_specialized: bool = True,
) -> dict[str, Any]:
    """Run optional Wikidata sync, RSS, Google News, GDELT, career moves, civic activities, project discovery, reconciliation, alerts, and enrichment."""
    run = OperationalRun(job_name="curation_pipeline", status="running")
    session.add(run)
    session.commit()
    session.refresh(run)

    stages: dict[str, Any] = {}
    errors: list[str] = []

    steps: list[tuple[str, Callable[[], Any]]] = []
    if include_wikidata:
        steps.append(("wikidata", lambda: sync_wikidata_batch(session, limit=wikidata_limit)))
    steps.extend(
        [
            ("rss", lambda: ingest_rss_sources(session)),
            ("google_news_beats", lambda: ingest_google_news_beats(session)),
            ("google_news_targeted", lambda: ingest_google_news_targeted(session)),
            ("gdelt_gkg", lambda: ingest_gdelt_latest(session)),
            ("career_moves", lambda: process_curated_moves(session)),
        ]
    )
    if include_documents:
        steps.append(("official_documents_rss", lambda: ingest_official_rss_documents(session)))
    if include_governance:
        steps.extend(
            [
                ("decisions_extract", lambda: extract_decisions_from_documents_and_items(session)),
                ("policies_extract", lambda: extract_policies_from_documents_and_items(session)),
            ]
        )
    if include_specialized:
        steps.append(("specialized_governance_extract", lambda: extract_specialized_from_documents_and_items(session)))
    if include_activities:
        steps.append(("civic_activities", lambda: extract_civic_activities_from_items(session)))
    if include_project_discovery:
        steps.append(("project_discovery", lambda: discover_projects_from_items(session)))
    if include_project_monitoring:
        steps.append(
            (
                "project_monitoring",
                lambda: importlib.import_module("app.projects.monitor").run_project_followup_batch(session),
            )
        )
    steps.extend(
        [
            ("temporal_reconcile", lambda: reconcile_temporal(session)),
            ("seat_statuses_reconcile", lambda: reconcile_seat_statuses(session)),
            ("relationships_reconcile", lambda: reconcile_relationships(session)),
            ("alerts_dispatch", lambda: dispatch_alerts_for_recent_items(session)),
            ("project_alerts_dispatch", lambda: dispatch_project_event_alerts(session)),
        ]
    )
    if include_enrichment:
        steps.extend(
            [
                ("enrichment_discover", lambda: discover_enrichment_gaps(session)),
                ("enrichment_process", lambda: process_enrichment_queue(session, limit=enrichment_batch_size)),
            ]
        )

    for name, fn in steps:
        try:
            stages[name] = fn()
        except Exception as exc:  # noqa: BLE001
            session.rollback()
            err = f"{name}: {type(exc).__name__}: {exc}"[:200]
            log.warning("Pipeline stage %s failed: %s", name, err)
            stages[name] = {"status": "error", "error": err}
            errors.append(err)

    run.status = "partial_error" if errors else "ok"
    run.finished_at = utcnow()
    run.summary_json = json.dumps(stages, default=str)
    run.error = "; ".join(errors)[:500] if errors else None
    session.add(run)
    session.commit()
    return {"run_id": run.id, "status": run.status, "stages": stages, "errors": errors}
