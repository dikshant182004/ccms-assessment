"""Workflow tests: assignment, duplicate-assignment prevention (T-102),
rejection returning to the nodal review queue (T-106), reassignment,
milestones and audit history."""
from __future__ import annotations

from datetime import datetime

import pytest
from sqlalchemy import select

from app.models import (
    AsoAssignment,
    Case,
    CaseStatus,
    Department,
    User,
    UserRole,
)
from app.services.ingestion.ingestor import Ingestor
from app.services.workflow import service as workflow
from app.services.workflow.service import WorkflowError
from conftest import FakeSource, make_record

from app.config import Settings

SETTINGS = Settings(ingest_overlap_minutes=0)


@pytest.fixture()
def school_case(db):
    """One ingested case routed to School Education."""
    source = FakeSource([make_record()])
    Ingestor(db, source, settings=SETTINGS).run(until=datetime(2026, 11, 20, 12, 0))
    with db() as s:
        case = s.execute(select(Case)).scalar_one()
        dept = s.execute(select(Department).where(Department.name == "School Education")).scalar_one()
        assert case.routed_department_id == dept.id
        yield case.id
    # per-test isolation handled by the db fixture


def _school_aso_ids(db) -> list[str]:
    with db() as s:
        dept = s.execute(select(Department).where(Department.name == "School Education")).scalar_one()
        return sorted(
            u.user_id
            for u in s.execute(
                select(User).where(User.department_id == dept.id, User.role == UserRole.SECTION_ASO)
            ).scalars()
        )


def test_assign_aso_happy_path_and_admin_actioned(db, school_case):
    aso1, aso2 = _school_aso_ids(db)[:2]
    with db() as s:
        workflow.assign_aso(s, school_case, aso1, "U1101")
        s.commit()
        case = s.get(Case, school_case)
        assert case.status == CaseStatus.WITH_ASO
        assert case.aso_user_id == aso1
        assert case.admin_actioned_at is not None, "nodal officer approval timestamp must be set"
        events = [e.event_type for e in case.events]
        assert "ASO_ASSIGNED" in events


def test_duplicate_active_assignment_is_prevented(db, school_case):
    """T-102 (CONT P/1864/2026): two ASOs must never hold the same case."""
    aso1, aso2 = _school_aso_ids(db)[:2]
    with db() as s:
        workflow.assign_aso(s, school_case, aso1, "U1101")
        s.commit()
    with db() as s:
        with pytest.raises(WorkflowError, match="active assignment"):
            workflow.assign_aso(s, school_case, aso2, "U1101")
        s.rollback()

    # service-level guard ...
    with db() as s:
        case = s.get(Case, school_case)
        assert case.aso_user_id == aso1
    # ... AND the database-level partial unique index (belt and braces)
    with db() as s:
        case = s.get(Case, school_case)
        dup = AsoAssignment(
            case_id=case.id, aso_user_id=_school_aso_ids(db)[1],
            assigned_at=case.received_at, status="ACTIVE",
        )
        s.add(dup)
        with pytest.raises(Exception, match="uq_aso_active_per_case|duplicate key"):
            s.commit()
        s.rollback()


def test_aso_must_belong_to_routed_department(db, school_case):
    with db() as s:
        other_dept_aso = s.execute(
            select(User).where(User.role == UserRole.SECTION_ASO, User.department_id != Case_routed_dept(s, school_case))
        ).scalars().first()
        if other_dept_aso is None:
            pytest.skip("no cross-department ASO in seed data")
        with pytest.raises(WorkflowError, match="does not belong"):
            workflow.assign_aso(s, school_case, other_dept_aso.user_id, "U1101")
        s.rollback()


def Case_routed_dept(s, case_id):
    case = s.get(Case, case_id)
    return case.routed_department_id


def test_rejection_returns_case_to_nodal_review_queue(db, school_case):
    """T-106 (WP/30456/2026): a rejected case must not disappear."""
    aso1 = _school_aso_ids(db)[0]
    with db() as s:
        workflow.assign_aso(s, school_case, aso1, "U1101")
        s.commit()
    with db() as s:
        workflow.reject_case(s, school_case, "U1101", reason="not our subject - service matter")
        s.commit()
        case = s.get(Case, school_case)
        assert case.status == CaseStatus.REJECTED_REASSIGNMENT_REQUIRED
        assert case.aso_user_id is None, "released assignment must free the case"
        # the rejection is visible in the nodal review queue...
        queue = workflow.nodal_review_queue(s, "School Education")
        assert any(c.id == school_case for c in queue)
        # ...and nothing was deleted: the released assignment stays in history
        assignments = s.execute(select(AsoAssignment)).scalars().all()
        assert len(assignments) == 1 and assignments[0].status == "RELEASED"
        assert "not our subject" in assignments[0].release_reason
        events = [(e.event_type, e.actor) for e in case.events]
        assert ("ASO_REJECTED", "U1101") in events


