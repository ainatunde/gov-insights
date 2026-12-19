"""Standalone background worker entrypoint for APScheduler curation/reconciliation and optional RQ mode."""
from __future__ import annotations

import logging
import os
import signal
import sys
import threading
from collections.abc import Sequence

from app.config import get_settings
from app.database import init_db
from app.scheduler import start_scheduler, stop_scheduler
from app.tasks import RQ_QUEUE_NAME

log = logging.getLogger("gov_insights.worker")


def _is_rq_mode(argv: Sequence[str] | None = None) -> bool:
    args = list(sys.argv[1:] if argv is None else argv)
    env_flag = os.environ.get("RQ_WORKER", "").strip().lower() in {"1", "true", "yes", "on"}
    return "--rq" in args or env_flag


def run_rq_worker() -> None:
    """Start a blocking RQ worker listening on the ``gov_insights`` queue."""
    settings = get_settings()
    redis_url = (settings.redis_url or "").strip()
    if not redis_url:
        raise RuntimeError("REDIS_URL must be configured to run the RQ worker")
    import redis
    import rq

    connection = redis.from_url(redis_url)
    log.info("Starting RQ worker on queue=%s", RQ_QUEUE_NAME)
    worker = rq.Worker([RQ_QUEUE_NAME], connection=connection)
    worker.work()


def main(argv: Sequence[str] | None = None) -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    settings = get_settings()
    if settings.auto_create_schema:
        init_db()

    if _is_rq_mode(argv):
        run_rq_worker()
        return

    stop_event = threading.Event()

    def _handle_shutdown(signum: int, _frame: object) -> None:
        log.info("Received signal %s; shutting down worker", signum)
        stop_event.set()

    signal.signal(signal.SIGINT, _handle_shutdown)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _handle_shutdown)

    start_scheduler()
    log.info("Worker running; waiting for shutdown signal")
    try:
        while not stop_event.is_set():
            stop_event.wait(timeout=1.0)
    finally:
        stop_scheduler()
        log.info("Worker stopped")


if __name__ == "__main__":
    main()
