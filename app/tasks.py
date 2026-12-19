"""Optional RQ background task queue helpers with inline fallback."""
from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from app.config import get_settings

log = logging.getLogger("gov_insights.tasks")

RQ_QUEUE_NAME = "gov_insights"


def get_rq_queue() -> Any | None:
    """Return an RQ Queue when task queueing is enabled and Redis is configured/available."""
    settings = get_settings()
    if not settings.use_task_queue or not (settings.redis_url or "").strip():
        return None
    try:
        import redis
        import rq
    except ImportError:
        log.debug("rq or redis package is not installed; using inline execution")
        return None
    try:
        connection = redis.from_url(settings.redis_url)
        return rq.Queue(RQ_QUEUE_NAME, connection=connection)
    except Exception as exc:  # noqa: BLE001
        log.warning("Unable to initialize RQ queue %s: %s", RQ_QUEUE_NAME, exc)
        return None


def enqueue_or_run(
    fn: Callable[..., Any],
    *args: Any,
    job_name: str,
    queue: Any = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """Enqueue ``fn`` onto RQ when a queue is available, otherwise execute inline."""
    q = queue if queue is not None else get_rq_queue()
    if q is not None:
        conn = getattr(q, "connection", None)
        job = q.enqueue(fn, *args, **kwargs)
        log.info(
            "Enqueued job %s (id=%s, connection=%s)",
            job_name,
            getattr(job, "id", None),
            type(conn).__name__ if conn is not None else "none",
        )
        return {
            "mode": "queued",
            "job_name": job_name,
            "job_id": getattr(job, "id", None),
        }

    res = fn(*args, **kwargs)
    return {
        "mode": "inline",
        "job_name": job_name,
        "result": res,
    }


def run_documents_rss_and_recheck_task(limit: int = 15) -> dict[str, Any]:
    """Top-level pickleable RQ/inline task to ingest official RSS documents and recheck due items."""
    from sqlmodel import Session

    import app.database as app_db
    from app.documents.service import ingest_official_rss_documents, recheck_due_documents
    from app.web.sharedcache import bump_generation

    capped = max(1, min(int(limit), 50))
    with Session(app_db.engine) as session:
        rss = ingest_official_rss_documents(session, limit_per_source=capped)
        recheck = recheck_due_documents(session, limit=capped)
        session.commit()
    bump_generation()
    return {"rss": rss, "recheck": recheck}
