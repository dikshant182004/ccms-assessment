"""REAL HISTORICAL DATA integration tests + end-to-end test against the
supplied vendor mock middleware.

Everything here runs against the actual pack data:

* the full High Court snapshot (6,198 rows) through the new ingestion
  pipeline -> exactly one canonical case per CNR (4,997), all 6,198
  proceedings preserved under (cnr, sr_no);
* the legacy CCMS export (6,528 rows) staged verbatim and merged onto the
  canonical cases, with conflicting legacy ASO assignments flagged for
  review instead of silently resolved (T-102);
* WP/47321/2026 (Mr. Senthil's case) present, routed to Public, correct
  hearing date, never truncated petitioner names (T-103), correct dd/mm/yyyy
  hearing dates everywhere (T-104), Municipal Administration routing for
  WP/41118/2026 (T-105), visible rejection queue for WP/30456/2026 (T-106);
* the ORIGINAL failure reproduced against the real mock middleware
  (by=marked windows cannot fetch WP/47321/2026) and the new pipeline
  catching it on the very next run (by=updated), with the feed's duplicate
  re-delivery (RESEND_RATE=1) creating no duplicates.
"""
from __future__ import annotations

import csv
import os
import socket
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

import httpx
import pytest
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.orm import sessionmaker

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "backend"))
sys.path.insert(0, str(REPO / "scripts"))

from conftest import TEST_DATABASE_URL  # noqa: E402  (also forces the test DB)

from app.config import Settings  # noqa: E402
from app.models import (  # noqa: E402
    AsoAssignment,
    Base,
    Case,
    CaseEvent,
    CaseProceeding,
    CaseStatus,
    FetchRun,
    IngestWatermark,
    LegacyCcmsCase,
)
from app.services.ingestion.ingestor import Ingestor  # noqa: E402
from app.services.ingestion.legacy_import import merge_legacy_workflow, stage_legacy_rows  # noqa: E402
from app.services.ingestion.sources import ApiSource, CsvSource  # noqa: E402
from app.services.workflow import service as workflow  # noqa: E402
from seed_departments import seed_departments, seed_users  # noqa: E402

SETTINGS = Settings(ingest_overlap_minutes=0)

WP47321_CNR = "HCMA013559382026"


@pytest.fixture(scope="module")
def historical_db():
    """One full import of the real data, shared by every test in this module."""
    engine = create_engine(TEST_DATABASE_URL)
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False, future=True)

    with Session() as s:
        by_name = seed_departments(s)
        seed_users(s, by_name)

    # full High Court snapshot through the new pipeline (CSV source)
    ingestor = Ingestor(Session, CsvSource(REPO / "data" / "hc_middleware_cases.csv"), settings=SETTINGS)
    result = ingestor.run(full=True)
    assert result.status == "SUCCESS", f"HC backfill failed: {result.error}"

    # legacy CCMS rows: stage verbatim, then merge workflow onto canonical cases
    with Session() as s:
        staged = stage_legacy_rows(s, REPO / "data" / "ccms_cases.csv")
        s.commit()
        merge_stats = merge_legacy_workflow(s)
        s.commit()

    yield Session, result, merge_stats, staged
    from sqlalchemy.orm import close_all_sessions

    close_all_sessions()
    engine.dispose()


