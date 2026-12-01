"""Department and review-queue endpoints."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import Case, CaseStatus, Department, DepartmentAlias, User, UserRole
from app.schemas.case import CaseOut, UserOut
from app.services.workflow import service as workflow

router = APIRouter(prefix="/api", tags=["departments"])


class DepartmentOutWithCounts(BaseModel):
    id: int
    name: str
    aliases: list[str]
    total_cases: int
    open_cases: int


@router.get("/departments", response_model=list[DepartmentOutWithCounts])
def list_departments(db: Session = Depends(get_db)):
    out = []
    counts = dict(
        db.execute(
            select(Case.routed_department_id, func.count(Case.id)).group_by(Case.routed_department_id)
        ).all()
    )
    open_counts = dict(
        db.execute(
            select(Case.routed_department_id, func.count(Case.id))
            .where(Case.status != CaseStatus.COUNTER_FILED)
            .group_by(Case.routed_department_id)
        ).all()
    )
    for dept in db.execute(select(Department).order_by(Department.name)).scalars():
        out.append(
            DepartmentOutWithCounts(
                id=dept.id,
                name=dept.name,
                aliases=[a.alias for a in dept.aliases],
                total_cases=counts.get(dept.id, 0),
                open_cases=open_counts.get(dept.id, 0),
            )
        )
    return out


@router.get("/departments/{name}/queue", response_model=list[CaseOut])
def department_queue(name: str, db: Session = Depends(get_db)):
    """Nodal-officer view: routed-but-unactioned cases + rejected ones waiting for reassignment."""
    dept = db.execute(select(Department).where(Department.name == name)).scalar_one_or_none()
    if dept is None:
        # an unknown department must not look like an empty queue
        raise HTTPException(status_code=404, detail=f"unknown department {name!r}")
    return [CaseOut.from_case(c) for c in workflow.nodal_review_queue(db, name)]


@router.get("/departments/{name}/cases", response_model=list[CaseOut])
def department_cases(
    name: str,
    status: str | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=100, ge=1, le=500),
    db: Session = Depends(get_db),
):
    dept = db.execute(select(Department).where(Department.name == name)).scalar_one_or_none()
    if dept is None:
        raise HTTPException(status_code=404, detail=f"unknown department {name!r}")
    stmt = select(Case).where(Case.routed_department_id == dept.id)
    if status:
        try:
            CaseStatus(status)
        except ValueError:
            raise HTTPException(status_code=422, detail=f"unknown status {status!r}")
        stmt = stmt.where(Case.status == status)
    stmt = stmt.order_by(Case.received_at.desc())
    cases = db.execute(stmt.offset((page - 1) * page_size).limit(page_size)).scalars().all()
    return [CaseOut.from_case(c) for c in cases]


@router.get("/departments/{name}/asos", response_model=list[UserOut])
def department_asos(name: str, db: Session = Depends(get_db)):
    dept = db.execute(select(Department).where(Department.name == name)).scalar_one_or_none()
    if dept is None:
        raise HTTPException(status_code=404, detail=f"unknown department {name!r}")
    users = db.execute(
        select(User).where(User.department_id == dept.id, User.role == UserRole.SECTION_ASO)
    ).scalars().all()
    return list(users)


@router.get("/review/queue", response_model=list[CaseOut])
def review_queue(db: Session = Depends(get_db)):
    """Cases flagged for human review (unrouted, ambiguous, legacy conflicts)."""
    return [CaseOut.from_case(c) for c in workflow.review_queue(db)]
