"""Pydantic response schemas for the CCMS API."""
from __future__ import annotations

from datetime import date, datetime

from pydantic import BaseModel, ConfigDict


class DepartmentOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    name: str
    aliases: list[str] = []


class UserOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    user_id: str
    role: str
    department_id: int | None
    designation: str | None


class ProceedingOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    cnr: str
    sr_no: str
    case_no: str
    case_type: str
    is_main: bool
    first_hearing_date: date | None
    raw_first_hearing_date: str | None
    efiled_at: datetime | None
    registered_sr_at: datetime | None
    marked_government_case_at: datetime | None
    source_updated_at: datetime | None


class AssignmentOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    aso_user_id: str
    assigned_by: str | None
    assigned_at: datetime
    released_at: datetime | None
    status: str
    release_reason: str | None


class EventOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    event_type: str
    actor: str | None
    detail: dict | None
    created_at: datetime


class CaseOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    cnr: str
    case_no: str
    case_type: str
    court: str
    petitioner_name: str
    respondents: str
    first_hearing_date: date | None
    ca_due_date: date | None
    received_at: datetime
    received_via: str
    status: str
    routed_department: str | None = None
    routed_at: datetime | None
    routing_source: str | None
    routing_reason: str | None
    needs_review: bool
    review_reason: str | None
    admin_actioned_at: datetime | None
    sent_for_vetting_at: datetime | None
    vetted_at: datetime | None
    secretary_approved_at: datetime | None
    ca_filed_at: datetime | None
    aso_user_id: str | None = None

    @classmethod
    def from_case(cls, case) -> "CaseOut":
        data = {
            name: getattr(case, name)
            for name in cls.model_fields
            if hasattr(case, name) and name not in ("routed_department", "aso_user_id")
        }
        data["routed_department"] = case.routed_department.name if case.routed_department else None
        data["aso_user_id"] = case.aso_user_id
        return cls.model_validate(data)


class CaseDetailOut(CaseOut):
    proceedings: list[ProceedingOut] = []
    assignments: list[AssignmentOut] = []
    events: list[EventOut] = []


class RoutingSuggestOut(BaseModel):
    department: str | None
    confidence: str
    evidence: str
    secondary_departments: list[str]
    unmatched_governmental: list[str]
    review_required: bool


class EfilingSuggestIn(BaseModel):
    filing_id: str | None = None
    court: str | None = None
    case_type: str | None = None
    petitioner: str | None = None
    respondents: str
    prayer: str | None = None


class FetchRunOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    source: str
    selection: str
    window_since: datetime | None
    window_until: datetime | None
    status: str
    attempts: int
    error: str | None
    records_fetched: int
    inserted: int
    updated: int
    unchanged: int
    invalid: int
    cursor_before: datetime | None
    cursor_after: datetime | None
    started_at: datetime
    finished_at: datetime | None


class IngestStatusOut(BaseModel):
    last_runs: list[FetchRunOut]
    watermark_api: datetime | None
    middleware_healthy: bool | None
    routing_service_healthy: bool | None
