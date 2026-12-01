"""Department and review-queue endpoints."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from app.database import get_db
from app.models import AsoAssignment, AssignmentStatus, Case, CaseEvent, CaseStatus, Department, DepartmentAlias, LegacyCcmsCase, User, UserRole
from app.schemas.case import CaseOut, UserOut
from app.services.workflow import service as workflow
from app.services.workflow.service import WorkflowError
from app.util import utcnow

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
    stmt = select(Case).options(selectinload(Case.assignments), selectinload(Case.routed_department)).where(Case.routed_department_id == dept.id)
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



class ReviewResolveIn(BaseModel):
    resolution_note: str = Field(min_length=5, max_length=500)
    department: str | None = Field(default=None, max_length=200)
    selected_aso_user_id: str | None = Field(default=None, max_length=16)


def _review_actor(db: Session, x_acting_user: str | None) -> str:
    if not x_acting_user:
        return "SYSTEM"
    user = db.get(User, x_acting_user)
    if user is None:
        raise HTTPException(status_code=401, detail=f"unknown user {x_acting_user}")
    return user.user_id


@router.get("/demo/users")
def demo_users(db: Session = Depends(get_db)):
    """Safe demo role-switcher data; never exposes mobile numbers."""
    rows = db.execute(
        select(User, Department.name)
        .outerjoin(Department, User.department_id == Department.id)
        .order_by(User.role, Department.name, User.user_id)
    ).all()
    return [
        {
            "user_id": user.user_id,
            "role": str(getattr(user.role, "value", user.role)),
            "designation": user.designation,
            "department": department_name,
        }
        for user, department_name in rows
    ]


@router.get("/review/{case_id}/options")
def review_options(case_id: int, db: Session = Depends(get_db)):
    """Return only legacy ASOs involved in a same-proceeding conflict."""
    case = db.get(Case, case_id)
    if case is None:
        raise HTTPException(status_code=404, detail=f"case {case_id} not found")
    conflict_case_nos = (
        select(LegacyCcmsCase.case_no)
        .where(LegacyCcmsCase.canonical_case_id == case_id, LegacyCcmsCase.conflict.is_(True))
    )
    candidate_ids = set(db.execute(
        select(LegacyCcmsCase.aso_user_id)
        .where(
            LegacyCcmsCase.canonical_case_id == case_id,
            LegacyCcmsCase.case_no.in_(conflict_case_nos),
            LegacyCcmsCase.aso_user_id.is_not(None),
        )
        .distinct()
    ).scalars().all())
    # The import marks the non-selected conflicting rows; include the current
    # deterministic assignment as a candidate so a reviewer can retain it.
    if case.aso_user_id:
        candidate_ids.add(case.aso_user_id)
    candidates = db.execute(
        select(User, Department.name)
        .outerjoin(Department, User.department_id == Department.id)
        .where(User.user_id.in_(candidate_ids))
        .order_by(User.user_id)
    ).all()
    active = case.aso_user_id
    return {
        "case_id": case.id,
        "case_no": case.case_no,
        "review_reason": case.review_reason,
        "current_aso_user_id": active,
        "candidates": [
            {
                "user_id": user.user_id,
                "designation": user.designation,
                "department": department_name,
                "is_current": user.user_id == active,
            }
            for user, department_name in candidates
        ],
    }


@router.post("/review/{case_id}/resolve")
def resolve_review(
    case_id: int,
    body: ReviewResolveIn,
    db: Session = Depends(get_db),
    x_acting_user: str | None = Header(default=None, alias="X-Acting-User"),
):
    """Resolve a flagged case with an explicit, auditable human decision.

    For legacy assignment conflicts the reviewer must choose one of the
    recorded conflicting ASOs. For routing ambiguity they must choose a
    department. No source/legacy rows are deleted or rewritten.
    """
    case = db.get(Case, case_id)
    if case is None:
        raise HTTPException(status_code=404, detail=f"case {case_id} not found")
    if not case.needs_review:
        raise HTTPException(status_code=409, detail="case is not awaiting human review")
    if len(body.resolution_note.strip()) < 5:
        raise HTTPException(status_code=422, detail="resolution note must contain at least 5 non-space characters")
    actor = _review_actor(db, x_acting_user)
    reason = case.review_reason or ""

    if reason == "CONFLICTING_LEGACY_ASSIGNMENTS":
        if not body.selected_aso_user_id:
            raise HTTPException(status_code=422, detail="choose one of the conflicting legacy ASOs")
        conflict_case_nos = (
            select(LegacyCcmsCase.case_no)
            .where(LegacyCcmsCase.canonical_case_id == case_id, LegacyCcmsCase.conflict.is_(True))
        )
        allowed_ids = set(db.execute(
            select(LegacyCcmsCase.aso_user_id).where(
                LegacyCcmsCase.canonical_case_id == case_id,
                LegacyCcmsCase.case_no.in_(conflict_case_nos),
                LegacyCcmsCase.aso_user_id.is_not(None),
            ).distinct()
        ).scalars())
        current = case.aso_user_id
        if current:
            allowed_ids.add(current)
        if body.selected_aso_user_id not in allowed_ids:
            raise HTTPException(status_code=422, detail="selected ASO is not part of this legacy conflict")
        selected = db.get(User, body.selected_aso_user_id)
        if selected is None or selected.role != UserRole.SECTION_ASO:
            raise HTTPException(status_code=422, detail="selected user is not a section ASO")
        if case.routed_department_id is not None and selected.department_id != case.routed_department_id:
            raise HTTPException(status_code=422, detail="selected ASO does not belong to the routed department")
        active = db.execute(select(AsoAssignment).where(
            AsoAssignment.case_id == case_id,
            AsoAssignment.status == AssignmentStatus.ACTIVE,
        )).scalar_one_or_none()
        if active and active.aso_user_id != selected.user_id:
            active.status = AssignmentStatus.RELEASED
            active.released_at = utcnow()
            active.release_reason = "Replaced by human resolution of legacy assignment conflict"
            # Release first so the partial unique index permits the new active row.
            db.flush()
        if not active or active.aso_user_id != selected.user_id:
            db.add(AsoAssignment(
                case_id=case_id,
                aso_user_id=selected.user_id,
                assigned_by=actor,
                assigned_at=utcnow(),
                status=AssignmentStatus.ACTIVE,
                source="HUMAN_REVIEW",
            ))
            if case.status in (CaseStatus.WITH_DEPARTMENT, CaseStatus.REJECTED_REASSIGNMENT_REQUIRED):
                case.status = CaseStatus.WITH_ASO
        decision = {"selected_aso_user_id": selected.user_id}
    else:
        if body.selected_aso_user_id:
            raise HTTPException(status_code=422, detail="ASO selection is only valid for legacy assignment conflicts")
        if body.department:
            try:
                workflow.route_manually(db, case_id, body.department, actor)
            except WorkflowError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
        elif case.routed_department_id is None:
            raise HTTPException(status_code=422, detail="choose a department to resolve this routing review")
        decision = {"department": body.department or case.routed_department.name}

    case.needs_review = False
    case.review_reason = None
    db.add(CaseEvent(
        case_id=case_id,
        event_type="HUMAN_REVIEW_RESOLVED",
        actor=actor,
        detail={"previous_reason": reason, "resolution_note": body.resolution_note.strip(), **decision},
    ))
    db.commit()
    return {"status": "resolved", "case_id": case_id, "decision": decision}
