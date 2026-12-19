"""Background job scheduling (APScheduler) for periodic Nigerian news, GDELT, reconciliation, and Pro reports."""
from __future__ import annotations

import json
import logging
from collections.abc import Callable
from typing import Any

from apscheduler.schedulers.background import BackgroundScheduler
from sqlmodel import Session

import app.database as app_db
from app.curation.pipeline import run_all_curation
from app.models import OperationalRun, utcnow
from app.web.sharedcache import bump_generation

log = logging.getLogger("gov_insights.scheduler")
_scheduler: BackgroundScheduler | None = None


def _run_curation_job() -> None:
    """Execute one scheduled curation + enrichment cycle and invalidate shared cache on completion."""
    with Session(app_db.engine) as session:
        run = OperationalRun(job_name="curation_cycle", status="running")
        session.add(run)
        session.commit()
        session.refresh(run)
        try:
            summary = run_all_curation(
                session,
                include_enrichment=True,
                enrichment_batch_size=5,
            )
            run.status = str(summary.get("status", "ok"))
            run.finished_at = utcnow()
            run.summary_json = json.dumps(summary, default=str)
            errors = summary.get("errors") or []
            if errors:
                run.error = "; ".join(str(e) for e in errors)[:400]
        except Exception as exc:
            log.exception("Scheduled curation cycle failed")
            session.rollback()
            run.status = "failed"
            run.finished_at = utcnow()
            run.error = str(exc)[:400]
        session.add(run)
        session.commit()
        if run.status in ("ok", "success", "partial_error"):
            bump_generation()


def _run_reports_cadence_job(cadence: str) -> None:
    """Generate scheduled Gov Insights Pro reports for a cadence and record an OperationalRun."""
    from app.reports.generator import generate_scheduled_reports

    with Session(app_db.engine) as session:
        run = OperationalRun(job_name=f"pro_reports_{cadence}", status="running")
        session.add(run)
        session.commit()
        session.refresh(run)
        try:
            summary = generate_scheduled_reports(session, cadence=cadence)
            run.status = "success"
            run.finished_at = utcnow()
            run.summary_json = json.dumps(summary, default=str)
        except Exception as exc:
            log.exception("Scheduled Pro %s reports job failed", cadence)
            session.rollback()
            run.status = "failed"
            run.finished_at = utcnow()
            run.error = str(exc)[:400]
        session.add(run)
        session.commit()
        if run.status == "success":
            bump_generation()


def _run_daily_reports_job() -> None:
    _run_reports_cadence_job("daily")


def _run_weekly_reports_job() -> None:
    _run_reports_cadence_job("weekly")


def _run_monthly_reports_job() -> None:
    _run_reports_cadence_job("monthly")


def _run_project_monitor_job() -> None:
    """Discover due project monitoring tasks, run follow-up checks, and record an OperationalRun."""
    from app.projects.monitor import (
        discover_project_monitoring_tasks,
        run_project_followup_batch,
    )

    with Session(app_db.engine) as session:
        run = OperationalRun(job_name="project_followup_monitor", status="running")
        session.add(run)
        session.commit()
        session.refresh(run)
        try:
            discover_summary = discover_project_monitoring_tasks(session)
            followup_summary = run_project_followup_batch(session, limit=15)
            summary = {
                "discover": discover_summary,
                "followup": followup_summary,
            }
            run.status = "success"
            run.finished_at = utcnow()
            run.summary_json = json.dumps(summary, default=str)
        except Exception as exc:
            log.exception("Scheduled project followup monitor job failed")
            session.rollback()
            run.status = "failed"
            run.finished_at = utcnow()
            run.error = str(exc)[:400]
        session.add(run)
        session.commit()
        if run.status == "success":
            bump_generation()


def _run_document_recheck_job() -> None:
    """Ingest official RSS documents and recheck due PublicDocuments for content changes."""
    from app.documents.service import ingest_official_rss_documents, recheck_due_documents

    with Session(app_db.engine) as session:
        run = OperationalRun(job_name="document_recheck", status="running")
        session.add(run)
        session.commit()
        session.refresh(run)
        try:
            rss_summary = ingest_official_rss_documents(session)
            recheck_summary = recheck_due_documents(session, limit=20)
            summary = {"rss": rss_summary, "recheck": recheck_summary}
            run.status = "success"
            run.finished_at = utcnow()
            run.summary_json = json.dumps(summary, default=str)
        except Exception as exc:
            log.exception("Scheduled document recheck job failed")
            session.rollback()
            run.status = "failed"
            run.finished_at = utcnow()
            run.error = str(exc)[:400]
        session.add(run)
        session.commit()
        if run.status == "success":
            bump_generation()


