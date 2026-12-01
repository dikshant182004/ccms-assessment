"""CCMS FastAPI application (backend).

Milestones: ingestion, routing, workflow, e-filing ML proxy (1-3), the
single-page frontend served at / (4) and the grounded AI assistant (5).
"""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from sqlalchemy import text

from app.api import assistant, cases, dashboard, departments, ingest, routing
from app.config import get_settings
from app.database import engine
from app.models import Base

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-5s %(name)s %(message)s")

settings = get_settings()

WEB_DIR = Path(__file__).resolve().parent / "web"

@asynccontextmanager
async def lifespan(_: FastAPI):
    if settings.auto_create_tables:
        # dev convenience only; production uses Alembic (docker entrypoint / CI)
        Base.metadata.create_all(bind=engine)
    yield


app = FastAPI(
    title="CCMS - Court Case Monitoring System",
    version="0.1.0",
    description="Reliable High Court case ingestion, department routing and workflow for the Tamil Nadu Government CCMS rebuild.",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(cases.router)
app.include_router(dashboard.router)
app.include_router(departments.router)
app.include_router(routing.router)
app.include_router(ingest.router)
app.include_router(assistant.router)


@app.get("/", include_in_schema=False)
def index():
    """The CCMS frontend: a single self-contained page (no build step)."""
    return FileResponse(WEB_DIR / "index.html")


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
