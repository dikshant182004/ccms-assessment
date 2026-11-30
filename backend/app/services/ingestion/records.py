"""Validation and normalization of middleware case records.

Both ingestion sources (HTTP API and CSV snapshot) produce the same
``MiddlewareCase`` object, so there is exactly one parsing/validation path.

Hearing dates from the High Court are ``dd/mm/yyyy``. The legacy job tried
``%m/%d/%Y`` first, which silently swapped day and month whenever the day of
the month was <= 12 (1,066 unique proceedings in the historical data were
wrong for exactly this reason). We parse ``dd/mm/yyyy`` only - never
month-first - and keep the original string alongside the parsed date.
"""
from __future__ import annotations

from datetime import date, datetime
from typing import Any

from pydantic import BaseModel, field_validator

TS_FORMATS = ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M")


def parse_ist_timestamp(value: Any) -> datetime | None:
    """Parse feed timestamps ('2026-01-07 12:58:37'). Returns None for junk - never raises."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    s = str(value).strip()
    if not s:
        return None
    for fmt in TS_FORMATS:
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


def parse_hearing_date(raw: Any) -> date | None:
    """Parse a High Court hearing date. ``dd/mm/yyyy`` ONLY (day-first).

    ``02/12/2026`` is 2 December 2026, never 12 February.
    """
    if raw is None:
        return None
    if isinstance(raw, date) and not isinstance(raw, datetime):
        return raw
    if isinstance(raw, datetime):
        return raw.date()
    s = str(raw).strip()
    if not s:
        return None
    for fmt in ("%d/%m/%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


class MiddlewareCase(BaseModel):
    """A validated record as returned by the High Court middleware (API or CSV)."""

    cnr: str
    sr_no: str
    case_no: str
    case_type: str
    court: str
    petitioner_name: str
    respondents: str
    marked_government_case_at: datetime | None = None
    first_hearing_date: date | None = None
    raw_first_hearing_date: str | None = None
    efiled_at: datetime | None = None
    registered_sr_at: datetime | None = None
    cnr_issued_at: datetime | None = None
    source_created_at: datetime | None = None
    source_updated_at: datetime | None = None

    @classmethod
    def from_feed(cls, data: dict[str, Any]) -> "MiddlewareCase":
        """Build from an API JSON payload or a CSV row dict (same field names)."""
        raw_hd = data.get("first_hearing_date")
        return cls(
            cnr=(data.get("cnr") or "").strip(),
            sr_no=(data.get("sr_no") or "").strip(),
            case_no=(data.get("case_no") or "").strip(),
            case_type=(data.get("case_type") or "").strip(),
            court=(data.get("court") or "").strip(),
            petitioner_name=(data.get("petitioner_name") or "").strip(),  # full UTF-8, never truncated
            respondents=(data.get("respondents") or "").strip(),
            marked_government_case_at=parse_ist_timestamp(data.get("marked_government_case_at")),
            first_hearing_date=parse_hearing_date(raw_hd),
            raw_first_hearing_date=str(raw_hd).strip() if raw_hd not in (None, "") else None,
            efiled_at=parse_ist_timestamp(data.get("efiled_at")),
            registered_sr_at=parse_ist_timestamp(data.get("registered_sr_at")),
            cnr_issued_at=parse_ist_timestamp(data.get("cnr_issued_at")),
            source_created_at=parse_ist_timestamp(data.get("created_at")),
            source_updated_at=parse_ist_timestamp(data.get("updated_at")),
        )

    @field_validator("cnr", "sr_no", "case_no", "case_type", "court", "petitioner_name", "respondents")
    @classmethod
    def _require_non_empty(cls, v: str, info) -> str:
        if not v or not v.strip():
            raise ValueError(f"{info.field_name} is empty or missing")
        return v
