"""CCMS backend configuration.

All values can be overridden with environment variables prefixed with ``CCMS_``
(for example ``CCMS_DATABASE_URL``) or via a ``.env`` file.
"""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

# Repo root = <repo>/backend/app/config.py -> parents[2]
REPO_ROOT = Path(__file__).resolve().parents[2]
BACKEND_ROOT = Path(__file__).resolve().parents[1]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="CCMS_", env_file=".env", env_file_encoding="utf-8", extra="ignore"
    )

    # --- database -------------------------------------------------------
    database_url: str = "postgresql+psycopg://ccms:ccms@localhost:5432/ccms"
    # Create tables with metadata.create_all at startup (dev convenience only;
    # production should use Alembic migrations). 0 disables.
    auto_create_tables: bool = False

    # --- high court middleware (API ingestion source) --------------------
    middleware_url: str = "http://localhost:8025"
    # api | csv
    ingest_source: str = "api"
    csv_snapshot_path: Path = REPO_ROOT / "data" / "hc_middleware_cases.csv"

    # --- ingestion behaviour ---------------------------------------------
    # Fetch window length (the old job ran every 2 hours).
    ingest_window_hours: int = 2
    # Re-fetch overlap before the watermark, in minutes. Upserts are
    # idempotent, so overlap is free and protects against clock skew and
    # records that appear in the feed slightly after their updated_at.
    ingest_overlap_minutes: int = 120
    ingest_max_attempts: int = 5
    ingest_timeout_seconds: float = 15.0
    # Exponential backoff: base * 2**attempt, capped.
    ingest_backoff_base_seconds: float = 1.0
    ingest_backoff_cap_seconds: float = 30.0

    # --- e-filing routing service (Phase C) ------------------------------
    routing_service_url: str = "http://localhost:8010"

    # --- AI assistant (Milestone 5) ----------------------------------------
    # Server-side only: the browser never receives the key. Empty disables
    # the assistant (the endpoint returns 503 with a clear message).
    assistant_api_key: str = ""
    # Any Gemini chat model the key allows. There is no model id
    # "gemini-3.8-flash"; set CCMS_ASSISTANT_MODEL to whatever your key
    # supports if the default does not work.
    assistant_model: str = "gemini-2.0-flash"
    assistant_timeout_seconds: float = 20.0
    assistant_max_output_tokens: int = 600
    assistant_max_question_chars: int = 500
    # how many retrieved cases are handed to the model as context
    assistant_context_cases: int = 12

    # --- API ---------------------------------------------------------------
    cors_origins: str = "http://localhost:5173,http://127.0.0.1:5173"

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]


@lru_cache
def get_settings() -> Settings:
    return Settings()
