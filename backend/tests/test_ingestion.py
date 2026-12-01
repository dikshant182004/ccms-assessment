"""Ingestion tests: the ten failure modes that lost cases in the legacy CCMS.

1.  successful ingestion
2.  failed API request
3.  retry after failure (attempts recorded, then success)
4.  watermark unchanged on failure
5.  duplicate feed response (one canonical case, no duplicates)
6.  repeated full synchronization (idempotent)
7.  record created AFTER its marking timestamp (the WP/47321/2026 race)
8.  database transaction failure (batch + watermark roll back together)
9.  concurrent fetch protection (advisory lock -> SKIPPED_CONCURRENT)
10. update to an existing CNR without overwriting officer assignments
"""
from __future__ import annotations

from datetime import datetime

import pytest
from sqlalchemy import select, text

from app.config import Settings
from app.models import (
    AsoAssignment,
    Case,
    CaseEvent,
    CaseStatus,
    FetchRun,
    IngestSourceKind,
    IngestWatermark,
)
from app.services.ingestion.ingestor import Ingestor
from conftest import FakeSource, make_record

SETTINGS = Settings(ingest_overlap_minutes=0)


def make_ingestor(session_factory, source) -> Ingestor:
    return Ingestor(session_factory, source, settings=SETTINGS, source_kind=IngestSourceKind.API)


def get_watermark(Session, key="api_updated_at"):
    with Session() as s:
        row = s.execute(select(IngestWatermark).where(IngestWatermark.key == key)).scalar_one_or_none()
        return row.value if row else None


# ---------------------------------------------------------------- 1 + 2 + 4
def test_successful_ingestion_and_failed_api_request(db):
    # --- success -------------------------------------------------------
    source = FakeSource([make_record()])
    result = make_ingestor(db, source).run(until=datetime(2026, 11, 20, 12, 0))
    assert result.status == "SUCCESS" and result.records_fetched == 1
    with db() as s:
        case = s.execute(select(Case)).scalar_one()
        assert case.cnr == "HCMA010000012026"
        assert case.petitioner_name == "சு. லட்சுமி"  # full UTF-8, never truncated
        assert case.status == CaseStatus.WITH_DEPARTMENT  # routed by rules
        assert case.first_hearing_date.isoformat() == "2026-12-02"  # dd/mm/yyyy, NOT 2026-02-12
    wm1 = get_watermark(db)
    assert wm1 == datetime(2026, 11, 20, 12, 0)

    # --- failure: watermark must NOT advance ----------------------------
    failing = FakeSource([make_record(cnr="HCMA010000022026", sr_no="SR/90002/2026", case_no="WP/90002/2026")])
    failing.fail_times = 1
    res2 = make_ingestor(db, failing).run(until=datetime(2026, 11, 20, 14, 0))
    assert res2.status == "FAILED"
    assert get_watermark(db) == wm1, "watermark advanced on a failed run!"
    with db() as s:
        runs = s.execute(select(FetchRun).order_by(FetchRun.id)).scalars().all()
        assert [r.status for r in runs] == ["SUCCESS", "FAILED"]
        failed = runs[-1]
        assert failed.error and "scripted failure" in failed.error
        assert s.execute(select(Case).where(Case.cnr == "HCMA010000022026")).scalar_one_or_none() is None


# ---------------------------------------------------------------- 3
def test_retry_after_failure_then_success(db):
    """httpx retry/backoff: two failures, third attempt succeeds."""
    import httpx

    attempts_seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempts_seen.append(request.url.params.get("by"))
        if len(attempts_seen) < 3:
            return httpx.Response(503, json={"error": "Service Unavailable"})
        return httpx.Response(200, json=[make_record()])

    client = httpx.Client(transport=httpx.MockTransport(handler))
    from app.services.ingestion.sources import ApiSource

    source = ApiSource(
        "http://middleware.test", max_attempts=5, backoff_base=0.0, backoff_cap=0.0, client=client
    )
    result = make_ingestor(db, source).run(until=datetime(2026, 11, 20, 12, 0))
    assert result.status == "SUCCESS"
    assert result.attempts == 3
    assert attempts_seen == ["updated", "updated", "updated"], "selection must be by=updated"
    assert len(attempts_seen) == 3  # retried exactly until success
    with db() as s:
        assert s.execute(select(Case)).scalar_one() is not None


