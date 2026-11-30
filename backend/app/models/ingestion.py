"""Fetch execution audit and watermark state.

The watermark ("last successfully committed until") is only ever advanced in
the SAME database transaction that commits the fetched batch - the old job
committed it before the HTTP call, which permanently lost a window on failure.
"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import DateTime, Integer, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, FetchRunStatus


class FetchRun(Base):
    """One row per ingestion attempt (API or CSV), successful or not."""

    __tablename__ = "fetch_runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    source: Mapped[str] = mapped_column(String(16), nullable=False)          # API | CSV
    selection: Mapped[str] = mapped_column(String(16), nullable=False, default="updated")
    window_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=False), nullable=True)
    window_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=False), nullable=True)
    status: Mapped[FetchRunStatus] = mapped_column(String(32), nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    records_fetched: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    inserted: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    updated: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    unchanged: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    invalid: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cursor_before: Mapped[datetime | None] = mapped_column(DateTime(timezone=False), nullable=True)
    cursor_after: Mapped[datetime | None] = mapped_column(DateTime(timezone=False), nullable=True)


class IngestWatermark(Base):
    """Named ingestion cursors. Updated only inside the batch transaction."""

    __tablename__ = "ingest_watermarks"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)  # e.g. "api_updated_at"
    value: Mapped[datetime] = mapped_column(DateTime(timezone=False), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
