"""One-shot historical import: departments, users, HC backfill, legacy merge.

Run AFTER migrations:

    cd backend && python ../scripts/import_historical_data.py

Steps (each idempotent, safe to re-run):
1. seed departments (+ aliases) and users;
2. full CSV backfill of the High Court snapshot (6,198 rows -> canonical
   cases + proceedings, routing applied by the deterministic rules);
3. stage every legacy CCMS row verbatim (data/ccms_cases.csv, 6,528 rows);
4. merge legacy workflow onto canonical cases; conflicting legacy ASO
   assignments are flagged for review, never silently resolved.

Prints the verification summary against the expected baseline.
"""
from __future__ import annotations

import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "backend"))
sys.path.insert(0, str(REPO / "scripts"))

from app.database import SessionLocal  # noqa: E402
from app.models import Case, CaseStatus, LegacyCcmsCase  # noqa: E402
from app.services.ingestion.ingestor import Ingestor  # noqa: E402
from app.services.ingestion.legacy_import import merge_legacy_workflow, stage_legacy_rows  # noqa: E402
from app.services.ingestion.sources import CsvSource  # noqa: E402
from app.config import get_settings  # noqa: E402
from sqlalchemy import func, select, distinct  # noqa: E402


def main() -> None:
    settings = get_settings()

    # 1. departments + users
    from seed_departments import seed_departments, seed_users

    with SessionLocal() as session:
        by_name = seed_departments(session)
        seed_users(session, by_name)

    # 2. full HC CSV backfill (reconciliation import - idempotent)
    source = CsvSource(REPO / "data" / "hc_middleware_cases.csv")
    ingestor = Ingestor(SessionLocal, source, settings=settings)
    result = ingestor.run(full=True)
    print(f"HC backfill: {result!r}")

    # 3 + 4. legacy staging + merge
    with SessionLocal() as session:
        staged = stage_legacy_rows(session, REPO / "data" / "ccms_cases.csv")
        session.commit()
        stats = merge_legacy_workflow(session)
        session.commit()
        print(f"legacy: staged={staged} merge_stats={stats}")

    # verification summary
    with SessionLocal() as session:
        cases = session.execute(select(func.count(Case.id))).scalar()
        cnrs = session.execute(select(func.count(distinct(Case.cnr)))).scalar()
        legacy = session.execute(select(func.count(LegacyCcmsCase.case_id))).scalar()
        wp47321 = session.execute(
            select(Case).where(Case.case_no == "WP/47321/2026")
        ).scalar_one_or_none()
        unrouted = session.execute(
            select(func.count(Case.id)).where(Case.status == CaseStatus.NOT_DECIDED)
        ).scalar()

        print("\n=== verification (expected baseline) ===")
        print(f"canonical cases = {cases} (unique CNRs {cnrs}; expected 4,997)")
        print(f"legacy rows staged = {legacy} (expected 6,528)")
        print(f"NOT_DECIDED cases = {unrouted}")
        if wp47321 is None:
            print("WP/47321/2026: MISSING - FAIL")
        else:
            print(
                f"WP/47321/2026: present, department="
                f"{wp47321.routed_department.name if wp47321.routed_department else None} "
                f"(expected Public), status={getattr(wp47321.status, 'value', wp47321.status)}, "
                f"hearing={wp47321.first_hearing_date} (expected 2026-11-25), "
                f"needs_review={wp47321.needs_review}"
            )


if __name__ == "__main__":
    main()
