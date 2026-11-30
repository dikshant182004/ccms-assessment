"""Idempotent CSV backfill / reconciliation of the High Court snapshot.

Point it at the snapshot (default data/hc_middleware_cases.csv) and run it
any time: every record is upserted by (cnr, sr_no), so repeated runs change
nothing. This is the periodic reconciliation path recommended in findings.md -
it recovers anything the incremental API windows could have missed.

    cd backend && python ../scripts/backfill_cases.py
"""
from __future__ import annotations

import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "backend"))

from app.config import get_settings  # noqa: E402
from app.database import SessionLocal  # noqa: E402
from app.services.ingestion.ingestor import Ingestor  # noqa: E402
from app.services.ingestion.sources import CsvSource  # noqa: E402


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(description="CSV backfill / reconciliation")
    parser.add_argument(
        "--csv",
        default=str(REPO / "data" / "hc_middleware_cases.csv"),
        help="path to the High Court snapshot CSV",
    )
    args = parser.parse_args()

    ingestor = Ingestor(SessionLocal, CsvSource(args.csv), settings=get_settings())
    result = ingestor.run(full=True)
    print(f"backfill finished: {result!r}")


if __name__ == "__main__":
    main()