def test_api_source_gives_up_after_max_attempts_and_reports_error():
    import httpx

    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(502, json={"error": "Bad Gateway"})

    from app.services.ingestion.sources import ApiSource, IngestSourceError

    source = ApiSource(
        "http://middleware.test", max_attempts=3, backoff_base=0.0, backoff_cap=0.0,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    with pytest.raises(IngestSourceError, match="after 3 attempts"):
        source.fetch_window(datetime(2026, 11, 20, 10, 0), datetime(2026, 11, 20, 12, 0))
    assert len(calls) == 3


# ---------------------------------------------------------------- 5
def test_duplicate_feed_response_creates_single_canonical_case(db):
    """The middleware re-delivers records (RESEND_RATE); CCMS must not double up."""
    source = FakeSource(
        [
            make_record(),
            make_record(cnr="HCMA010000032026", sr_no="SR/90003/2026", case_no="WP/90003/2026"),
        ],
        resend=True,
    )
    # two runs: the second receives every earlier record again plus new ones
    make_ingestor(db, source).run(until=datetime(2026, 11, 20, 12, 0))
    result = make_ingestor(db, source).run(until=datetime(2026, 11, 20, 14, 0))
    assert result.status == "SUCCESS"
    with db() as s:
        cnrs = [c.cnr for c in s.execute(select(Case)).scalars()]
        assert len(cnrs) == len(set(cnrs)) == 2, f"duplicate canonical cases: {cnrs}"
        events = s.execute(select(CaseEvent).where(CaseEvent.event_type == "CASE_CREATED")).scalars().all()
        assert len(events) == 2, "CASE_CREATED must fire exactly once per CNR"


# ---------------------------------------------------------------- 6
def test_repeated_full_synchronization_is_idempotent(db):
    source = FakeSource([make_record()])
    r1 = make_ingestor(db, source).run(until=datetime(2026, 11, 20, 12, 0), full=False)
    # full window again: same records, upserted, nothing new
    r2 = make_ingestor(db, source).run(until=datetime(2026, 11, 20, 13, 0), full=True)
    assert r2.status == "SUCCESS"
    with db() as s:
        cases = s.execute(select(Case)).scalars().all()
        assert len(cases) == 1
        # routed once, not twice
        routed_events = s.execute(
            select(CaseEvent).where(CaseEvent.event_type == "ROUTED")
        ).scalars().all()
        assert len(routed_events) == 1
    r3 = make_ingestor(db, source).run(until=datetime(2026, 11, 20, 14, 0), full=True)
    assert r3.status == "SUCCESS"
    with db() as s:
        assert len(s.execute(select(Case)).scalars().all()) == 1


# ---------------------------------------------------------------- 7
def test_record_created_after_its_marking_timestamp_is_caught(db):
    """The WP/47321/2026 race: marked 15:52, middleware record created 16:07.

    A marked-window fetch at 16:00 cannot see the record (it does not exist
    yet), and the next marked window (16:00-18:00] selects nothing because
    the marking time is already behind the window start. Selecting by
    updated_at, the very next run catches it.
    """
    rec = make_record(
        marked_government_case_at="2026-11-12 15:52:10",
        created_at="2026-11-12 16:07:11",
        updated_at="2026-11-12 16:07:11",
    )
    source = FakeSource([rec])

    # run ending 16:00: the record does not exist yet -> nothing ingested
    r1 = make_ingestor(db, source).run(until=datetime(2026, 11, 12, 16, 0))
    assert r1.status == "SUCCESS" and r1.records_fetched == 0
    with db() as s:
        assert s.execute(select(Case)).scalar_one_or_none() is None

    # next run selects by updated_at -> 16:07 falls inside (16:00, 18:00]
    r2 = make_ingestor(db, source).run(until=datetime(2026, 11, 12, 18, 0))
    assert r2.status == "SUCCESS"
    with db() as s:
        case = s.execute(select(Case)).scalar_one()
        assert case.cnr == rec["cnr"]
        assert case.source_created_at == datetime(2026, 11, 12, 16, 7, 11)


# ---------------------------------------------------------------- 8
def test_database_transaction_failure_rolls_back_everything(db):
    source = FakeSource([make_record()])
    ingestor = make_ingestor(db, source)

    def broken_upsert(session, rec, now):
        raise RuntimeError("boom: simulated mid-batch database failure")

    ingestor._upsert_record = broken_upsert
    result = ingestor.run(until=datetime(2026, 11, 20, 12, 0))
    assert result.status == "FAILED"
    assert "transaction" in result.error
    with db() as s:
        assert s.execute(select(Case)).scalar_one_or_none() is None, "partial batch must not survive"
        assert get_watermark(db) is None, "watermark must not advance when the batch fails"
        run = s.execute(select(FetchRun).order_by(FetchRun.id.desc())).scalars().first()
        assert run.status == "FAILED"
        assert run.error and "transaction" in run.error


# ---------------------------------------------------------------- 9
def test_concurrent_fetch_protection_skips_second_run(db, engine):
    from app.services.ingestion.ingestor import _ADVISORY_LOCK_KEY_API

    source = FakeSource([make_record()])
    ingestor = make_ingestor(db, source)

    # hold the advisory lock, as another in-flight run would
    with engine.connect() as other:
        got = other.execute(
            text("SELECT pg_try_advisory_lock(:k)"), {"k": _ADVISORY_LOCK_KEY_API}
        ).scalar()
        assert got, "test setup: could not acquire the advisory lock"
        try:
            result = ingestor.run(until=datetime(2026, 11, 20, 12, 0))
            assert result.status == "SKIPPED_CONCURRENT"
            with db() as s:
                assert s.execute(select(Case)).scalar_one_or_none() is None
                run = s.execute(select(FetchRun)).scalars().one()
                assert run.status == "SKIPPED_CONCURRENT"
        finally:
            other.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": _ADVISORY_LOCK_KEY_API})
            other.commit()

    # lock released: the same run now succeeds
    result = ingestor.run(until=datetime(2026, 11, 20, 12, 0))
    assert result.status == "SUCCESS"
    with db() as s:
        assert s.execute(select(Case)).scalar_one() is not None


# ---------------------------------------------------------------- 10
def test_update_to_existing_cnr_never_overwrites_officer_work(db):
    from app.services.workflow import service as workflow

    source = FakeSource([make_record()])
    make_ingestor(db, source).run(until=datetime(2026, 11, 20, 12, 0))

    with db() as s:
        case = s.execute(select(Case)).scalar_one()
        # nodal officer assigns an ASO (of the routed department) and the ASO files a milestone
        from app.models import Department, User, UserRole

        school = s.execute(
            select(Department).where(Department.name == "School Education")
        ).scalar_one()
        aso_id = s.execute(
            select(User.user_id).where(
                User.department_id == school.id, User.role == UserRole.SECTION_ASO
            )
        ).scalars().first()
        workflow.assign_aso(s, case.id, aso_id, "U1101")
        workflow.advance_milestone(s, case.id, "sent_for_vetting", aso_id)
        s.commit()
        aso_before = case.aso_user_id
        vetting_before = case.sent_for_vetting_at
        status_before = case.status

    # the SAME case is re-delivered (feed resend) with a corrected hearing date
    updated = make_record(
        first_hearing_date="15/12/2026",
        updated_at="2026-11-21 10:00:00",
        created_at="2026-11-20 10:05:00",
    )
    source2 = FakeSource([updated])
    result = make_ingestor(db, source2).run(until=datetime(2026, 11, 21, 12, 0))
    assert result.status == "SUCCESS"

    with db() as s:
        cases = s.execute(select(Case)).scalars().all()
        assert len(cases) == 1
        case = cases[0]
        # source data refreshed ...
        assert case.first_hearing_date.isoformat() == "2026-12-15"
        # ... but officer decisions are untouched
        assert case.aso_user_id == aso_before
        assert case.status == status_before
        assert case.sent_for_vetting_at == vetting_before
        assignments = s.execute(select(AsoAssignment)).scalars().all()
        assert len(assignments) == 1, "re-delivery must not create a second assignment"


# ---------------------------------------------------------------- extra
def test_sr_number_transition_updates_case_no_and_wmp_joins_as_proceeding(db):
    """A record fetched while under scrutiny carries SR/... as its case number;
    the same proceeding later arrives with its regular number; a WMP under the
    same CNR is a separate proceeding, not a duplicate."""
    early = make_record(case_no="SR/90001/2026", case_type="WP", updated_at="2026-11-20 10:05:00")
    source = FakeSource([early])
    make_ingestor(db, source).run(until=datetime(2026, 11, 20, 12, 0))

    regular = make_record(case_no="WP/90001/2026", updated_at="2026-11-22 09:00:00")
    wmp = make_record(
        sr_no="SR/90004/2026", case_no="WMP/90004/2026", case_type="WMP",
        updated_at="2026-11-22 09:30:00",
    )
    source2 = FakeSource([regular, wmp])
    make_ingestor(db, source2).run(until=datetime(2026, 11, 22, 12, 0))

    with db() as s:
        case = s.execute(select(Case)).scalar_one()
        assert case.case_no == "WP/90001/2026", "SR/... must be refreshed to the regular number"
        assert case.case_type == "WP"
        proceedings = case.proceedings
        assert sorted(p.case_no for p in proceedings) == ["WMP/90004/2026", "WP/90001/2026"]
        assert [p.is_main for p in proceedings].count(True) == 1
        main = next(p for p in proceedings if p.is_main)
        assert main.case_no == "WP/90001/2026", "the WP is the main proceeding, not the WMP"


def test_unroutable_government_case_goes_to_review_not_the_void(db):
    """Feed only returns Registry-marked government cases; if routing fails the
    case must be NOT_DECIDED + needs_review (visible), never dropped."""
    rec = make_record(respondents="R-1 The Executive Engineer, Some New Board, Hosur")
    make_ingestor(db, FakeSource([rec])).run(until=datetime(2026, 11, 20, 12, 0))
    with db() as s:
        case = s.execute(select(Case)).scalar_one()
        assert case.status == CaseStatus.NOT_DECIDED
        assert case.needs_review is True
        assert case.review_reason == "UNMATCHED_GOVERNMENT_RESPONDENT"
        events = [e.event_type for e in case.events]
        assert "ROUTING_FAILED" in events


# ---------------------------------------------------------------- 11
def test_source_text_correction_lands_when_proceeding_is_unchanged(db):
    """A feed correction that touches only petitioner/respondent text (every
    proceeding field identical) must still refresh the canonical case - the
    early "unchanged" return used to skip the source-text refresh entirely."""
    from app.models import Department, User, UserRole
    from app.services.workflow import service as workflow

    make_ingestor(db, FakeSource([make_record()])).run(until=datetime(2026, 11, 20, 12, 0))
    school_id = aso_id = None
    with db() as s:
        case = s.execute(select(Case)).scalar_one()
        school = s.execute(
            select(Department).where(Department.name == "School Education")
        ).scalar_one()
        aso_id = s.execute(
            select(User.user_id).where(
                User.department_id == school.id, User.role == UserRole.SECTION_ASO
            )
        ).scalars().first()
        school_id = school.id
        workflow.assign_aso(s, case.id, aso_id, "U1101")
        s.commit()

    corrected = make_record(
        petitioner_name="சு. லட்சுமி (திருத்தம்)",
        respondents="R-1 The Secretary to Government, Higher Education Department, Secretariat, Chennai 600 009",
        updated_at="2026-11-21 09:00:00",
    )
    result = make_ingestor(db, FakeSource([corrected])).run(until=datetime(2026, 11, 21, 12, 0))
    assert result.status == "SUCCESS"
    assert result.updated == 1 and result.unchanged == 0

    with db() as s:
        case = s.execute(select(Case)).scalar_one()
        assert case.petitioner_name == "சு. லட்சுமி (திருத்தம்)"
        assert case.respondents == corrected["respondents"]
        # officer work is untouched by a source-text correction
        assert case.status == CaseStatus.WITH_ASO
        assert case.aso_user_id == aso_id
        assert case.routed_department_id == school_id, "routing decisions are never re-made"
        assert len(s.execute(select(AsoAssignment)).scalars().all()) == 1


# ---------------------------------------------------------------- 12
def test_success_run_records_actual_completion_time(db):
    """fetch_runs.finished_at must be the completion time, not the start
    (ingestion duration and monitoring depend on it)."""
    clock_times = [datetime(2026, 11, 20, 12, 0), datetime(2026, 11, 20, 12, 4, 59)]

    def clock():
        return clock_times.pop(0) if len(clock_times) > 1 else clock_times[0]

    ingestor = Ingestor(
        db, FakeSource([make_record()]), settings=SETTINGS,
        source_kind=IngestSourceKind.API, clock=clock,
    )
    result = ingestor.run(until=datetime(2026, 11, 20, 12, 0))
    assert result.status == "SUCCESS"
    with db() as s:
        run = s.execute(select(FetchRun)).scalar_one()
        # finished_at is timestamptz -> read back tz-aware; compare the instant
        finished = run.finished_at.replace(tzinfo=None) if run.finished_at.tzinfo else run.finished_at
        assert finished == datetime(2026, 11, 20, 12, 4, 59)
        assert finished != run.window_until, "the window end is not the finish time"
