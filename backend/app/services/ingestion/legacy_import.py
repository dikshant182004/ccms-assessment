"""Legacy CCMS import: stage every legacy row verbatim, merge workflow onto
canonical cases, and surface assignment conflicts instead of hiding them.

What happened in the legacy data (see findings.md):

* 6,528 legacy rows hold 4,982 distinct CNRs - 1,244 CNRs have more than one
  row, almost all of them because a WP and its WMP share a CNR or because an
  early fetch stored the scrutiny number (SR/...) and the later record stored
  the regular number (WP/...);
* CONT P/1864/2026 ended up with two ACTIVE assignments (U1145 and U1152) -
  the two officers both drafted counters (ticket T-102).

The canonical case takes its workflow from the row of the MAIN proceeding
(R-1 row matched by case_no; falls back to the earliest row). When a CNR's
legacy rows carry conflicting active ASO assignments, all conflicting rows
are kept and flagged, ONE assignment becomes active on the canonical case,
and the case is marked needs_review so a human decides - nothing is silently
discarded.
"""
from __future__ import annotations

import csv
import logging
from datetime import datetime, date
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import (
    AsoAssignment,
    AssignmentStatus,
    Case,
    CaseEvent,
    CaseStatus,
    LegacyCcmsCase,
    RoutingSource,
)

log = logging.getLogger("ccms.legacy")


def _parse_dt(value: str | None) -> datetime | None:
    if not value or not str(value).strip():
        return None
    s = str(value).strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


