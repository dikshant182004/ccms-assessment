"""API tests over FastAPI's TestClient: the principal officer flows.

Full authentication (OTP login) arrives with the frontend milestone; here the
acting user is passed via the X-Acting-User header (validated against the
users table).
"""
from __future__ import annotations

from datetime import datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.main import app
from app.models import Case, CaseStatus, FetchRun, User
from app.services.ingestion.ingestor import Ingestor
from conftest import FakeSource, make_record

from app.config import Settings

SETTINGS = Settings(ingest_overlap_minutes=0)


@pytest.fixture()
def client(db):
    with TestClient(app) as c:
        yield c


@pytest.fixture()
def school_case_id(db):
    Ingestor(db, FakeSource([make_record()]), settings=SETTINGS).run(
        until=datetime(2026, 11, 20, 12, 0)
    )
    with db() as s:
        return s.execute(select(Case)).scalar_one().id


def school_aso_id(db) -> str:
    with db() as s:
        case = s.execute(select(Case)).scalar_one()
        aso = s.execute(
            select(User).where(
                User.department_id == case.routed_department_id,
                User.role == "SECTION_ASO",
            )
        ).scalars().first()
        assert aso is not None
        return aso.user_id


# ---------------------------------------------------------------- health
def test_health(client):
    r = client.get("/api/health")
    assert r.status_code == 200
    assert r.json()["database"] == "ok"


# ---------------------------------------------------------------- cases
def test_list_cases_with_filters(client, school_case_id):
    r = client.get("/api/cases")
    assert r.status_code == 200
    body = r.json()
    assert len(body) == 1
    assert body[0]["case_no"] == "WP/90001/2026"
    assert body[0]["routed_department"] == "School Education"

    r = client.get("/api/cases", params={"status": "WITH_DEPARTMENT"})
    assert len(r.json()) == 1
    r = client.get("/api/cases", params={"status": "COUNTER_FILED"})
    assert r.json() == []
    r = client.get("/api/cases", params={"q": "WP/90001"})
    assert len(r.json()) == 1
    r = client.get("/api/cases", params={"q": "சு. லட்சுமி"})
    assert len(r.json()) == 1, "Tamil petitioner search must work"
    r = client.get("/api/cases", params={"status": "NOT_A_STATUS"})
    assert r.status_code == 422


def test_case_detail_by_id_and_cnr(client, school_case_id):
    r = client.get(f"/api/cases/{school_case_id}")
    assert r.status_code == 200
    body = r.json()
    assert body["first_hearing_date"] == "2026-12-02"
    assert body["status"] == "WITH_DEPARTMENT"
    assert [p["case_no"] for p in body["proceedings"]] == ["WP/90001/2026"]
    assert [e["event_type"] for e in body["events"]].count("ROUTED") == 1

    r = client.get("/api/cases/by-cnr/HCMA010000012026")
    assert r.status_code == 200 and r.json()["id"] == school_case_id

    assert client.get("/api/cases/999999").status_code == 404
    assert client.get("/api/cases/by-cnr/NOPE").status_code == 404


# ---------------------------------------------------------------- workflow via API
def test_assign_reject_and_reassign_via_api(client, db, school_case_id):
    aso1 = school_aso_id(db)
    # 1. nodal officer assigns
    r = client.post(f"/api/cases/{school_case_id}/assign-aso", json={"aso_user_id": aso1},
                    headers={"X-Acting-User": "U1101"})
    assert r.status_code == 200
    assert r.json()["status"] == "WITH_ASO"

    # 2. duplicate assignment is refused
    other_aso = None
    with db() as s:
        case = s.get(Case, school_case_id)
        asos = [u for u in s.execute(
            select(User).where(
                User.department_id == case.routed_department_id,
                User.role == "SECTION_ASO",
            )
        ).scalars()]
        other_aso = next(u.user_id for u in asos if u.user_id != aso1)
    r = client.post(f"/api/cases/{school_case_id}/assign-aso", json={"aso_user_id": other_aso},
                    headers={"X-Acting-User": "U1101"})
    assert r.status_code == 409

    # 3. ASO rejects
    r = client.post(f"/api/cases/{school_case_id}/reject", json={"reason": "not our subject"},
                    headers={"X-Acting-User": aso1})
    assert r.status_code == 200
    assert r.json()["status"] == "REJECTED_REASSIGNMENT_REQUIRED"
    queue = client.get("/api/departments/School Education/queue").json()
    assert any(c["id"] == school_case_id for c in queue), "must be back in the nodal queue"

    # 4. nodal officer reassigns to another ASO
    r = client.post(f"/api/cases/{school_case_id}/assign-aso", json={"aso_user_id": other_aso},
                    headers={"X-Acting-User": "U1101"})
    assert r.status_code == 200
    assert r.json()["status"] == "WITH_ASO"


