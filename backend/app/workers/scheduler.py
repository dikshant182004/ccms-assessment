"""Ingestion scheduler (APScheduler, dedicated worker process).

Runs every 2 hours, mirroring the old cron job's cadence, but through the new
transactional ingestor. Runs as its OWN process - never inside the API server
- so multiple Uvicorn workers cannot start multiple schedulers. Overlapping
executions are additionally prevented by APScheduler (max_instances=1,
coalesce=True) and by the Postgres advisory lock inside the ingestor.

    python -m app.workers.scheduler            # daemon, every 2 hours
    python -m app.workers.scheduler --once      # single run (ops/CI)
"""
from __future__ import annotations

import argparse
import logging

from apscheduler.schedulers.blocking import BlockingScheduler
from apscheduler.triggers.interval import IntervalTrigger

from app.config import get_settings
from app.database import SessionLocal
from app.services.ingestion.ingestor import Ingestor
from app.services.ingestion.sources import ApiSource

log = logging.getLogger("ccms.scheduler")


def build_ingestor() -> Ingestor:
    settings = get_settings()
    source = ApiSource(
        settings.middleware_url,
        timeout_seconds=settings.ingest_timeout_seconds,
        max_attempts=settings.ingest_max_attempts,
        backoff_base=settings.ingest_backoff_base_seconds,
        backoff_cap=settings.ingest_backoff_cap_seconds,
    )
    return Ingestor(SessionLocal, source, settings=settings)


def run_once() -> None:
    result = build_ingestor().run()
    log.info("run finished: %r", result)


def main() -> None:
    parser = argparse.ArgumentParser(description="CCMS ingestion scheduler")
    parser.add_argument("--once", action="store_true", help="run one ingestion pass and exit")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-5s %(name)s %(message)s")
    if args.once:
        run_once()
        return

    settings = get_settings()
    scheduler = BlockingScheduler(timezone="Asia/Kolkata")
    scheduler.add_job(
        run_once,
        IntervalTrigger(hours=settings.ingest_window_hours),
        id="ingest_hc_middleware",
        max_instances=1,   # never two overlapping runs in this process
        coalesce=True,    # catch up at most once after downtime
        misfire_grace_time=3600,
    )
    log.info("scheduler started: ingestion every %d hours", settings.ingest_window_hours)
    scheduler.start()


if __name__ == "__main__":
    main()