def _parse_date(value: str | None) -> date | None:
    if not value or not str(value).strip():
        return None
    s = str(value).strip()
    for fmt in ("%Y-%m-%d", "%d/%m/%Y"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


# legacy workflow columns mapped onto the canonical case
_WORKFLOW_FIELDS = (
    "admin_actioned_at",
    "sent_for_vetting_at",
    "lo_returned_at",
    "vetted_at",
    "secretary_approved_at",
    "ca_filed_at",
)


def _legacy_status(row: LegacyCcmsCase) -> CaseStatus:
    """Derive the workflow status of a legacy row, furthest milestone wins."""
    if row.ca_filed_at:
        return CaseStatus.COUNTER_FILED
    if row.secretary_approved_at:
        return CaseStatus.SECRETARY_APPROVED
    if row.vetted_at:
        return CaseStatus.VETTED
    if row.sent_for_vetting_at:
        return CaseStatus.WITH_LAW_OFFICER
    if row.rejected_by_section_at and not row.reassigned_at:
        return CaseStatus.REJECTED_REASSIGNMENT_REQUIRED
    if row.aso_user_id and row.aso_assigned_at:
        return CaseStatus.WITH_ASO
    if row.routed_department:
        return CaseStatus.WITH_DEPARTMENT
    return CaseStatus.NOT_DECIDED


def stage_legacy_rows(session: Session, csv_path: str | Path) -> int:
    """Load all legacy rows verbatim into legacy_ccms_cases (idempotent)."""
    with open(csv_path, encoding="utf-8", newline="") as fh:
        rows = list(csv.DictReader(fh))
    existing_ids = set(session.execute(select(LegacyCcmsCase.case_id)).scalars())
    added = 0
    for r in rows:
        cid = int(r["case_id"])
        if cid in existing_ids:
            continue
        session.add(
            LegacyCcmsCase(
                case_id=cid,
                cnr=r["cnr"],
                case_no=r["case_no"],
                case_type=r.get("case_type") or None,
                court=r.get("court") or None,
                petitioner_name=r.get("petitioner_name") or None,
                respondents=r.get("respondents") or None,
                received_at=r.get("received_at") or None,
                received_via=r.get("received_via") or None,
                routed_department=r.get("routed_department") or None,
                routed_by=r.get("routed_by") or None,
                routed_at=r.get("routed_at") or None,
                admin_actioned_at=r.get("admin_actioned_at") or None,
                aso_user_id=r.get("aso_user_id") or None,
                aso_assigned_at=r.get("aso_assigned_at") or None,
                aso_first_viewed_at=r.get("aso_first_viewed_at") or None,
                rejected_by_section_at=r.get("rejected_by_section_at") or None,
                reassigned_at=r.get("reassigned_at") or None,
                sent_for_vetting_at=r.get("sent_for_vetting_at") or None,
                lo_returned_at=r.get("lo_returned_at") or None,
                vetted_at=r.get("vetted_at") or None,
                secretary_approved_at=r.get("secretary_approved_at") or None,
                ca_filed_at=r.get("ca_filed_at") or None,
                first_hearing_date=r.get("first_hearing_date") or None,
                ca_due_date=r.get("ca_due_date") or None,
            )
        )
        added += 1
    session.flush()
    log.info("staged %d legacy rows (%d already present)", added, len(rows) - added)
    return added


def merge_legacy_workflow(session: Session) -> dict:
    """Attach legacy workflow to canonical cases; flag assignment conflicts."""
    from app.services.ingestion.ingestor import pick_main_proceeding

    stats = {
        "legacy_rows": 0,
        "linked": 0,
        "conflict_cases": 0,
        "workflow_applied": 0,
        "unrouted_legacy_filled": 0,
        "not_in_canonical": 0,
    }

    by_cnr: dict[str, list[LegacyCcmsCase]] = {}
    for row in session.execute(select(LegacyCcmsCase)).scalars():
        stats["legacy_rows"] += 1
        by_cnr.setdefault(row.cnr, []).append(row)

    for case in session.execute(select(Case)).scalars():
        rows = by_cnr.get(case.cnr)
        if not rows:
            continue
        stats["linked"] += len(rows)

        # pick the legacy row matching the canonical main proceeding, else earliest
        main = pick_main_proceeding(list(case.proceedings)) if case.proceedings else None
        chosen = None
        if main is not None:
            chosen = next((r for r in rows if r.case_no == main.case_no), None)
        if chosen is None:
            chosen = min(rows, key=lambda r: r.case_id)

        for r in rows:
            r.canonical_case_id = case.id

        # --- workflow (only if further along than what we already have) ----
        if _legacy_status(chosen).value not in (
            CaseStatus.NOT_DECIDED.value,
        ):
            for field in _WORKFLOW_FIELDS:
                legacy_value = _parse_dt(getattr(chosen, field))
                if legacy_value and getattr(case, field) is None:
                    setattr(case, field, legacy_value)
            case.status = _legacy_status(chosen)
            stats["workflow_applied"] += 1

        # keep the legacy ca_due_date (court-set deadline; the HC feed has none)
        ca_due = _parse_date(chosen.ca_due_date)
        if ca_due and case.ca_due_date is None:
            case.ca_due_date = ca_due

        # --- routing: legacy routing is the historical truth ----------------
        if chosen.routed_department and case.routed_department_id is None:
            from app.models import Department

            dept = session.execute(
                select(Department).where(Department.name == chosen.routed_department)
            ).scalar_one_or_none()
            if dept is not None:
                case.routed_department_id = dept.id
                case.routed_at = _parse_dt(chosen.routed_at) or case.received_at
                case.routed_by = chosen.routed_by
                case.routing_source = RoutingSource.LEGACY
                case.routing_reason = "carried over from legacy CCMS record"
                if case.status == CaseStatus.RECEIVED or case.status == CaseStatus.NOT_DECIDED:
                    case.status = (
                        _legacy_status(chosen)
                        if _legacy_status(chosen) != CaseStatus.NOT_DECIDED
                        else CaseStatus.WITH_DEPARTMENT
                    )
                stats["unrouted_legacy_filled"] += 1

        # --- ASO assignment with conflict detection --------------------------
        # A GENUINE conflict is the SAME proceeding (case_no) held by more than
        # one active ASO - the T-102 failure, 103 such proceedings in the data.
        # A WP and its WMP held by different ASOs is NOT a conflict: they are
        # separate proceedings; the canonical case follows the main proceeding.
        def _is_active(r: LegacyCcmsCase) -> bool:
            return bool(
                r.aso_user_id
                and r.aso_assigned_at
                and not (r.rejected_by_section_at and not r.reassigned_at)
                and not r.reassigned_at
            )

        active_rows = [r for r in rows if _is_active(r)]
        asos_by_proceeding: dict[str, set[str]] = {}
        for r in active_rows:
            asos_by_proceeding.setdefault(r.case_no, set()).add(r.aso_user_id)
        conflicting_proceedings = {cn for cn, asos in asos_by_proceeding.items() if len(asos) > 1}

        chosen_active = _is_active(chosen)
        main_active = [r for r in active_rows if r.case_no == chosen.case_no]
        if chosen_active:
            aso = chosen.aso_user_id
        elif main_active:
            aso = min(r.aso_user_id for r in main_active)  # deterministic pick
        elif active_rows:
            aso = min(r.aso_user_id for r in active_rows)
        else:
            aso = None

        conflict = bool(conflicting_proceedings)
        conflicting_asos: list[str] = sorted(
            {
                a
                for cn in conflicting_proceedings
                for a in asos_by_proceeding.get(cn, set())
                if a != aso
            }
        )
        if conflict:
            stats["conflict_cases"] += 1
            case.needs_review = True
            case.review_reason = "CONFLICTING_LEGACY_ASSIGNMENTS"
            for r in rows:
                if (
                    r.case_no in conflicting_proceedings
                    and r.aso_user_id
                    and r.aso_user_id != aso
                ):
                    r.conflict = True

        if aso:
            already = session.execute(
                select(AsoAssignment).where(
                    AsoAssignment.case_id == case.id,
                    AsoAssignment.status == AssignmentStatus.ACTIVE,
                )
            ).scalar_one_or_none()
            if already is None:
                session.add(
                    AsoAssignment(
                        case_id=case.id,
                        aso_user_id=aso,
                        assigned_by=chosen.routed_by or "LEGACY_IMPORT",
                        assigned_at=_parse_dt(chosen.aso_assigned_at) or case.received_at,
                        status=AssignmentStatus.ACTIVE,
                        source="LEGACY",
                    )
                )
                if (
                    case.status
                    not in (
                        CaseStatus.COUNTER_FILED,
                        CaseStatus.SECRETARY_APPROVED,
                        CaseStatus.VETTED,
                        CaseStatus.WITH_LAW_OFFICER,
                    )
                    and case.admin_actioned_at is None
                ):
                    case.admin_actioned_at = _parse_dt(chosen.admin_actioned_at)
                session.add(
                    CaseEvent(
                        case_id=case.id,
                        event_type="LEGACY_IMPORTED",
                        actor="SYSTEM",
                        detail={
                            "legacy_case_ids": [r.case_id for r in rows],
                            "active_aso": aso,
                            "conflicting_asos": conflicting_asos,
                        },
                    )
                )

    # legacy rows with no canonical case (should be none once HC data imported)
    session.flush()
    stats["not_in_canonical"] = sum(1 for row in session.execute(select(LegacyCcmsCase)).scalars() if row.canonical_case_id is None)
    return stats
