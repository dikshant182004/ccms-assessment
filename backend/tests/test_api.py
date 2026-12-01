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
from app.models import AsoAssignment, AssignmentStatus, Case, CaseEvent, CaseStatus, FetchRun, LegacyCcmsCase, User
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


# ---------------------------------------------------------------- review hardening
def test_workflow_guards_after_filing_via_api(client, db, school_case_id):
    """After the counter is filed the case can be neither re-assigned nor
    re-routed (workflow end state, over HTTP)."""
    aso1 = school_aso_id(db)
    with db() as s:
        case = s.get(Case, school_case_id)
        other_aso = s.execute(
            select(User.user_id).where(
                User.department_id == case.routed_department_id,
                User.role == "SECTION_ASO",
                User.user_id != aso1,
            )
        ).scalars().first()
    assert other_aso

    client.post(f"/api/cases/{school_case_id}/assign-aso", json={"aso_user_id": aso1},
                headers={"X-Acting-User": "U1101"})
    for milestone in ("sent_for_vetting", "vetted", "secretary_approved", "ca_filed"):
        client.post(f"/api/cases/{school_case_id}/milestone", json={"milestone": milestone},
                    headers={"X-Acting-User": aso1})
    r = client.get(f"/api/cases/{school_case_id}")
    assert r.json()["status"] == "COUNTER_FILED"

    # no second ASO can be put on the filed case
    r = client.post(f"/api/cases/{school_case_id}/assign-aso", json={"aso_user_id": other_aso},
                    headers={"X-Acting-User": "U1101"})
    assert r.status_code == 409
    # and the CCMS cell (U0001) cannot re-route it either
    r = client.post(f"/api/cases/{school_case_id}/route", json={"department": "Public Works"},
                    headers={"X-Acting-User": "U0001"})
    assert r.status_code == 409
    assert "counter-filed" in r.json()["detail"]


def test_validation_bounds_and_unknown_department(client, school_case_id):
    """page_size/limit need lower bounds (Postgres LIMIT -1 means ALL rows);
    an unknown department must not look like an empty queue."""
    assert client.get("/api/cases", params={"page_size": 0}).status_code == 422
    assert client.get("/api/cases", params={"page_size": -5}).status_code == 422
    assert client.get("/api/departments/School Education/cases",
                     params={"page_size": 0}).status_code == 422
    assert client.get("/api/ingest/runs", params={"limit": 0}).status_code == 422
    assert client.get("/api/ingest/runs", params={"limit": -1}).status_code == 422
    assert client.get("/api/departments/NoSuchDepartment/queue").status_code == 404
    assert client.get("/api/departments/NoSuchDepartment/cases").status_code == 404


def test_ingest_status_checks_routing_health_body(client, monkeypatch):
    """The routing service answers 200 + {"status": "degraded"} when its
    artifacts are missing or corrupt; the HTTP code alone must not read as
    healthy."""
    import httpx as _httpx

    real_client = _httpx.Client
    state = {"routing": "200-ok"}

    def handler(request: _httpx.Request) -> _httpx.Response:
        if request.url.port == 8010:  # the routing service
            scenario = state["routing"]
            if scenario == "200-ok":
                return _httpx.Response(200, json={"status": "ok"})
            if scenario == "200-degraded":
                return _httpx.Response(200, json={"status": "degraded", "detail": "artifacts not trained"})
            if scenario == "500":
                return _httpx.Response(500, json={"error": "boom"})
            if scenario == "garbage":
                return _httpx.Response(200, text="not json at all")
            raise _httpx.ConnectError("connection refused")  # unreachable
        return _httpx.Response(200, json={"status": "ok"})  # vendor middleware

    transport = _httpx.MockTransport(handler)
    monkeypatch.setattr(_httpx, "Client", lambda **kw: real_client(transport=transport, **kw))

    for scenario, expected in [
        ("200-ok", True),
        ("200-degraded", False),  # missing / corrupt artifacts
        ("500", False),
        ("garbage", False),      # HTTP 200 but no JSON body
        ("unreachable", False),
    ]:
        state["routing"] = scenario
        r = client.get("/api/ingest/status")
        assert r.status_code == 200, scenario
        body = r.json()
        assert body["routing_service_healthy"] is expected, scenario
        assert body["middleware_healthy"] is True, scenario


