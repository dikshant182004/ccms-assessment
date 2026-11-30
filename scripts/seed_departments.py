"""Seed the department master (and its alias table) into the database.

The canonical list is data/ai/departments.csv - the supplied master. The
alias table mirrors the short forms in routing_service.respondent_rules, so
the database and the rules stay consistent.
"""
from __future__ import annotations

import csv
import sys
from pathlib import Path

from sqlalchemy import select

from app.database import SessionLocal
from app.models import Department, DepartmentAlias

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from routing_service.respondent_rules import ALIASES  # noqa: E402


def seed_departments(session) -> dict:
    csv_path = REPO / "data" / "ai" / "departments.csv"
    with open(csv_path, encoding="utf-8") as fh:
        names = [row["department"].strip() for row in csv.DictReader(fh) if row["department"].strip()]

    by_name = {d.name: d for d in session.execute(select(Department)).scalars()}
    added = 0
    for name in names:
        if name not in by_name:
            dept = Department(name=name)
            session.add(dept)
            by_name[name] = dept
            added += 1
    session.flush()

    alias_added = 0
    for alias_key, dept_name in ALIASES.items():
        dept = by_name.get(dept_name)
        if dept is None:
            continue
        exists = session.execute(
            select(DepartmentAlias).where(DepartmentAlias.alias == alias_key)
        ).scalar_one_or_none()
        if exists is None:
            session.add(DepartmentAlias(alias=alias_key, department_id=dept.id, note="feed short form"))
            alias_added += 1
    session.commit()
    print(f"departments: {len(names)} canonical ({added} added), aliases: {alias_added} added")
    return by_name


def seed_users(session, by_name: dict) -> int:
    with open(REPO / "data" / "ccms_users.csv", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    from app.models import User, UserRole

    added = 0
    for r in rows:
        if session.get(User, r["user_id"]) is not None:
            continue
        dept = by_name.get(r["department"]) if r["department"] else None
        session.add(
            User(
                user_id=r["user_id"],
                role=UserRole(r["role"]),
                department_id=dept.id if dept else None,
                designation=r.get("designation") or None,
                mobile_whatsapp=r.get("mobile_whatsapp") or None,
            )
        )
        added += 1
    session.commit()
    print(f"users: {added} added ({len(rows)} in file)")
    return added


def main() -> None:
    with SessionLocal() as session:
        by_name = seed_departments(session)
        seed_users(session, by_name)


if __name__ == "__main__":
    main()
