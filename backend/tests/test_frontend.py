"""Frontend tests (Milestone 4): the single page is served and the
dashboard's hearing-window filter works end to end."""
from __future__ import annotations

from datetime import datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.config import Settings
from app.main import app
from app.models import Case
from app.services.ingestion.ingestor import Ingestor
from conftest import FakeSource, make_record

SETTINGS = Settings(ingest_overlap_minutes=0)


@pytest.fixture()
def client(db):
    with TestClient(app) as c:
        yield c


def test_index_served(client):
    """GET / serves the self-contained frontend: no build step, one file."""
    r = client.get("/")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/html")
    for marker in ("CCMS", "Dashboard", "Cases", "Review queue", "Assistant", "Nodal officer workspace", "Section ASO workspace", "Executive dashboard", "role-select", "status-chart", "delay-chart", "Human review decision"):
        assert marker in r.text, f"frontend is missing its {marker!r} part"
    # responsive + print support (officer asks: printable detail, wide margins)
    assert 'width=device-width, initial-scale=1' in r.text
    assert "@media print" in r.text and "25mm" in r.text
    assert "tabindex=\"0\"" in r.text and "aria-label=\"Choose demo officer view\"" in r.text


def test_hearing_window_filter(db, client):
    """hearing_from / hearing_to: the dashboard's "hearings from today" and
    date-range queries; T-104 (wrong hearing dates) makes these matter."""
    Ingestor(
        db,
        FakeSource([
            make_record(),  # hearing 02/12/2026
            make_record(
                cnr="HCMA010000022026",
                sr_no="SR/90002/2026",
                case_no="WP/90002/2026",
                first_hearing_date="01/12/2030",
                marked_government_case_at="2026-11-20 10:06:00",
                created_at="2026-11-20 10:06:00",
                updated_at="2026-11-20 10:06:00",
            ),
        ]),
        settings=SETTINGS,
    ).run(until=datetime(2026, 11, 20, 12, 0))
    with db() as s:
        assert s.execute(select(func.count(Case.id))).scalar() == 2

    from_2027 = client.get("/api/cases?hearing_from=2027-01-01").json()
    assert [c["case_no"] for c in from_2027] == ["WP/90002/2026"]

    to_2026 = client.get("/api/cases?hearing_to=2026-12-31").json()
    assert [c["case_no"] for c in to_2026] == ["WP/90001/2026"]

    both = client.get("/api/cases?hearing_from=2026-01-01&hearing_to=2030-12-31").json()
    assert len(both) == 2