def test_efiling_proxy_error_propagation(client, monkeypatch):
    """Upstream 4xx must reach the caller (422 validation, 429 throttling are
    meaningful); 5xx, timeouts and connection failures stay 503 + manual
    review - never a 200 wrapping an error body."""
    import httpx as _httpx

    real_client = _httpx.Client
    state = {"response": (200, {"department": "Revenue and Disaster Management"})}

    def handler(request: _httpx.Request) -> _httpx.Response:
        if state["response"] == "timeout":
            raise _httpx.ReadTimeout("timed out")
        if state["response"] == "unreachable":
            raise _httpx.ConnectError("connection refused")
        code, payload = state["response"]
        return _httpx.Response(code, json=payload)

    transport = _httpx.MockTransport(handler)
    monkeypatch.setattr(_httpx, "Client", lambda **kw: real_client(transport=transport, **kw))

    body = {"respondents": "R-1 The District Collector, Coimbatore", "prayer": "test"}

    # upstream 200 passes through
    state["response"] = (200, {"filing_id": "EF1", "department": "Revenue and Disaster Management"})
    r = client.post("/api/routing/efiling-suggest", json=body)
    assert r.status_code == 200
    assert r.json()["department"] == "Revenue and Disaster Management"

    # upstream 422: the validation error is preserved, detail and all
    upstream_detail = [{"loc": ["body", "respondents"], "msg": "field required"}]
    state["response"] = (422, {"detail": upstream_detail})
    r = client.post("/api/routing/efiling-suggest", json=body)
    assert r.status_code == 422
    assert r.json()["detail"] == upstream_detail

    # upstream 429: throttling is preserved too
    state["response"] = (429, {"detail": "rate limited"})
    r = client.post("/api/routing/efiling-suggest", json=body)
    assert r.status_code == 429

    # upstream 5xx -> 503 + manual review
    state["response"] = (500, {"error": "boom"})
    r = client.post("/api/routing/efiling-suggest", json=body)
    assert r.status_code == 503
    assert "manual review" in r.json()["detail"]

    # timeout -> 503
    state["response"] = "timeout"
    r = client.post("/api/routing/efiling-suggest", json=body)
    assert r.status_code == 503

    # connection failure -> 503
    state["response"] = "unreachable"
    r = client.post("/api/routing/efiling-suggest", json=body)
    assert r.status_code == 503



def test_demo_role_directory_and_assigned_case_filter(client, db, school_case_id):
    """The demo switcher exposes role/dept metadata and ASOs see only their assignments."""
    users = client.get("/api/demo/users")
    assert users.status_code == 200
    directory = users.json()
    nodal = next(u for u in directory if u["role"] == "DEPT_ADMIN" and u["department"] == "School Education")
    asos = [u for u in directory if u["role"] == "SECTION_ASO" and u["department"] == "School Education"]
    assert asos
    assert "mobile_whatsapp" not in directory[0]

    assigned = client.post(
        f"/api/cases/{school_case_id}/assign-aso",
        json={"aso_user_id": asos[0]["user_id"]},
        headers={"X-Acting-User": nodal["user_id"]},
    )
    assert assigned.status_code == 200
    mine = client.get("/api/cases", params={"assigned_to": asos[0]["user_id"]})
    assert [c["id"] for c in mine.json()] == [school_case_id]
    if len(asos) > 1:
        other = client.get("/api/cases", params={"assigned_to": asos[1]["user_id"]})
        assert other.json() == []


