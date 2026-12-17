"""Background job scheduling (APScheduler) for periodic Nigerian news, GDELT, and reconciliation."""
from __future__ import annotations

import logging

from apscheduler.schedulers.background import BackgroundScheduler
from sqlmodel import Session

from app.curation.pipeline import run_all_curation
from app.database import engine
from app.models import OperationalRun, utcnow

log = logging.getLogger("gov_insights.scheduler")
_scheduler: BackgroundScheduler | None = None


def _run_curation_job() -> None:
    with Session(engine) as session:
        run = OperationalRun(job_name="curation_cycle", status="running")
        session.add(run)
        session.commit()
        session.refresh(run)
        try:
            summary = run_all_curation(session)
            run.status = "success"
            run.finished_at = utcnow()
            run.summary_json = str(summary)
        except Exception as exc:
            log.exception("Scheduled curation cycle failed")
            run.status = "failed"
            run.finished_at = utcnow()
            run.error = str(exc)[:400]
        session.add(run)
        session.commit()


def start_scheduler() -> None:
    global _scheduler
    if _scheduler is not None:
        return
    _scheduler = BackgroundScheduler(timezone="Africa/Lagos")
    _scheduler.add_job(_run_curation_job, "interval", minutes=15, id="curation_cycle", replace_existing=True)
    _scheduler.start()
    log.info("APScheduler started (15m Nigerian curation cycle)")


def stop_scheduler() -> None:
    global _scheduler
    if _scheduler is not None:
        _scheduler.shutdown(wait=False)
        _scheduler = None
