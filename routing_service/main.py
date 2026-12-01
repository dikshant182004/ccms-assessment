# -*- coding: utf-8 -*-
"""E-filing routing service (Phase C): a small Python REST service that
proposes a department for a RAW e-filing, before Registry marks it as a
government case.

    uvicorn routing_service.main:app --port 8010

Endpoints:
    POST /api/v1/predict         one filing
    POST /api/v1/predict/batch   up to 200 filings
    GET  /health                 liveness + model info
    GET  /api/v1/rules            the deterministic rule tables (introspection)

Recall-first: rules decide everything they can (a respondent matching a state
secretary/organization/officer pattern is state, with certainty); the ML model
only speaks on the rest, and low-confidence or near-boundary predictions are
flagged review_required so a human looks at them - an uncertain filing is
never silently discarded as "not government".
"""
from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

from .classifier import ARTIFACTS_DIR, EfilingRouter
from .respondent_rules import (
    DEPARTMENTS,
    NON_STATE_ORGS,
    OFFICER_RULES,
    ORG_RULES,
)

app = FastAPI(
    title="CCMS e-filing routing service",
    version="1.0.0",
    description="Two-stage routing for raw e-filings: is the State a respondent, and which department answers.",
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

router_obj: EfilingRouter | None = None


def get_router() -> EfilingRouter:
    global router_obj
    if router_obj is None:
        if not Path(ARTIFACTS_DIR / "state_clf.joblib").exists():
            raise HTTPException(
                status_code=503,
                detail="model artifacts missing - run `python -m routing_service.train` first",
            )
        router_obj = EfilingRouter(ARTIFACTS_DIR)
    return router_obj


class EfilingIn(BaseModel):
    filing_id: str | None = None
    court: str | None = None
    case_type: str | None = None
    petitioner: str | None = None
    respondents: str = Field(min_length=1)
    prayer: str | None = None


class BatchIn(BaseModel):
    filings: list[EfilingIn] = Field(min_length=1, max_length=200)


@app.get("/health")
def health():
    try:
        r = get_router()
        return {
            "status": "ok",
            "model": "tfidf+logreg (rules first)",
            "thresholds": r.thresholds,
            "metrics_summary": {
                "stage1_holdout": r.metrics.get("stage1_holdout"),
                "stage2_stratified": r.metrics.get("stage2_oof", {}).get("stratified"),
                "stage2_grouped": r.metrics.get("stage2_oof", {}).get("grouped"),
            },
        }
    except HTTPException as exc:
        return {"status": "degraded", "detail": exc.detail}
    except Exception as exc:  # corrupt/unreadable artifacts must not crash /health
        return {"status": "degraded", "detail": f"{exc.__class__.__name__}: {exc}"}


@app.get("/api/v1/rules")
def rules():
    return {
        "departments": list(DEPARTMENTS),
        "organizations": [{"pattern": p, "department": d} for _, d, p in ORG_RULES],
        "officers": [{"pattern": p, "department": d} for p, d in OFFICER_RULES],
        "non_state_markers": list(NON_STATE_ORGS),
    }


@app.post("/api/v1/predict")
def predict(filing: EfilingIn):
    r = get_router()
    try:
        return r.predict_dict(filing.model_dump())
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


@app.post("/api/v1/predict/batch")
def predict_batch(batch: BatchIn):
    r = get_router()
    return {"predictions": [r.predict_dict(f.model_dump()) for f in batch.filings]}
