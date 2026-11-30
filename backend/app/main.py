"""CCMS FastAPI application (backend).

Milestone scope (see findings.md): ingestion, routing, workflow and the
e-filing ML proxy. The dashboard, AI assistant and notification centre arrive
in later milestones.
"""
from __future__ import annotations

import logging

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import text

from app.api import cases, departments, ingest, routing
from app.config import get_settings
from app.database import engine
from app.models import Base

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-5s %(name)s %(message)s")

settings = get_settings()

app = FastAPI(
    title="CCMS - Court Case Monitoring System",
    version="0.1.0",
    description="Reliable High Court case ingestion, department routing and workflow for the Tamil Nadu Government CCMS rebuild.",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(cases.router)
app.include_router(departments.router)
app.include_router(routing.router)
app.include_router(ingest.router)


@app.get("/api/health", tags=["health"])
def health():
    """Liveness + database connectivity."""
    db_ok = False
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        db_ok = True
    except Exception:
        db_ok = False
    return {"status": "ok" if db_ok else "degraded", "database": "ok" if db_ok else "unreachable"}


@app.on_event("startup")
def startup() -> None:
    if settings.auto_create_tables:
        # dev convenience only; production uses Alembic (docker entrypoint / CI)
        Base.metadata.create_all(bind=engine)