def hc_rows():
    with open(REPO / "data" / "hc_middleware_cases.csv", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


# ---------------------------------------------------------------- counts
def test_historical_baseline_counts(historical_db):
    Session, result, merge_stats, staged = historical_db
    rows = hc_rows()
    unique_cnrs = {r["cnr"] for r in rows}
    assert len(rows) == 6198
    assert len(unique_cnrs) == 4997

    with Session() as s:
        cases = s.execute(select(func.count(Case.id))).scalar()
        distinct_cnrs = s.execute(select(func.count(func.distinct(Case.cnr)))).scalar()
        proceedings = s.execute(select(func.count(CaseProceeding.id))).scalar()
        distinct_proceedings = s.execute(
            select(func.count()).select_from(
                select(CaseProceeding.cnr, CaseProceeding.sr_no).distinct().subquery()
            )
        ).scalar()
        legacy = s.execute(select(func.count(LegacyCcmsCase.case_id))).scalar()

    assert result.records_fetched == 6198
    assert cases == distinct_cnrs == 4997, "exactly one canonical case per unique CNR"
    assert proceedings == distinct_proceedings == 6198, "all proceedings preserved, none duplicated"
    assert staged == 6528, "every legacy row staged verbatim"
    assert legacy == 6528, "every legacy row preserved verbatim"


def test_repeated_full_import_is_idempotent_on_real_data(historical_db):
    Session, _, _, _ = historical_db
    ingestor = Ingestor(Session, CsvSource(REPO / "data" / "hc_middleware_cases.csv"), settings=SETTINGS)
    result = ingestor.run(full=True)
    assert result.status == "SUCCESS"
    with Session() as s:
        cases = s.execute(select(func.count(Case.id))).scalar()
        proceedings = s.execute(select(func.count(CaseProceeding.id))).scalar()
        routed_twice = s.execute(
            select(func.count()).select_from(
                select(CaseEvent.case_id)
                .where(CaseEvent.event_type == "ROUTED")
                .group_by(CaseEvent.case_id)
                .having(func.count(CaseEvent.id) > 1)
                .subquery()
            )
        ).scalar()
    assert cases == 4997, "repeat import must not add canonical cases"
    assert proceedings == 6198
    assert routed_twice == 0, "re-import must not re-route or duplicate events"


# ---------------------------------------------------------------- WP/47321
def test_wp47321_present_routed_to_public_with_correct_dates(historical_db):
    Session, _, _, _ = historical_db
    with Session() as s:
        case = s.execute(select(Case).where(Case.cnr == WP47321_CNR)).scalar_one()
        assert case.case_no == "WP/47321/2026"
        assert case.routed_department.name == "Public", "expected Public via the (Services.B) alias"
        assert case.first_hearing_date.isoformat() == "2026-11-25"
        assert case.marked_government_case_at == datetime(2026, 11, 12, 15, 52, 10)
        assert case.needs_review is False
        assert case.status == CaseStatus.WITH_DEPARTMENT
        events = [e.event_type for e in case.events]
        assert "CASE_CREATED" in events and "ROUTED" in events


def test_wp47321_legacy_row_linked_and_ca_due_date_kept(historical_db):
    Session, _, _, _ = historical_db
    with Session() as s:
        case = s.execute(select(Case).where(Case.cnr == WP47321_CNR)).scalar_one()
        legacy = s.execute(
            select(LegacyCcmsCase).where(LegacyCcmsCase.cnr == WP47321_CNR)
        ).scalars().all()
        assert len(legacy) == 1
        assert legacy[0].canonical_case_id == case.id
        assert legacy[0].received_via == "MANUAL_SYNC"  # it slipped in via the Nov 20 full sync
        assert case.ca_due_date.isoformat() == "2026-12-16"  # carried over from the legacy row


# ---------------------------------------------------------------- data quality
def test_tamil_petitioner_names_are_intact(historical_db):
    """T-103: the old job truncated names to 30 bytes; nothing may be cut now."""
    Session, _, _, _ = historical_db
    hc_by_case_no = {}
    for r in hc_rows():
        hc_by_case_no.setdefault(r["case_no"], r)
    with Session() as s:
        wp35839 = s.execute(select(Case).where(Case.case_no == "WP/35839/2026")).scalar_one()
        hc_name = hc_by_case_no["WP/35839/2026"]["petitioner_name"]
        assert wp35839.petitioner_name == hc_name, "petitioner name must be the full UTF-8 string"
        assert wp35839.petitioner_name == "நா. ராஜேஸ்வரி"  # was 'நா. ராஜேஸ்வ'
        # and globally: no canonical petitioner name is byte-truncated
        # the real invariant: every canonical name equals the HC source name
        mismatch = 0
        for case in s.execute(select(Case)).scalars():
            src = hc_by_case_no.get(case.case_no)
            if src and case.petitioner_name != src["petitioner_name"]:
                mismatch += 1
        assert mismatch == 0, f"{mismatch} petitioner names differ from the source"


def test_hearing_dates_match_the_high_court_everywhere(historical_db):
    """T-104: dd/mm/yyyy parsing. No case may carry a swapped date."""
    Session, _, _, _ = historical_db
    hc_by_key = {}
    for r in hc_rows():
        d, m, y = r["first_hearing_date"].split("/")
        hc_by_key[(r["cnr"], r["case_no"])] = f"{y}-{m}-{d}"
    with Session() as s:
        mismatch = []
        for p in s.execute(select(CaseProceeding)).scalars():
            expected = hc_by_key.get((p.cnr, p.case_no))
            if expected and p.first_hearing_date.isoformat() != expected:
                mismatch.append((p.cnr, p.case_no, p.first_hearing_date.isoformat(), expected))
        assert not mismatch, f"{len(mismatch)} hearing dates differ from the HC feed, e.g. {mismatch[:3]}"
        # the reported case must be correct specifically
        wp31885 = s.execute(select(Case).where(Case.case_no == "WP/31885/2026")).scalars().all()
        assert wp31885 and all(c.first_hearing_date.isoformat() == "2026-12-02" for c in wp31885)


def test_municipality_case_routed_to_municipal_administration(historical_db):
    """T-105: WP/41118/2026 - was stuck 'Not Decided' in the legacy CCMS."""
    Session, _, _, _ = historical_db
    with Session() as s:
        case = s.execute(select(Case).where(Case.case_no == "WP/41118/2026")).scalar_one()
        assert case.routed_department.name == "Municipal Administration and Water Supply"


def test_rejected_case_is_visible_in_nodal_queue(historical_db):
    """T-106: WP/30456/2026 was rejected on 29 Oct and vanished."""
    Session, _, _, _ = historical_db
    with Session() as s:
        case = s.execute(select(Case).where(Case.case_no == "WP/30456/2026")).scalar_one()
        assert case.status == CaseStatus.REJECTED_REASSIGNMENT_REQUIRED
        queue = workflow.nodal_review_queue(s, "Human Resource Management")
        assert any(c.id == case.id for c in queue), "rejected case must be in the nodal review queue"


def test_conflicting_legacy_assignments_flagged_for_review(historical_db):
    """T-102: CONT P/1864/2026 was held by U1145 AND U1152."""
    Session, _, merge_stats, _ = historical_db
    with Session() as s:
        case = s.execute(select(Case).where(Case.case_no == "CONT P/1864/2026")).scalar_one()
        assert case.needs_review is True
        assert case.review_reason == "CONFLICTING_LEGACY_ASSIGNMENTS"
        active = [
            a for a in case.assignments
            if a.status == "ACTIVE"
        ]
        assert len(active) == 1, "exactly ONE active assignment on the canonical case"
        conflicting_rows = s.execute(
            select(LegacyCcmsCase).where(
                LegacyCcmsCase.canonical_case_id == case.id, LegacyCcmsCase.conflict.is_(True)
            )
        ).scalars().all()
        assert conflicting_rows, "the losing legacy rows must be preserved and flagged"
        review = workflow.review_queue(s)
        assert any(c.id == case.id for c in review)
    assert merge_stats["conflict_cases"] >= 1


# ---------------------------------------------------------------- e2e: real mock
@pytest.fixture(scope="module")
def mock_middleware(historical_db):
    """Start an isolated vendor mock on an ephemeral port.

    A fixed port can silently attach this fixture to a stale server: the new
    subprocess fails to bind, while the health check succeeds against the old
    process (which may still have its default 5% failure/hang rate).
    """
    # Ask the OS for an unused port so this test never talks to an unrelated
    # process already listening on the old default port 8025.
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]

    env = {**os.environ, "FAIL_RATE": "0", "RESEND_RATE": "1.0", "PORT": str(port)}
    proc = subprocess.Popen(
        [sys.executable, str(REPO / "code" / "mock_hc_middleware.py")],
        env=env,
        cwd=str(REPO / "code"),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )
    base = f"http://127.0.0.1:{port}"
    try:
        for _ in range(60):
            # Do not mistake a successful response from another process for
            # our server; the subprocess must still be alive.
            if proc.poll() is not None:
                output = proc.stderr.read() if proc.stderr else ""
                raise RuntimeError(
                    f"vendor mock middleware exited during startup (code={proc.returncode}):\n{output}"
                )
            try:
                response = httpx.get(f"{base}/health", timeout=1.0)
                if response.status_code == 200 and response.json() == {"status": "ok"}:
                    break
            except (httpx.HTTPError, ValueError):
                pass
            time.sleep(0.25)
        else:
            output = proc.stderr.read() if proc.stderr and proc.poll() is not None else ""
            raise RuntimeError(
                f"vendor mock middleware did not become healthy on {base}; "
                f"process_alive={proc.poll() is None}.\n{output}"
            )
        yield base
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
        if proc.stderr:
            proc.stderr.close()



