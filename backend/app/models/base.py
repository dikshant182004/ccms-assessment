"""Declarative base and shared enums."""
from __future__ import annotations

import enum

from sqlalchemy.orm import DeclarativeBase


class Base(DeclarativeBase):
    pass


class UserRole(str, enum.Enum):
    DEPT_ADMIN = "DEPT_ADMIN"      # nodal officer of a department
    SECTION_ASO = "SECTION_ASO"    # assistant section officer
    CCMS_CELL = "CCMS_CELL"        # CCMS cell (NIC) staff


class CaseStatus(str, enum.Enum):
    """Operational lifecycle of a canonical case.

    RECEIVED                  record ingested into CCMS
    NOT_DECIDED               routing rules could not identify a department
    AWAITING_REVIEW           flagged for human review (ambiguity/conflict)
    WITH_DEPARTMENT           routed, waiting for the nodal officer
    WITH_ASO                  assigned to a section ASO
    REJECTED_REASSIGNMENT_REQUIRED   section said "not our subject"
    WITH_LAW_OFFICER          draft counter sent for vetting
    VETTED                    law officer approved the draft
    SECRETARY_APPROVED        Secretary approved the final counter
    COUNTER_FILED             counter affidavit filed in court
    """

    RECEIVED = "RECEIVED"
    NOT_DECIDED = "NOT_DECIDED"
    AWAITING_REVIEW = "AWAITING_REVIEW"
    WITH_DEPARTMENT = "WITH_DEPARTMENT"
    WITH_ASO = "WITH_ASO"
    REJECTED_REASSIGNMENT_REQUIRED = "REJECTED_REASSIGNMENT_REQUIRED"
    WITH_LAW_OFFICER = "WITH_LAW_OFFICER"
    VETTED = "VETTED"
    SECRETARY_APPROVED = "SECRETARY_APPROVED"
    COUNTER_FILED = "COUNTER_FILED"


class RoutingSource(str, enum.Enum):
    AUTO_RULES = "AUTO_RULES"  # deterministic respondent rules at ingest
    ML = "ML"                  # e-filing ML service
    LEGACY = "LEGACY"          # carried over from the legacy CCMS record
    MANUAL = "MANUAL"          # routed by hand (CCMS cell / nodal officer)
    SYSTEM = "SYSTEM"


class AssignmentStatus(str, enum.Enum):
    ACTIVE = "ACTIVE"
    RELEASED = "RELEASED"


class FetchRunStatus(str, enum.Enum):
    SUCCESS = "SUCCESS"
    FAILED = "FAILED"
    SKIPPED_CONCURRENT = "SKIPPED_CONCURRENT"


class IngestSourceKind(str, enum.Enum):
    API = "API"
    CSV = "CSV"
