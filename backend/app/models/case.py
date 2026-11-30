"""Canonical case, proceedings, events, assignments and the legacy staging table.

Identity decisions (see findings.md for the evidence):

* ``cases`` holds exactly one canonical row per CNR. Re-deliveries of the same
  CNR never create a second canonical case.
* One CNR can contain several distinct proceedings (a WP and its WMP share a
  CNR - 993 CNRs in the supplied feed do). Every proceeding is preserved in
  ``case_proceedings`` keyed by ``(cnr, sr_no)``; the canonical row carries the
  *main* proceeding (non-WMP preferred). Nothing is discarded or merged away.
* Exactly one ACTIVE ASO assignment per case, enforced by a partial unique
  index; conflicts found in legacy data are flagged for review instead of
  being silently discarded.
"""
from __future__ import annotations

from datetime import date, datetime
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import AssignmentStatus, Base, CaseStatus, RoutingSource


class Case(Base):
    __tablename__ = "cases"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    # CNR is the unique identity of a canonical case - never case_no.
    cnr: Mapped[str] = mapped_column(String(32), unique=True, nullable=False, index=True)

    # --- source fields (safe to refresh on re-delivery) --------------------
    court: Mapped[str] = mapped_column(String(64), nullable=False)
    petitioner_name: Mapped[str] = mapped_column(Text, nullable=False)  # full UTF-8, never truncated
    respondents: Mapped[str] = mapped_column(Text, nullable=False)      # original string preserved
    # main proceeding, denormalized onto the canonical row
    sr_no: Mapped[str] = mapped_column(String(32), nullable=False)
    case_no: Mapped[str] = mapped_column(String(64), nullable=False)
    case_type: Mapped[str] = mapped_column(String(16), nullable=False)
    first_hearing_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    ca_due_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    marked_government_case_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=False), nullable=True)
    source_created_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=False), nullable=True)
    source_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=False), nullable=True)

    # --- ingestion bookkeeping ---------------------------------------------
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=False), nullable=False)
    received_via: Mapped[str] = mapped_column(String(32), nullable=False)  # AUTO_FETCH | MANUAL_SYNC | BACKFILL
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    # --- routing ------------------------------------------------------------
    routed_department_id: Mapped[int | None] = mapped_column(
        ForeignKey("departments.id", ondelete="SET NULL"), nullable=True, index=True
    )
    routed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=False), nullable=True)
    routed_by: Mapped[str | None] = mapped_column(String(32), nullable=True)
    routing_source: Mapped[RoutingSource | None] = mapped_column(String(32), nullable=True)
    routing_reason: Mapped[str | None] = mapped_column(Text, nullable=True)

    # --- human review ---------------------------------------------------------
    needs_review: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    review_reason: Mapped[str | None] = mapped_column(String(200), nullable=True)

    # --- workflow (NEVER overwritten by re-delivery of source records) -------
    status: Mapped[CaseStatus] = mapped_column(String(64), nullable=False, default=CaseStatus.RECEIVED, index=True)
    admin_actioned_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=False), nullable=True)
    sent_for_vetting_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=False), nullable=True)
    lo_returned_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=False), nullable=True)
    vetted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=False), nullable=True)
    secretary_approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=False), nullable=True)
    ca_filed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=False), nullable=True)

    routed_department = relationship("Department", backref="cases")
    proceedings = relationship(
        "CaseProceeding", back_populates="case", cascade="all, delete-orphan", order_by="CaseProceeding.registered_sr_at"
    )
    events = relationship(
        "CaseEvent", back_populates="case", cascade="all, delete-orphan", order_by="CaseEvent.created_at"
    )
    assignments = relationship(
        "AsoAssignment", back_populates="case", cascade="all, delete-orphan"
    )

    @property
    def active_assignment(self) -> "AsoAssignment | None":
        return next((a for a in self.assignments if a.status == AssignmentStatus.ACTIVE), None)

    @property
    def aso_user_id(self) -> str | None:
        a = self.active_assignment
        return a.aso_user_id if a else None

    def __repr__(self) -> str:  # pragma: no cover - debug helper
        status = getattr(self.status, "value", self.status)
        return f"<Case {self.id} {self.cnr} {self.case_no} {status}>"


class CaseProceeding(Base):
    """A distinct proceeding inside a CNR (WP, its WMP, ...), keyed by (cnr, sr_no).

    ``case_no`` can start as the scrutiny number ``SR/...`` and later become the
    regular number ``WP/...``; sr_no stays stable, so it is the upsert key.
    """

    __tablename__ = "case_proceedings"
    __table_args__ = (UniqueConstraint("cnr", "sr_no", name="uq_proceeding_cnr_srno"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    case_id: Mapped[int] = mapped_column(ForeignKey("cases.id", ondelete="CASCADE"), nullable=False, index=True)
    cnr: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    sr_no: Mapped[str] = mapped_column(String(32), nullable=False)
    case_no: Mapped[str] = mapped_column(String(64), nullable=False)
    case_type: Mapped[str] = mapped_column(String(16), nullable=False)
    is_main: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    first_hearing_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    # original string from the feed, preserved for audit
    raw_first_hearing_date: Mapped[str | None] = mapped_column(String(32), nullable=True)
    efiled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=False), nullable=True)
    registered_sr_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=False), nullable=True)
    cnr_issued_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=False), nullable=True)
    marked_government_case_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=False), nullable=True)
    source_created_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=False), nullable=True)
    source_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=False), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    case = relationship("Case", back_populates="proceedings")