def test_milestones_via_api(client, db, school_case_id):
    aso = school_aso_id(db)
    client.post(f"/api/cases/{school_case_id}/assign-aso", json={"aso_user_id": aso},
                headers={"X-Acting-User": "U1101"})
    for milestone, expected in [
        ("sent_for_vetting", "WITH_LAW_OFFICER"),
        ("vetted", "VETTED"),
        ("secretary_approved", "SECRETARY_APPROVED"),
        ("ca_filed", "COUNTER_FILED"),
    ]:
        r = client.post(f"/api/cases/{school_case_id}/milestone", json={"milestone": milestone},
                        headers={"X-Acting-User": aso})
        assert r.status_code == 200
        assert r.json()["status"] == expected
    # illegal transition is refused
    r = client.post(f"/api/cases/{school_case_id}/milestone", json={"milestone": "ca_filed"},
                    headers={"X-Acting-User": aso})
    assert r.status_code == 409


def test_acting_user_header_is_validated(client, school_case_id):
    r = client.post(f"/api/cases/{school_case_id}/assign-aso", json={"aso_user_id": "U1106"},
                    headers={"X-Acting-User": "NOBODY"})
    assert r.status_code == 401


# ---------------------------------------------------------------- departments
def test_departments_listing_and_review_queue(client, db, school_case_id):
    r = client.get("/api/departments")
    assert r.status_code == 200
    depts = r.json()
    assert len(depts) == 38
    school = next(d for d in depts if d["name"] == "School Education")
    assert school["total_cases"] == 1 and school["open_cases"] == 1

    r = client.get("/api/review/queue")
    assert r.json() == []  # nothing needs review in this dataset


# ---------------------------------------------------------------- routing
def test_routing_suggest_endpoint(client):
    r = client.post("/api/routing/suggest", json={
        "respondents": "R-1 The Secretary to Government, Public (Services.B) Dept., Secretariat, Chennai 600 009"
    })
    assert r.status_code == 200
    body = r.json()
    assert body["department"] == "Public"
    assert body["review_required"] is False

    r = client.post("/api/routing/suggest", json={"respondents": "R-1 The Executive Engineer, Mystery Board"})
    assert r.status_code == 200
    assert r.json()["department"] is None
    assert r.json()["review_required"] is True

    r = client.post("/api/routing/suggest", json={"respondents": ""})
    assert r.status_code == 422


def test_efiling_suggest_graceful_when_routing_service_down(client):
    """Phase C service not running -> CCMS keeps working and says 'manual review'."""
    r = client.post("/api/routing/efiling-suggest", json={
        "respondents": "R-1 The District Collector, Coimbatore", "prayer": "test"
    })
    assert r.status_code == 503
    assert "manual review" in r.json()["detail"]


# ---------------------------------------------------------------- ingest
def test_ingest_runs_endpoint_shows_failures(client, db):
    with db() as s:
        s.add(FetchRun(source="API", selection="updated", status="FAILED", attempts=5,
                       error="HTTP 503 after 5 attempts"))
        s.commit()
    r = client.get("/api/ingest/runs")
    assert r.status_code == 200
    runs = r.json()
    assert runs[0]["status"] == "FAILED"
    assert runs[0]["attempts"] == 5
    assert "503" in runs[0]["error"]

    r = client.get("/api/ingest/status")
    assert r.status_code == 200
    assert r.json()["middleware_healthy"] is False  # nothing on :8025 in these tests
