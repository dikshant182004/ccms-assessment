"""Ingestion status and manual trigger endpoints (failure visibility)."""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query
from sqlalchemy import select

from app.config import get_settings
from app.database import SessionLocal, get_db
from fastapi import Depends
from sqlalchemy.orm import Session

import httpx

from app.models import FetchRun, IngestWatermark
from app.schemas.case import FetchRunOut, IngestStatusOut

router = APIRouter(prefix="/api/ingest", tags=["ingestion"])


def _routing_service_healthy(url: str) -> bool:
    """True only when the service answers 200 AND reports status=ok.

    The routing service returns HTTP 200 with {"status": "degraded"} when its
    model artifacts are missing or corrupt, so the HTTP code alone would call
    a broken service healthy.
    """
    try:
        with httpx.Client(timeout=5.0) as client:
            resp = client.get(f"{url}/health")
            body = resp.json()
    except (httpx.HTTPError, ValueError):
        return False
    return resp.status_code == 200 and isinstance(body, dict) and body.get("status") == "ok"


@router.get("/runs", response_model=list[FetchRunOut])
def list_runs(limit: int = Query(default=20, ge=1, le=200), db: Session = Depends(get_db)):
    return list(
        db.execute(select(FetchRun).order_by(FetchRun.id.desc()).limit(limit)).scalars()
    )


@router.get("/status", response_model=IngestStatusOut)
def ingest_status(db: Session = Depends(get_db)):
    settings = get_settings()
    runs = list(db.execute(select(FetchRun).order_by(FetchRun.id.desc()).limit(10)).scalars())
    watermark = db.execute(
        select(IngestWatermark).where(IngestWatermark.key == "api_updated_at")
    ).scalar_one_or_none()

    middleware_healthy = None
    try:
        with httpx.Client(timeout=5.0) as client:
            middleware_healthy = client.get(f"{settings.middleware_url}/health").status_code == 200
    except httpx.HTTPError:
        middleware_healthy = False

    # the vendor middleware's /health is a plain liveness check (200 = ok);
    # the routing service distinguishes degraded models in the response body
    routing_healthy = _routing_service_healthy(settings.routing_service_url)

    return IngestStatusOut(
        last_runs=[FetchRunOut.model_validate(r) for r in runs],
        watermark_api=watermark.value if watermark else None,
        middleware_healthy=middleware_healthy,
        routing_service_healthy=routing_healthy,
    )


@router.post("/run")
def run_ingestion_now(full: bool = False):
    """Trigger one ingestion run immediately (same code path as the scheduler)."""
    from app.services.ingestion.ingestor import Ingestor
    from app.services.ingestion.sources import ApiSource

    settings = get_settings()
    source = ApiSource(
        settings.middleware_url,
        timeout_seconds=settings.ingest_timeout_seconds,
        max_attempts=settings.ingest_max_attempts,
        backoff_base=settings.ingest_backoff_base_seconds,
        backoff_cap=settings.ingest_backoff_cap_seconds,
    )
    ingestor = Ingestor(SessionLocal, source, settings=settings)
    result = ingestor.run(full=full)
    if result.status == "FAILED":
        raise HTTPException(status_code=502, detail=f"ingestion failed: {result.error}")
    return {
        "status": result.status,
        "run_id": result.run_id,
        "records_fetched": result.records_fetched,
        "inserted": result.inserted,
        "updated": result.updated,
        "unchanged": result.unchanged,
        "invalid": result.invalid,
        "attempts": result.attempts,
    }