class CaseEvent(Base):
    """Audit trail: every status change and routing decision lands here."""

    __tablename__ = "case_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    case_id: Mapped[int] = mapped_column(ForeignKey("cases.id", ondelete="CASCADE"), nullable=False, index=True)
    event_type: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    # user id ("U1093") or "SYSTEM"
    actor: Mapped[str | None] = mapped_column(String(32), nullable=True)
    detail: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False, index=True
    )

    case = relationship("Case", back_populates="events")


class AsoAssignment(Base):
    """ASO assignment history. At most one ACTIVE row per case (partial unique index)."""

    __tablename__ = "aso_assignments"
    __table_args__ = (
        Index(
            "uq_aso_active_per_case",
            "case_id",
            unique=True,
            postgresql_where=text("status = 'ACTIVE'"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    case_id: Mapped[int] = mapped_column(ForeignKey("cases.id", ondelete="CASCADE"), nullable=False, index=True)
    aso_user_id: Mapped[str] = mapped_column(ForeignKey("users.user_id", ondelete="RESTRICT"), nullable=False, index=True)
    assigned_by: Mapped[str | None] = mapped_column(String(32), nullable=True)
    assigned_at: Mapped[datetime] = mapped_column(DateTime(timezone=False), nullable=False)
    released_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=False), nullable=True)
    status: Mapped[AssignmentStatus] = mapped_column(String(16), nullable=False, default=AssignmentStatus.ACTIVE)
    # AUTO (legacy import) | SYSTEM | user id
    source: Mapped[str | None] = mapped_column(String(32), nullable=True)
    release_reason: Mapped[str | None] = mapped_column(Text, nullable=True)

    case = relationship("Case", back_populates="assignments")


class LegacyCcmsCase(Base):
    """Verbatim staging row for every legacy CCMS record (data/ccms_cases.csv).

    All 6,528 rows are preserved exactly as received; a canonical_case_id links
    each row to the canonical case, and ``conflict`` flags rows involved in a
    conflicting legacy ASO assignment (see findings.md).
    """

    __tablename__ = "legacy_ccms_cases"

    case_id: Mapped[int] = mapped_column(Integer, primary_key=True)  # original CCMS case_id
    cnr: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    case_no: Mapped[str] = mapped_column(String(64), nullable=False)
    case_type: Mapped[str] = mapped_column(String(16), nullable=True)
    court: Mapped[str] = mapped_column(String(64), nullable=True)
    petitioner_name: Mapped[str] = mapped_column(Text, nullable=True)
    respondents: Mapped[str] = mapped_column(Text, nullable=True)
    received_at: Mapped[str | None] = mapped_column(String(32), nullable=True)
    received_via: Mapped[str | None] = mapped_column(String(32), nullable=True)
    routed_department: Mapped[str | None] = mapped_column(String(200), nullable=True)
    routed_by: Mapped[str | None] = mapped_column(String(32), nullable=True)
    routed_at: Mapped[str | None] = mapped_column(String(32), nullable=True)
    admin_actioned_at: Mapped[str | None] = mapped_column(String(32), nullable=True)
    aso_user_id: Mapped[str | None] = mapped_column(String(16), nullable=True)
    aso_assigned_at: Mapped[str | None] = mapped_column(String(32), nullable=True)
    aso_first_viewed_at: Mapped[str | None] = mapped_column(String(32), nullable=True)
    rejected_by_section_at: Mapped[str | None] = mapped_column(String(32), nullable=True)
    reassigned_at: Mapped[str | None] = mapped_column(String(32), nullable=True)
    sent_for_vetting_at: Mapped[str | None] = mapped_column(String(32), nullable=True)
    lo_returned_at: Mapped[str | None] = mapped_column(String(32), nullable=True)
    vetted_at: Mapped[str | None] = mapped_column(String(32), nullable=True)
    secretary_approved_at: Mapped[str | None] = mapped_column(String(32), nullable=True)
    ca_filed_at: Mapped[str | None] = mapped_column(String(32), nullable=True)
    first_hearing_date: Mapped[str | None] = mapped_column(String(16), nullable=True)
    ca_due_date: Mapped[str | None] = mapped_column(String(16), nullable=True)
    canonical_case_id: Mapped[int | None] = mapped_column(
        ForeignKey("cases.id", ondelete="SET NULL"), nullable=True, index=True
    )
    conflict: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    imported_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
