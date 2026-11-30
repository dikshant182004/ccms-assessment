"""Seed CCMS users from data/ccms_users.csv (thin wrapper; also in seed_departments)."""
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "backend"))
sys.path.insert(0, str(REPO / "scripts"))

from app.database import SessionLocal  # noqa: E402
from seed_departments import seed_departments, seed_users  # noqa: E402

if __name__ == "__main__":
    with SessionLocal() as session:
        by_name = seed_departments(session)
        seed_users(session, by_name)
