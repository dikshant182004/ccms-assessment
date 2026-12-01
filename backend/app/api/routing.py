"""Routing endpoints: deterministic respondent routing + e-filing ML proxy."""
from __future__ import annotations

import httpx
from fastapi import APIRouter, HTTPException
from sqlalchemy import select

from app.config import get_settings
from app.database import get_db
from app.models import Department, DepartmentAlias
from app.schemas.case import EfilingSuggestIn, RoutingSuggestOut
from fastapi import Depends
from sqlalchemy.orm import Session

router = APIRouter(prefix="/api/routing", tags=["routing"])


@router.post("/suggest", response_model=RoutingSuggestOut)
def suggest_routing(respondents: dict):
    """Deterministic respondent->department routing (no ML, no database).

    Body: {"respondents": "..."} - used by the UI to preview routing and by
    tests to check the rules in isolation.
    """
    from routing_service.respondent_rules import route_respondents

    if not (respondents or {}).get("respondents"):
        raise HTTPException(status_code=422, detail="respondents is required")
    result = route_respondents(respondents["respondents"])
    return RoutingSuggestOut(
        department=result.department,
        confidence=result.confidence,
        evidence=result.evidence,
        secondary_departments=result.secondary_departments,
        unmatched_governmental=result.unmatched_governmental,
        review_required=result.review_required,
    )


@router.post("/efiling-suggest")
def efiling_suggest(body: EfilingSuggestIn, db: Session = Depends(get_db)):
    """Route a RAW e-filing (before Registry marks it a government case).

    Proxies to the Python routing service (Phase C). Fails gracefully with
    503 when the service is not running - CCMS works without it.
    """
    settings = get_settings()
    try:
        with httpx.Client(timeout=20.0) as client:
            resp = client.post(
                f"{settings.routing_service_url}/api/v1/predict",
                json=body.model_dump(exclude_none=True),
            )
            if resp.status_code >= 500:
                raise HTTPException(
                    status_code=503,
                    detail=f"routing service error ({resp.status_code}); the filing must be sent for manual review",
                )
            if resp.status_code >= 400:
                # preserve upstream client errors (422 validation, 429
                # throttling): answering 200 with the error body inside would
                # look like a successful classification
                detail = None
                try:
                    payload = resp.json()
                    if isinstance(payload, dict):
                        detail = payload.get("detail")
                except ValueError:
                    detail = None
                raise HTTPException(
                    status_code=resp.status_code,
                    detail=detail or resp.text[:200] or f"routing service returned {resp.status_code}",
                )
            return resp.json()
    except httpx.HTTPError as exc:
        raise HTTPException(
            status_code=503,
            detail=f"routing service unreachable ({exc.__class__.__name__}); the filing must be sent for manual review",
        )


@router.get("/aliases")
def list_aliases(db: Session = Depends(get_db)):
    """Department alias table as loaded in the database (for the review UI)."""
    rows = db.execute(select(DepartmentAlias)).scalars().all()
    return {"aliases": [{"alias": a.alias, "department": a.department.name, "note": a.note} for a in rows]}
