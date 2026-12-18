"""Standalone background worker entrypoint for APScheduler curation and reconciliation."""
from __future__ import annotations

import logging
import signal
import threading

from app.config import get_settings
from app.database import init_db
from app.scheduler import start_scheduler, stop_scheduler

log = logging.getLogger("gov_insights.worker")


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    settings = get_settings()
    if settings.auto_create_schema:
        init_db()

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