def test_reassign_after_rejection(db, school_case):
    aso1, aso2 = _school_aso_ids(db)[:2]
    with db() as s:
        workflow.assign_aso(s, school_case, aso1, "U1101")
        s.commit()
    with db() as s:
        workflow.reject_case(s, school_case, aso1, "not our subject")
        s.commit()
    with db() as s:
        workflow.assign_aso(s, school_case, aso2, "U1101")
        s.commit()
        case = s.get(Case, school_case)
        assert case.status == CaseStatus.WITH_ASO
        assert case.aso_user_id == aso2
        active = [a for a in case.assignments if a.status == "ACTIVE"]
        assert len(active) == 1
        all_assignments = s.execute(select(AsoAssignment)).scalars().all()
        assert len(all_assignments) == 2  # full history kept


def test_milestone_walkthrough_to_counter_filed(db, school_case):
    aso1 = _school_aso_ids(db)[0]
    with db() as s:
        workflow.assign_aso(s, school_case, aso1, "U1101")
        s.commit()
    steps = [
        ("sent_for_vetting", CaseStatus.WITH_LAW_OFFICER),
        ("vetted", CaseStatus.VETTED),
        ("secretary_approved", CaseStatus.SECRETARY_APPROVED),
        ("ca_filed", CaseStatus.COUNTER_FILED),
    ]
    with db() as s:
        for milestone, expected_status in steps:
            workflow.advance_milestone(s, school_case, milestone, aso1)
            s.commit()
            case = s.get(Case, school_case)
            assert case.status == expected_status
            assert getattr(case, f"{milestone}_at") is not None
        events = [e.event_type for e in case.events]
        for expected in ("ASO_ASSIGNED", "SENT_FOR_VETTING", "VETTED", "SECRETARY_APPROVED", "CA_FILED"):
            assert expected in events


def test_illegal_transitions_are_rejected(db, school_case):
    with db() as s:
        with pytest.raises(WorkflowError, match="requires status"):
            workflow.advance_milestone(s, school_case, "ca_filed", "U1101")
        s.rollback()
        with pytest.raises(WorkflowError, match="unknown milestone"):
            workflow.advance_milestone(s, school_case, "teleported", "U1101")
        s.rollback()
        with pytest.raises(WorkflowError, match="reason is required"):
            workflow.reject_case(s, school_case, "U1101", "   ")
        s.rollback()


def test_manual_routing_clears_review_flag(db):
    """The CCMS cell routes a Not-Decided case by hand; it becomes actionable."""
    from app.services.ingestion.ingestor import Ingestor as I

    source = FakeSource([make_record(respondents="R-1 The Executive Engineer, Mystery Board, Hosur")])
    I(db, source, settings=SETTINGS).run(until=datetime(2026, 11, 20, 12, 0))
    with db() as s:
        case = s.execute(select(Case)).scalar_one()
        assert case.status == CaseStatus.NOT_DECIDED and case.needs_review
        review = workflow.review_queue(s)
        assert any(c.id == case.id for c in review)
        workflow.route_manually(s, case.id, "Public Works", "U9999")
        s.commit()
        case = s.get(Case, case.id)
        assert case.status == CaseStatus.WITH_DEPARTMENT
        assert case.needs_review is False
        events = [e.event_type for e in case.events]
        assert "ROUTED_MANUAL" in events


def _walk_to_counter_filed(db, school_case, aso_id):
    with db() as s:
        workflow.assign_aso(s, school_case, aso_id, "U1101")
        for milestone in ("sent_for_vetting", "vetted", "secretary_approved", "ca_filed"):
            workflow.advance_milestone(s, school_case, milestone, aso_id)
        s.commit()


def test_assignment_rejected_after_counter_filed(db, school_case):
    """A case past assignment (counter filed, no active assignment left - the
    legacy-data shape) must never move back to WITH_ASO."""
    from app.models import AssignmentStatus

    aso1, aso2 = _school_aso_ids(db)[:2]
    _walk_to_counter_filed(db, school_case, aso1)
    with db() as s:
        active = s.execute(
            select(AsoAssignment).where(
                AsoAssignment.case_id == school_case,
                AsoAssignment.status == AssignmentStatus.ACTIVE,
            )
        ).scalar_one()
        active.status = AssignmentStatus.RELEASED  # as legacy filed cases look
        s.commit()
        case = s.get(Case, school_case)
        assert case.status == CaseStatus.COUNTER_FILED
        with pytest.raises(WorkflowError, match="COUNTER_FILED"):
            workflow.assign_aso(s, school_case, aso2, "U1101")
        s.rollback()


def test_manual_rerouting_rejected_after_filing(db, school_case):
    """Once the counter is filed, the case's routing is final."""
    aso1 = _school_aso_ids(db)[0]
    _walk_to_counter_filed(db, school_case, aso1)
    with db() as s:
        case = s.get(Case, school_case)
        assert case.status == CaseStatus.COUNTER_FILED
        routed_before = case.routed_department_id
        with pytest.raises(WorkflowError, match="counter-filed"):
            workflow.route_manually(s, school_case, "Public Works", "U9999")
        s.rollback()
        case = s.get(Case, school_case)
        assert case.routed_department_id == routed_before