def test_human_review_resolves_legacy_aso_conflict_with_audited_choice(client, db, school_case_id):
    """Review must offer the actual conflicting ASOs and preserve assignment history."""
    from app.services.workflow import service as workflow

    with db() as s:
        case = s.get(Case, school_case_id)
        asos = s.execute(
            select(User).where(User.department_id == case.routed_department_id, User.role == "SECTION_ASO")
            .order_by(User.user_id)
        ).scalars().all()
        assert len(asos) >= 2
        workflow.assign_aso(s, case.id, asos[0].user_id, "U0001")
        case.needs_review = True
        case.review_reason = "CONFLICTING_LEGACY_ASSIGNMENTS"
        s.add_all([
            LegacyCcmsCase(
                case_id=990001, cnr=case.cnr, case_no=case.case_no,
                canonical_case_id=case.id, aso_user_id=asos[0].user_id, conflict=False,
            ),
            LegacyCcmsCase(
                case_id=990002, cnr=case.cnr, case_no=case.case_no,
                canonical_case_id=case.id, aso_user_id=asos[1].user_id, conflict=True,
            ),
        ])
        s.commit()
        selected_id = asos[1].user_id
        previous_id = asos[0].user_id

    options = client.get(f"/api/review/{school_case_id}/options")
    assert options.status_code == 200
    assert {u["user_id"] for u in options.json()["candidates"]} == {previous_id, selected_id}

    missing_choice = client.post(
        f"/api/review/{school_case_id}/resolve",
        json={"resolution_note": "Reviewed historical assignment conflict"},
        headers={"X-Acting-User": "U0001"},
    )
    assert missing_choice.status_code == 422

    resolved = client.post(
        f"/api/review/{school_case_id}/resolve",
        json={
            "selected_aso_user_id": selected_id,
            "resolution_note": "Checked legacy proceeding records and selected the correct ASO.",
        },
        headers={"X-Acting-User": "U0001"},
    )
    assert resolved.status_code == 200
    with db() as s:
        case = s.get(Case, school_case_id)
        assert case.needs_review is False
        assert case.review_reason is None
        assignments = s.execute(
            select(AsoAssignment).where(AsoAssignment.case_id == school_case_id)
            .order_by(AsoAssignment.id)
        ).scalars().all()
        assert [(a.aso_user_id, a.status) for a in assignments] == [
            (previous_id, AssignmentStatus.RELEASED),
            (selected_id, AssignmentStatus.ACTIVE),
        ]
        event = s.execute(
            select(CaseEvent).where(
                CaseEvent.case_id == school_case_id,
                CaseEvent.event_type == "HUMAN_REVIEW_RESOLVED",
            )
        ).scalar_one()
        assert event.actor == "U0001"
        assert event.detail["selected_aso_user_id"] == selected_id
        assert "correct ASO" in event.detail["resolution_note"]


def test_dashboard_summary_uses_aggregates_and_returns_measured_delays(client, school_case_id):
    response = client.get("/api/dashboard/summary")
    assert response.status_code == 200
    summary = response.json()
    assert summary["totals"]["cases"] == 1
    assert len(summary["departments"]) == 38
    assert summary["senthil_case"] is None
    assert "Median elapsed calendar days" in summary["delay_method"]
    assert all("sample_count" in stage and "median_days" in stage for stage in summary["delays"])



def test_human_review_routes_unmatched_government_respondent(client, db):
    """An unmatched government respondent can be explicitly routed and audited."""
    Ingestor(
        db,
        FakeSource([make_record(respondents="R-1 The Executive Engineer, Mystery Board, Hosur")]),
        settings=SETTINGS,
    ).run(until=datetime(2026, 11, 20, 12, 0))
    with db() as s:
        case = s.execute(select(Case)).scalar_one()
        case_id = case.id
        assert case.needs_review is True
        assert case.routed_department_id is None

    response = client.post(
        f"/api/review/{case_id}/resolve",
        json={
            "department": "Public Works",
            "resolution_note": "Verified respondent authority and routed to Public Works.",
        },
        headers={"X-Acting-User": "U0001"},
    )
    assert response.status_code == 200
    with db() as s:
        case = s.get(Case, case_id)
        assert case.routed_department.name == "Public Works"
        assert case.status == CaseStatus.WITH_DEPARTMENT
        assert case.needs_review is False
        event = s.execute(
            select(CaseEvent).where(
                CaseEvent.case_id == case_id,
                CaseEvent.event_type == "HUMAN_REVIEW_RESOLVED",
            )
        ).scalar_one()
        assert event.detail["department"] == "Public Works"
        assert event.detail["previous_reason"] == "UNMATCHED_GOVERNMENT_RESPONDENT"