def test_dashboard_analytics_are_computed_from_the_real_historical_pack(historical_db):
    """Regression: dashboard counts, Senthil's case and delay samples use the supplied CSV pack."""
    from app.api.dashboard import build_dashboard_summary

    Session, _, _, _ = historical_db
    with Session() as session:
        summary = build_dashboard_summary(session, today=__import__("datetime").date(2026, 12, 1))

    assert summary["totals"]["cases"] == 4997
    assert len(summary["departments"]) == 38
    assert sum(d["total"] for d in summary["departments"]) == 4997
    assert summary["senthil_case"] is not None
    assert summary["senthil_case"]["case_no"] == "WP/47321/2026"
    assert summary["senthil_case"]["department"] == "Public"
    assert summary["senthil_case"]["petitioner_name"]
    assert summary["delay_method"].startswith("Median elapsed calendar days")
    assert any(stage["sample_count"] > 0 for stage in summary["delays"]), (
        "the historical pack must supply actual milestone pairs for delay analytics"
    )
    for stage in summary["delays"]:
        if stage["sample_count"]:
            assert isinstance(stage["median_days"], (int, float))
            assert stage["median_days"] >= 0


def test_original_failure_reproduced_and_fixed_against_real_middleware(historical_db, mock_middleware):
    Session, _, _, _ = historical_db
    base = mock_middleware

    # 1. REPRODUCE the original failure with the legacy selection strategy:
    #    by=marked windows around 12 Nov 16:00 cannot return WP/47321/2026.
    w1 = httpx.get(
        f"{base}/api/cases",
        params={"since": "2026-11-12T14:00", "until": "2026-11-12T16:00"},  # by defaults to marked
        timeout=30.0,
    ).json()
    w2 = httpx.get(
        f"{base}/api/cases",
        params={"since": "2026-11-12T16:00", "until": "2026-11-12T18:00"},
        timeout=30.0,
    ).json()
    assert all(r["cnr"] != WP47321_CNR for r in w1), "window (14,16] sees nothing: created 16:07 > until"
    assert all(r["cnr"] != WP47321_CNR for r in w2), "window (16,18] never selects it: marked 15:52 <= since"
    # ...so a marked-window cursor system can NEVER fetch this case.

    # 2. The new pipeline (by=updated) catches it on the very next run.
    # Fresh schema so absence/presence assertions are isolated from the full
    # historical import above (this is the last data-dependent test here).
    engine = Session.kw["bind"]
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    with Session() as s:
        seed_departments(s)
        s.execute(
            text(
                "INSERT INTO ingest_watermarks (key, value, updated_at) "
                "VALUES ('api_updated_at', '2026-11-12 14:00', now()) "
                "ON CONFLICT (key) DO UPDATE SET value = '2026-11-12 14:00'"
            )
        )
        s.commit()

    source = ApiSource(base, timeout_seconds=20.0, max_attempts=3, backoff_base=0.05, backoff_cap=0.2)
    ingestor = Ingestor(Session, source, settings=SETTINGS)

    r1 = ingestor.run(until=datetime(2026, 11, 12, 16, 0))
    assert r1.status == "SUCCESS"
    with Session() as s:
        got = s.execute(select(Case).where(Case.cnr == WP47321_CNR)).scalar_one_or_none()
    assert got is None, "at 16:00 the record does not exist yet (created 16:07)"

    r2 = ingestor.run(until=datetime(2026, 11, 12, 18, 0))
    assert r2.status == "SUCCESS"
    with Session() as s:
        case = s.execute(select(Case).where(Case.cnr == WP47321_CNR)).scalar_one()
        assert case.case_no == "WP/47321/2026"
        assert case.received_via == "AUTO_FETCH"
        assert case.routed_department.name == "Public"
        # the RESEND_RATE=1 feed re-delivered every earlier record in this
        # response - no canonical case may have been duplicated by it
        dupes = s.execute(
            text(
                "SELECT cnr, COUNT(*) FROM cases GROUP BY cnr HAVING COUNT(*) > 1"
            )
        ).fetchall()
        assert not dupes
        run2 = s.execute(select(FetchRun).order_by(FetchRun.id.desc())).scalars().first()
        assert run2.status == "SUCCESS"


def test_scheduler_once_cli_runs_a_real_fetch(historical_db, mock_middleware):
    """`python -m app.workers.scheduler --once` must work end to end."""
    proc = subprocess.run(
        [sys.executable, "-m", "app.workers.scheduler", "--once"],
        cwd=str(REPO / "backend"),
        env={
            **os.environ,
            "CCMS_DATABASE_URL": TEST_DATABASE_URL,
            "CCMS_MIDDLEWARE_URL": mock_middleware,
            "CCMS_INGEST_MAX_ATTEMPTS": "3",
            "CCMS_INGEST_BACKOFF_BASE_SECONDS": "0.05",
            "CCMS_INGEST_BACKOFF_CAP_SECONDS": "0.2",
        },
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert proc.returncode == 0, f"scheduler --once failed:\n{proc.stdout}\n{proc.stderr}"
    assert "run finished" in proc.stdout + proc.stderr
    Session, _, _, _ = historical_db
    with Session() as s:
        last = s.execute(select(FetchRun).order_by(FetchRun.id.desc())).scalars().first()
    assert last.status == "SUCCESS"
    assert last.source == "API"