def _run_operational_job(job_name: str, fn: Callable[[Session], dict[str, Any]]) -> None:
    """Execute a scheduled job with OperationalRun tracking and shared cache invalidation."""
    with Session(app_db.engine) as session:
        run = OperationalRun(job_name=job_name, status="running")
        session.add(run)
        session.commit()
        session.refresh(run)
        try:
            summary = fn(session)
            run.status = "success"
            run.finished_at = utcnow()
            run.summary_json = json.dumps(summary, default=str)
            errors = summary.get("errors") if isinstance(summary, dict) else None
            if errors:
                run.error = "; ".join(str(e) for e in errors)[:400]
        except Exception as exc:
            log.exception("Scheduled job %s failed", job_name)
            session.rollback()
            run.status = "failed"
            run.finished_at = utcnow()
            run.error = str(exc)[:400]
        session.add(run)
        session.commit()
        if run.status == "success":
            bump_generation()


def _run_worldbank_projects_sync_job() -> None:
    """Sync World Bank Nigeria projects and record an OperationalRun."""
    from app.curation.worldbank import ingest_worldbank_nigeria_projects

    _run_operational_job(
        "worldbank_projects_sync",
        lambda session: ingest_worldbank_nigeria_projects(session, rows=25),
    )


def _run_worldbank_indicators_sync_job() -> None:
    """Sync World Bank Nigeria macro indicators and record an OperationalRun."""
    from app.curation.worldbank import ingest_worldbank_indicators

    _run_operational_job(
        "worldbank_indicators_sync",
        lambda session: ingest_worldbank_indicators(session, per_page=10),
    )


def _run_project_guardian_reconcile_job() -> None:
    """Reconcile deterministic project Guardian issues and record an OperationalRun."""
    from app.guardian.checks import reconcile_project_guardian_issues

    _run_operational_job(
        "project_guardian_reconcile",
        reconcile_project_guardian_issues,
    )


def _run_alert_retry_delivery_job() -> None:
    """Retry due failed alert events and deliver queued alerts."""
    from app.alerts.service import process_alert_retries

    _run_operational_job(
        "alert_retry_delivery",
        lambda session: process_alert_retries(session, limit=50),
    )


def get_scheduler() -> BackgroundScheduler | None:
    """Return the active BackgroundScheduler instance if started."""
    return _scheduler


def start_scheduler() -> BackgroundScheduler:
    """Initialize and start APScheduler with Nigeria/Africa/Lagos jobs and overlap guards."""
    global _scheduler
    if _scheduler is not None:
        return _scheduler
    scheduler = BackgroundScheduler(timezone="Africa/Lagos")
    scheduler.add_job(
        _run_curation_job,
        "interval",
        minutes=15,
        id="curation_cycle",
        max_instances=1,
        coalesce=True,
        replace_existing=True,
    )
    scheduler.add_job(
        _run_daily_reports_job,
        "cron",
        hour=6,
        minute=0,
        id="pro_daily_reports",
        max_instances=1,
        coalesce=True,
        replace_existing=True,
    )
    scheduler.add_job(
        _run_weekly_reports_job,
        "cron",
        day_of_week="mon",
        hour=6,
        minute=30,
        id="pro_weekly_reports",
        max_instances=1,
        coalesce=True,
        replace_existing=True,
    )
    scheduler.add_job(
        _run_monthly_reports_job,
        "cron",
        day=1,
        hour=7,
        minute=0,
        id="pro_monthly_reports",
        max_instances=1,
        coalesce=True,
        replace_existing=True,
    )
    scheduler.add_job(
        _run_project_monitor_job,
        "cron",
        hour=4,
        minute=30,
        timezone="Africa/Lagos",
        id="project_followup_monitor",
        max_instances=1,
        coalesce=True,
        replace_existing=True,
    )
    scheduler.add_job(
        _run_document_recheck_job,
        "cron",
        hour=3,
        minute=30,
        timezone="Africa/Lagos",
        id="document_recheck",
        max_instances=1,
        coalesce=True,
        replace_existing=True,
    )
    scheduler.add_job(
        _run_worldbank_projects_sync_job,
        "cron",
        day_of_week="sun",
        hour=2,
        minute=30,
        timezone="Africa/Lagos",
        id="worldbank_projects_sync",
        max_instances=1,
        coalesce=True,
        replace_existing=True,
    )
    scheduler.add_job(
        _run_worldbank_indicators_sync_job,
        "cron",
        day=2,
        hour=3,
        minute=0,
        timezone="Africa/Lagos",
        id="worldbank_indicators_sync",
        max_instances=1,
        coalesce=True,
        replace_existing=True,
    )
    scheduler.add_job(
        _run_project_guardian_reconcile_job,
        "cron",
        hour=5,
        minute=0,
        timezone="Africa/Lagos",
        id="project_guardian_reconcile",
        max_instances=1,
        coalesce=True,
        replace_existing=True,
    )
    scheduler.add_job(
        _run_alert_retry_delivery_job,
        "interval",
        minutes=15,
        timezone="Africa/Lagos",
        id="alert_retry_delivery",
        max_instances=1,
        coalesce=True,
        replace_existing=True,
    )
    scheduler.start()
    _scheduler = scheduler
    log.info(
        "APScheduler started (Africa/Lagos: 15m curation cycle + project followup monitor + daily/weekly/monthly Pro reports)"
    )
    return _scheduler


def stop_scheduler() -> None:
    global _scheduler
    if _scheduler is not None:
        _scheduler.shutdown(wait=False)
        _scheduler = None
