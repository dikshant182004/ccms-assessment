"""Case workflow: nodal-officer actions, ASO assignment, status transitions.

Rules enforced here (see findings.md):

* at most ONE active ASO assignment per case - enforced by a partial unique
  index AND checked here, so a duplicate assignment (the CONT P/1864/2026
  failure, ticket T-102) cannot happen;
* a rejection ("not our subject") never makes a case disappear: it returns to
  the nodal officer's review queue with a visible flag;
* every transition is recorded in case_events with actor and timestamp.
"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.models import (
    AsoAssignment,
    AssignmentStatus,
    Case,
    CaseEvent,
    CaseStatus,
    Department,
    RoutingSource,
    User,
    UserRole,
)

from app.util import utcnow

# milestone -> (case column set on transition, allowed source statuses)
MILESTONES: dict[str, tuple[str, frozenset[CaseStatus]]] = {
    "sent_for_vetting": ("sent_for_vetting_at", frozenset({CaseStatus.WITH_ASO})),
    "lo_returned": ("lo_returned_at", frozenset({CaseStatus.WITH_LAW_OFFICER})),
    "vetted": ("vetted_at", frozenset({CaseStatus.WITH_LAW_OFFICER})),
    "secretary_approved": ("secretary_approved_at", frozenset({CaseStatus.VETTED})),
    "ca_filed": ("ca_filed_at", frozenset({CaseStatus.SECRETARY_APPROVED})),
}

# status the case moves to after the milestone (lo_returned goes back to ASO)
MILESTONE_NEXT_STATUS = {
    "sent_for_vetting": CaseStatus.WITH_LAW_OFFICER,
    "lo_returned": CaseStatus.WITH_ASO,
    "vetted": CaseStatus.VETTED,
    "secretary_approved": CaseStatus.SECRETARY_APPROVED,
    "ca_filed": CaseStatus.COUNTER_FILED,
}

# an ASO can only be assigned while the case waits for the department (fresh)
# or waits for reassignment after a rejection - never once work has begun
ASSIGNABLE_STATUSES = frozenset(
    {CaseStatus.WITH_DEPARTMENT, CaseStatus.REJECTED_REASSIGNMENT_REQUIRED}
)


class WorkflowError(Exception):
    """Raised when a transition is not allowed."""


def _sv(status) -> str:
    """Enum or plain string -> string (columns read back as plain strings)."""
    return getattr(status, "value", status)


def _get_case(session: Session, case_id: int) -> Case:
    case = session.get(Case, case_id)
    if case is None:
        raise WorkflowError(f"case {case_id} not found")
    return case


def _log_event(session: Session, case: Case, event_type: str, actor: str, detail: dict) -> None:
    session.add(CaseEvent(case_id=case.id, event_type=event_type, actor=actor, detail=detail))


# ---------------------------------------------------------------------------


def assign_aso(
    session: Session,
    case_id: int,
    aso_user_id: str,
    actor: str,
    *,
    assigned_at: datetime | None = None,
    source: str = "MANUAL",
) -> AsoAssignment:
    """Nodal officer approves the case and assigns a section ASO.

    Raises WorkflowError if the ASO does not belong to the case's routed
    department, or if the case already has an active assignment (the legacy
    system allowed exactly that - two officers drafted the same counter).
    """
    case = _get_case(session, case_id)
    aso = session.get(User, aso_user_id)
    if aso is None or aso.role != UserRole.SECTION_ASO:
        raise WorkflowError(f"{aso_user_id} is not a section ASO")
    if case.routed_department_id is None:
        raise WorkflowError("case is not routed to a department yet")
    if aso.department_id != case.routed_department_id:
        dept = session.get(Department, case.routed_department_id)
        raise WorkflowError(
            f"ASO {aso_user_id} does not belong to {dept.name}; "
            "assign an ASO of the routed department"
        )

    active = session.execute(
        select(AsoAssignment).where(
            AsoAssignment.case_id == case.id,
            AsoAssignment.status == AssignmentStatus.ACTIVE,
        )
    ).scalar_one_or_none()
    if active is not None:
        raise WorkflowError(
            f"case {case.case_no} already has an active assignment "
            f"({active.aso_user_id} since {active.assigned_at}); "
            "reassign requires rejecting or releasing it first"
        )
    if case.status not in ASSIGNABLE_STATUSES:
        raise WorkflowError(
            f"case {case.case_no} is {_sv(case.status)}; an ASO can only be "
            "assigned while the case waits for the department "
            "(WITH_DEPARTMENT) or after a rejection "
            "(REJECTED_REASSIGNMENT_REQUIRED)"
        )

    now = assigned_at or utcnow()
    assignment = AsoAssignment(
        case_id=case.id,
        aso_user_id=aso_user_id,
        assigned_by=actor,
        assigned_at=now,
        status=AssignmentStatus.ACTIVE,
        source=source,
    )
    session.add(assignment)
    case.status = CaseStatus.WITH_ASO
    if case.admin_actioned_at is None:
        case.admin_actioned_at = now  # nodal officer approved & forwarded
    _log_event(
        session, case, "ASO_ASSIGNED", actor,
        {"aso_user_id": aso_user_id, "status_after": CaseStatus.WITH_ASO.value},
    )
    session.flush()
    return assignment


def reject_case(
    session: Session,
    case_id: int,
    actor: str,
    reason: str,
    *,
    rejected_at: datetime | None = None,
) -> Case:
    """ASO rejects the case as "not our subject".

    The active assignment is released, the case moves to
    REJECTED_REASSIGNMENT_REQUIRED and becomes visible in the nodal review
    queue. It can never sink into an unmonitored menu (ticket T-106).
    """
    if not reason or not reason.strip():
        raise WorkflowError("a rejection reason is required")
    case = _get_case(session, case_id)
    active = session.execute(
        select(AsoAssignment).where(
            AsoAssignment.case_id == case.id,
            AsoAssignment.status == AssignmentStatus.ACTIVE,
        )
    ).scalar_one_or_none()
    if active is None:
        raise WorkflowError("case has no active ASO assignment to reject")
    now = rejected_at or utcnow()
    active.status = AssignmentStatus.RELEASED
    active.released_at = now
    active.release_reason = reason.strip()
    case.status = CaseStatus.REJECTED_REASSIGNMENT_REQUIRED
    _log_event(session, case, "ASO_REJECTED", actor, {"reason": reason.strip()})
    session.flush()
    return case


def route_manually(
    session: Session,
    case_id: int,
    department_name: str,
    actor: str,
    *,
    routed_at: datetime | None = None,
) -> Case:
    """CCMS cell routes (or re-routes) a case by hand and clears review flags."""
    case = _get_case(session, case_id)
    dept = session.execute(
        select(Department).where(Department.name == department_name)
    ).scalar_one_or_none()
    if dept is None:
        raise WorkflowError(f"unknown department: {department_name}")
    if case.status == CaseStatus.COUNTER_FILED:
        raise WorkflowError(
            f"case {case.case_no} is already counter-filed; its routing is final"
        )
    active = session.execute(
        select(AsoAssignment).where(
            AsoAssignment.case_id == case.id,
            AsoAssignment.status == AssignmentStatus.ACTIVE,
        )
    ).scalar_one_or_none()
    if active is not None and active.aso.department_id != dept.id:
        raise WorkflowError(
            "case has an active ASO assignment in another department; "
            "release it before re-routing"
        )
    now = routed_at or utcnow()
    old = case.routed_department.name if case.routed_department else None
    case.routed_department_id = dept.id
    case.routed_at = now
    case.routed_by = actor
    case.routing_source = RoutingSource.MANUAL
    case.routing_reason = f"routed manually by {actor}"
    case.needs_review = False
    case.review_reason = None
    if case.status in (CaseStatus.RECEIVED, CaseStatus.NOT_DECIDED, CaseStatus.AWAITING_REVIEW):
        case.status = CaseStatus.WITH_DEPARTMENT
    _log_event(
        session, case, "ROUTED_MANUAL", actor,
        {"department": dept.name, "previous": old},
    )
    session.flush()
    return case


def advance_milestone(
    session: Session,
    case_id: int,
    milestone: str,
    actor: str,
    *,
    at: datetime | None = None,
) -> Case:
    """Record a workflow milestone (sent_for_vetting, vetted, ca_filed, ...)."""
    if milestone not in MILESTONES:
        raise WorkflowError(
            f"unknown milestone {milestone!r}; expected one of {sorted(MILESTONES)}"
        )
    column, allowed = MILESTONES[milestone]
    case = _get_case(session, case_id)
    if case.status not in allowed:
        raise WorkflowError(
            f"milestone {milestone} requires status "
            f"{' or '.join(s.value for s in allowed)}; case is {_sv(case.status)}"
        )
    now = at or utcnow()
    setattr(case, column, now)
    case.status = MILESTONE_NEXT_STATUS[milestone]
    _log_event(session, case, milestone.upper(), actor, {"status_after": _sv(case.status)})
    session.flush()
    return case


# ---------------------------------------------------------------------------


def nodal_review_queue(session: Session, department_name: str) -> list[Case]:
    """Cases a nodal officer must look at: new routed cases + rejected ones."""
    dept = session.execute(
        select(Department).where(Department.name == department_name)
    ).scalar_one_or_none()
    if dept is None:
        return []
    return list(
        session.execute(
            select(Case)
            .options(selectinload(Case.assignments), selectinload(Case.routed_department))
            .where(
                Case.routed_department_id == dept.id,
                Case.status.in_(
                    [CaseStatus.WITH_DEPARTMENT, CaseStatus.REJECTED_REASSIGNMENT_REQUIRED]
                ),
            )
            .order_by(Case.first_hearing_date.asc().nullslast(), Case.received_at)
        ).scalars()
    )


def review_queue(session: Session) -> list[Case]:
    """Cases flagged for human review (unrouted/ambiguous/legacy conflicts)."""
    return list(
        session.execute(
            select(Case)
            .options(selectinload(Case.assignments), selectinload(Case.routed_department))
            .where(Case.needs_review.is_(True))
            .order_by(Case.received_at)
        ).scalars()
    )
