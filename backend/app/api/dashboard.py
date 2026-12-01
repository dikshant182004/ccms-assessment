"""Efficient aggregate queries for the Deputy Secretary dashboard."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from statistics import median

from fastapi import APIRouter, Depends
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import AsoAssignment, Case, CaseStatus, Department, LegacyCcmsCase

router = APIRouter(prefix="/api/dashboard", tags=["dashboard"])


def _duration_days(start: datetime | None, end: datetime | None) -> float | None:
    if start is None or end is None:
        return None
    days = (end - start).total_seconds() / 86400
    return days if days >= 0 else None


def build_dashboard_summary(db: Session, *, today: date | None = None) -> dict:
    """Build a bounded number of aggregate queries; never fetch all cases for counts.

    Delay medians are computed from recorded timestamp pairs on canonical cases.
    The legacy import's received_at fallback is deliberately excluded from the
    ASO-assignment milestone. A stage with no complete observations returns median_days=None and
    sample_count=0 rather than presenting an estimate as measured data.
    """
    # Court deadlines and hearing dates use Indian Standard Time, regardless\n    # of whether the deployment host itself runs in UTC.\n    today = today or datetime.now(timezone(timedelta(hours=5, minutes=30))).date()
    totals = db.execute(select(
        func.count(Case.id).label("cases"),
        func.count(Case.id).filter(Case.needs_review.is_(True)).label("needs_review"),
        func.count(Case.id).filter(
            Case.status.in_([CaseStatus.NOT_DECIDED, CaseStatus.AWAITING_REVIEW])
        ).label("not_decided"),
        func.count(Case.id).filter(Case.status != CaseStatus.COUNTER_FILED).label("open"),
        func.count(Case.id).filter(Case.first_hearing_date == today).label("hearings_today"),
        func.count(Case.id).filter(
            Case.first_hearing_date >= today,
            Case.first_hearing_date <= today + timedelta(days=7),
        ).label("hearings_next_7_days"),
        func.count(Case.id).filter(
            Case.ca_due_date < today,
            Case.ca_filed_at.is_(None),
        ).label("overdue_counters"),
    )).one()
    total = int(totals.cases or 0)
    review_count = int(totals.needs_review or 0)
    not_decided = int(totals.not_decided or 0)
    open_count = int(totals.open or 0)
    hearings_today = int(totals.hearings_today or 0)
    hearings_next_7_days = int(totals.hearings_next_7_days or 0)
    overdue_counters = int(totals.overdue_counters or 0)

    status_rows = db.execute(
        select(Case.status, func.count(Case.id)).group_by(Case.status)
    ).all()
    status_counts = [
        {"status": str(getattr(status, "value", status)), "count": int(count)}
        for status, count in status_rows
    ]

    dept_rows = db.execute(
        select(
            Department.name,
            func.count(Case.id),
            func.count(Case.id).filter(Case.status != CaseStatus.COUNTER_FILED),
            func.count(Case.id).filter(Case.needs_review.is_(True)),
        )
        .outerjoin(Case, Case.routed_department_id == Department.id)
        .group_by(Department.id, Department.name)
        .order_by(func.count(Case.id).desc(), Department.name)
    ).all()
    departments = [
        {"name": name, "total": int(total_cases), "open": int(open_cases), "review": int(review_cases)}
        for name, total_cases, open_cases, review_cases in dept_rows
    ]

    # Do not use the legacy import's fallback assigned_at=received_at as a
    # measured milestone. Prefer the raw source timestamp when present; use
    # actual non-legacy assignment timestamps for cases assigned in CCMS.
    assigned_by_case: dict[int, datetime] = {}
    legacy_assignment_rows = db.execute(
        select(LegacyCcmsCase.canonical_case_id, LegacyCcmsCase.aso_assigned_at)
        .where(
            LegacyCcmsCase.canonical_case_id.is_not(None),
            LegacyCcmsCase.aso_assigned_at.is_not(None),
        )
    ).all()
    for case_id, raw_value in legacy_assignment_rows:
        parsed = None
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
            try:
                parsed = datetime.strptime(str(raw_value).strip(), fmt)
                break
            except ValueError:
                continue
        if parsed is not None and (case_id not in assigned_by_case or parsed < assigned_by_case[case_id]):
            assigned_by_case[case_id] = parsed

    current_assignment_rows = db.execute(
        select(AsoAssignment.case_id, func.min(AsoAssignment.assigned_at))
        .where(AsoAssignment.source != "LEGACY")
        .group_by(AsoAssignment.case_id)
    ).all()
    for case_id, assigned_at in current_assignment_rows:
        if assigned_at is not None and case_id not in assigned_by_case:
            assigned_by_case[case_id] = assigned_at

    timing_rows = db.execute(
        select(
            Case.id,
            Case.received_at,
            Case.routed_at,
            Case.admin_actioned_at,
            Case.sent_for_vetting_at,
            Case.vetted_at,
            Case.secretary_approved_at,
            Case.ca_filed_at,
        )
    ).all()
    timing_rows = [
        (
            row.received_at,
            row.routed_at,
            row.admin_actioned_at,
            assigned_by_case.get(row.id),
            row.sent_for_vetting_at,
            row.vetted_at,
            row.secretary_approved_at,
            row.ca_filed_at,
        )
        for row in timing_rows
    ]
    stage_specs = [
        ("Received → routed", 0, 1),
        ("Routed → department action", 1, 2),
        ("Department action → ASO assigned", 2, 3),
        ("ASO assigned → sent for vetting", 3, 4),
        ("Sent for vetting → vetted", 4, 5),
        ("Vetted → Secretary approval", 5, 6),
        ("Secretary approval → counter filed", 6, 7),
    ]
    delays = []
    for label, start_idx, end_idx in stage_specs:
        samples = [
            value for row in timing_rows
            if (value := _duration_days(row[start_idx], row[end_idx])) is not None
        ]
        delays.append({
            "stage": label,
            "median_days": round(median(samples), 2) if samples else None,
            "sample_count": len(samples),
        })

    senthil = db.execute(
        select(Case).where(Case.case_no == "WP/47321/2026").limit(1)
    ).scalar_one_or_none()
    senthil_case = None
    if senthil:
        senthil_case = {
            "id": senthil.id,
            "case_no": senthil.case_no,
            "petitioner_name": senthil.petitioner_name,
            "department": senthil.routed_department.name if senthil.routed_department else None,
            "status": str(getattr(senthil.status, "value", senthil.status)),
            "hearing_date": senthil.first_hearing_date.isoformat() if senthil.first_hearing_date else None,
        }

    recent = db.execute(
        select(Case).order_by(Case.received_at.desc(), Case.id.desc()).limit(8)
    ).scalars().all()
    recent_cases = [{
        "id": c.id, "case_no": c.case_no, "petitioner_name": c.petitioner_name,
        "department": c.routed_department.name if c.routed_department else None,
        "status": str(getattr(c.status, "value", c.status)),
        "hearing_date": c.first_hearing_date.isoformat() if c.first_hearing_date else None,
    } for c in recent]

    return {
        "as_of": today.isoformat(),
        "totals": {
            "cases": int(total), "open": int(open_count), "needs_review": int(review_count),
            "not_decided": int(not_decided), "hearings_today": int(hearings_today),
            "hearings_next_7_days": int(hearings_next_7_days), "overdue_counters": int(overdue_counters),
        },
        "status_counts": status_counts,
        "departments": departments,
        "delays": delays,
        "senthil_case": senthil_case,
        "recent_cases": recent_cases,
        "delay_method": "Median elapsed calendar days between recorded milestone timestamps; incomplete or negative intervals are excluded.",
    }


@router.get("/summary")
def dashboard_summary(db: Session = Depends(get_db)):
    return build_dashboard_summary(db)
