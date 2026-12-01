"""Case endpoints: listing, detail, workflow actions."""
from __future__ import annotations

from datetime import date

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import or_, select
from sqlalchemy.orm import Session, selectinload

from app.database import get_db
from app.models import AsoAssignment, AssignmentStatus, Case, CaseStatus, Department, User
from app.schemas.case import CaseDetailOut, CaseOut
from app.services.workflow import service as workflow
from app.services.workflow.service import WorkflowError

router = APIRouter(prefix="/api/cases", tags=["cases"])


class AssignAsoIn(BaseModel):
    aso_user_id: str


class RejectIn(BaseModel):
    reason: str


class RouteIn(BaseModel):
    department: str


class MilestoneIn(BaseModel):
    milestone: str  # sent_for_vetting | lo_returned | vetted | secretary_approved | ca_filed


def acting_user(
    db: Session = Depends(get_db),
    x_acting_user: str | None = Header(default=None, alias="X-Acting-User"),
) -> str:
    """Demo auth: the acting user is taken from the X-Acting-User header.

    A full login (OTP flow) arrives with the frontend milestone; the header is
    validated against the users table so every event has a real actor.
    """
    if x_acting_user is None:
        return "SYSTEM"
    user = db.get(User, x_acting_user)
    if user is None:
        raise HTTPException(status_code=401, detail=f"unknown user {x_acting_user}")
    return user.user_id


def _case_or_404(db: Session, case_id: int) -> Case:
    case = db.get(Case, case_id)
    if case is None:
        raise HTTPException(status_code=404, detail=f"case {case_id} not found")
    return case


@router.get("", response_model=list[CaseOut])
def list_cases(
    status: str | None = None,
    department: str | None = None,
    needs_review: bool | None = None,
    hearing_from: date | None = None,
    hearing_to: date | None = None,
    q: str | None = None,
    assigned_to: str | None = Query(default=None, min_length=1, max_length=16),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=500),
    db: Session = Depends(get_db),
):
    stmt = select(Case).options(selectinload(Case.assignments), selectinload(Case.routed_department))
    if status:
        try:
            CaseStatus(status)
        except ValueError:
            raise HTTPException(status_code=422, detail=f"unknown status {status!r}")
        stmt = stmt.where(Case.status == status)
    if department:
        stmt = stmt.join(Department, Case.routed_department_id == Department.id).where(
            Department.name == department
        )
    if needs_review is not None:
        stmt = stmt.where(Case.needs_review.is_(needs_review))
    if assigned_to:
        stmt = stmt.where(
            Case.id.in_(
                select(AsoAssignment.case_id).where(
                    AsoAssignment.aso_user_id == assigned_to,
                    AsoAssignment.status == AssignmentStatus.ACTIVE,
                )
            )
        )
    if hearing_from:
        stmt = stmt.where(Case.first_hearing_date >= hearing_from)
    if hearing_to:
        stmt = stmt.where(Case.first_hearing_date <= hearing_to)
    if q:
        like = f"%{q}%"
        stmt = stmt.where(or_(Case.case_no.ilike(like), Case.cnr.ilike(like), Case.petitioner_name.ilike(like)))
    stmt = stmt.order_by(Case.received_at.desc())
    cases = db.execute(stmt.offset((page - 1) * page_size).limit(page_size)).scalars().all()
    return [CaseOut.from_case(c) for c in cases]


@router.get("/by-cnr/{cnr}", response_model=CaseDetailOut)
def get_case_by_cnr(cnr: str, db: Session = Depends(get_db)):
    case = db.execute(select(Case).where(Case.cnr == cnr)).scalar_one_or_none()
    if case is None:
        raise HTTPException(status_code=404, detail=f"no case with CNR {cnr}")
    return CaseDetailOut.model_validate(
        CaseOut.from_case(case).model_dump()
        | {
            "proceedings": case.proceedings,
            "assignments": case.assignments,
            "events": case.events,
        }
    )


@router.get("/{case_id}", response_model=CaseDetailOut)
def get_case(case_id: int, db: Session = Depends(get_db)):
    case = _case_or_404(db, case_id)
    return CaseDetailOut.model_validate(
        CaseOut.from_case(case).model_dump()
        | {
            "proceedings": case.proceedings,
            "assignments": case.assignments,
            "events": case.events,
        }
    )


@router.post("/{case_id}/assign-aso", response_model=CaseDetailOut)
def assign_aso(case_id: int, body: AssignAsoIn, db: Session = Depends(get_db), actor: str = Depends(acting_user)):
    case = _case_or_404(db, case_id)
    try:
        workflow.assign_aso(db, case.id, body.aso_user_id, actor)
    except WorkflowError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    db.commit()
    return get_case(case_id, db)


@router.post("/{case_id}/reject", response_model=CaseDetailOut)
def reject_case(case_id: int, body: RejectIn, db: Session = Depends(get_db), actor: str = Depends(acting_user)):
    case = _case_or_404(db, case_id)
    try:
        workflow.reject_case(db, case.id, actor, body.reason)
    except WorkflowError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    db.commit()
    return get_case(case_id, db)


@router.post("/{case_id}/route", response_model=CaseDetailOut)
def route_case(case_id: int, body: RouteIn, db: Session = Depends(get_db), actor: str = Depends(acting_user)):
    case = _case_or_404(db, case_id)
    try:
        workflow.route_manually(db, case.id, body.department, actor)
    except WorkflowError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    db.commit()
    return get_case(case_id, db)


@router.post("/{case_id}/milestone", response_model=CaseDetailOut)
def record_milestone(case_id: int, body: MilestoneIn, db: Session = Depends(get_db), actor: str = Depends(acting_user)):
    case = _case_or_404(db, case_id)
    try:
        workflow.advance_milestone(db, case.id, body.milestone, actor)
    except WorkflowError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    db.commit()
    return get_case(case_id, db)
