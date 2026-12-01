"""The ingestion pipeline: one transactional, idempotent, auditable run.

The old job's fatal sequence was:

    save cursor -> commit -> HTTP fetch            (ccms_fetch.py, main())

If the HTTP call failed, the window was permanently lost. This ingestor
reverses it: everything produced by a run - case upserts, proceedings,
routing, events, the fetch audit row and the watermark advance - commits in
ONE database transaction. If anything fails, nothing advances and the next
run fetches the same window again.

Other guarantees:

* Exactly one canonical case per CNR; proceedings keyed by (cnr, sr_no)
  (a WP and its WMP share a CNR - see findings.md).
* Re-delivery of an existing record updates source fields only; workflow
  state, routing decisions and ASO assignments are never touched.
* Concurrent runs: the second run exits as SKIPPED_CONCURRENT (Postgres
  session-level advisory lock); it never interleaves with the first.
* Every attempt is recorded in fetch_runs, failures included, so ingestion
  health is visible without reading logs.
"""
from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime, timedelta

from sqlalchemy import func, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.models import (
    Case,
    CaseEvent,
    CaseProceeding,
    CaseStatus,
    Department,
    FetchRun,
    FetchRunStatus,
    IngestSourceKind,
    IngestWatermark,
    RoutingSource,
)
from app.services.ingestion.records import MiddlewareCase
from app.services.ingestion.sources import ApiSource, CsvSource
from app.util import utcnow

log = logging.getLogger("ccms.ingest")

# advisory-lock key space (arbitrary 64-bit constants)
_ADVISORY_LOCK_KEY_API = 726261001
_ADVISORY_LOCK_KEY_CSV = 726261002

MAIN_PREFERRED_OVER = {"WMP"}  # a WMP is a child petition; prefer the main case type

# routing rules type: respondents -> RoutingResult-like object (has .department)
RouteFn = Callable[[str], object]


def pick_main_proceeding(proceedings: list[CaseProceeding]) -> CaseProceeding | None:
    """Choose the main proceeding of a CNR: prefer non-WMP, then earliest scrutiny."""
    if not proceedings:
        return None
    pool = [p for p in proceedings if p.case_type not in MAIN_PREFERRED_OVER] or proceedings
    return min(
        pool,
        key=lambda p: (p.registered_sr_at or p.efiled_at or datetime.min, p.sr_no),
    )


class IngestResult:
    """Summary of one ingestion run (mirrors the fetch_runs row)."""

    def __init__(self, run_id: int | None, status: str, **kw):
        self.run_id = run_id
        self.status = status
        self.records_fetched = kw.get("records_fetched", 0)
        self.inserted = kw.get("inserted", 0)
        self.updated = kw.get("updated", 0)
        self.unchanged = kw.get("unchanged", 0)
        self.invalid = kw.get("invalid", 0)
        self.attempts = kw.get("attempts", 1)
        self.error = kw.get("error")
        self.window_since = kw.get("window_since")
        self.window_until = kw.get("window_until")
        self.cursor_after = kw.get("cursor_after")

    def __repr__(self) -> str:  # pragma: no cover - logging helper
        return (
            f"<IngestResult {self.status} fetched={self.records_fetched} "
            f"inserted={self.inserted} updated={self.updated} unchanged={self.unchanged} invalid={self.invalid}>"
        )


class Ingestor:
    def __init__(
        self,
        session_factory: sessionmaker[Session],
        source: ApiSource | CsvSource,
        *,
        settings: Settings,
        route_fn: RouteFn | None = None,
        clock: Callable[[], datetime] | None = None,
        source_kind: IngestSourceKind | None = None,
    ) -> None:
        self.session_factory = session_factory
        self.source = source
        self.settings = settings
        # routing rules are injected so they live in exactly one place
        # (routing_service.respondent_rules, shared with the ML service)
        if route_fn is None:
            from routing_service.respondent_rules import route_respondents

            route_fn = route_respondents
        self.route_fn = route_fn
        self.clock = clock or utcnow
        if source_kind is None:
            source_kind = (
                IngestSourceKind.API if isinstance(source, ApiSource) else IngestSourceKind.CSV
            )
        self.source_kind = source_kind
        self.watermark_key = (
            "api_updated_at" if self.source_kind == IngestSourceKind.API else "csv_backfill_at"
        )
        self._advisory_key = (
            _ADVISORY_LOCK_KEY_API if self.source_kind == IngestSourceKind.API else _ADVISORY_LOCK_KEY_CSV
        )

    # ------------------------------------------------------------------
    def run(self, *, until: datetime | None = None, full: bool = False) -> IngestResult:
        """Run one ingestion pass.

        ``full=True`` fetches the complete history (backfill/reconciliation)
        instead of the incremental window.
        """
        now = until or self.clock()
        engine = self.session_factory.kw["bind"]

        # concurrency protection: a session-level advisory lock, so it survives
        # the watermark read/commit and is released even if the run crashes
        with engine.connect() as lock_conn:
            got_lock = lock_conn.execute(
                text("SELECT pg_try_advisory_lock(:k)"), {"k": self._advisory_key}
            ).scalar()
            if not got_lock:
                return self._record_skipped(now)
            try:
                return self._run_locked(now, full)
            finally:
                lock_conn.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": self._advisory_key})
                lock_conn.commit()

    # ------------------------------------------------------------------
    def _run_locked(self, now: datetime, full: bool) -> IngestResult:
        started = self.clock()

        watermark = None
        if not full:
            with self.session_factory() as s:
                row = s.execute(
                    select(IngestWatermark).where(IngestWatermark.key == self.watermark_key)
                ).scalar_one_or_none()
                watermark = row.value if row else None

        overlap = timedelta(minutes=self.settings.ingest_overlap_minutes)
        if full:
            since: datetime | None = datetime(2000, 1, 1)
        else:
            base = watermark if watermark is not None else datetime(2026, 1, 1)
            since = min(base - overlap, now)

        # fetch outside any data transaction (the HTTP call may retry for a while)
        try:
            if self.source_kind == IngestSourceKind.API:
                records, attempts = self.source.fetch_window(since or datetime(2000, 1, 1), now)
            else:
                records, attempts = (
                    self.source.fetch_window(None, now) if full else self.source.fetch_window(since, now)
                )
        except Exception as exc:
            # ANY fetch failure (network, HTTP 5xx after retries, timeout, bad
            # payload) records a FAILED run and leaves the watermark untouched
            log.error("ingestion failed: %s", exc)
            attempts = self.source.max_attempts if isinstance(self.source, ApiSource) else 1
            return self._record_failed(since, now, error=f"{exc.__class__.__name__}: {exc}", attempts=attempts)

        cursor_before = watermark
        inserted = updated = unchanged = invalid = 0

        # ONE transaction: upserts + watermark + audit row
        try:
            with self.session_factory() as session:
                with session.begin():
                    for rec in records:
                        try:
                            MiddlewareCase.model_validate(rec.model_dump())
                        except Exception:
                            invalid += 1
                            continue
                        outcome = self._upsert_record(session, rec, now)
                        if outcome == "inserted":
                            inserted += 1
                        elif outcome == "updated":
                            updated += 1
                        else:
                            unchanged += 1

                    session.execute(
                        pg_insert(IngestWatermark)
                        .values(key=self.watermark_key, value=now)
                        .on_conflict_do_update(
                            index_elements=[IngestWatermark.key],
                            set_={"value": now, "updated_at": func.now()},
                        )
                    )

                    finished = self.clock()  # completion time, not the start
                    run = FetchRun(
                        source=self.source_kind.value,
                        selection="updated",
                        window_since=since,
                        window_until=now,
                        status=FetchRunStatus.SUCCESS,
                        attempts=attempts,
                        records_fetched=len(records),
                        inserted=inserted,
                        updated=updated,
                        unchanged=unchanged,
                        invalid=invalid,
                        cursor_before=cursor_before,
                        cursor_after=now,
                        finished_at=finished,
                    )
                    session.add(run)
                    session.flush()
                    run_id = run.id
        except Exception as exc:
            # the batch AND the watermark rolled back - record the failure only
            log.exception("ingestion transaction failed; nothing committed")
            return self._record_failed(since, now, error=f"transaction: {exc}")

        log.info(
            "ingest SUCCESS source=%s window=(%s, %s] fetched=%d inserted=%d updated=%d unchanged=%d invalid=%d",
            self.source_kind.value, since, now, len(records), inserted, updated, unchanged, invalid,
        )
        return IngestResult(
            run_id,
            FetchRunStatus.SUCCESS.value,
            records_fetched=len(records),
            inserted=inserted,
            updated=updated,
            unchanged=unchanged,
            invalid=invalid,
            attempts=attempts,
            window_since=since,
            window_until=now,
            cursor_after=now,
        )

    # ------------------------------------------------------------------
    def _upsert_record(self, session: Session, rec: MiddlewareCase, now: datetime) -> str:
        """Upsert one middleware record. Returns 'inserted' | 'updated' | 'unchanged'.

        Re-deliveries only refresh source fields; workflow state, routing
        decisions and assignments on the canonical case are never touched.
        """
        case = session.execute(select(Case).where(Case.cnr == rec.cnr)).scalar_one_or_none()
        proceeding = session.execute(
            select(CaseProceeding).where(CaseProceeding.cnr == rec.cnr, CaseProceeding.sr_no == rec.sr_no)
        ).scalar_one_or_none()

        new_case = case is None
        new_proceeding = proceeding is None
        proceeding_changed = new_proceeding  # a new proceeding is a change
        source_changed = False

        if new_case:
            # the canonical case must exist before its proceedings
            case = Case(
                cnr=rec.cnr,
                court=rec.court,
                petitioner_name=rec.petitioner_name,
                respondents=rec.respondents,
                sr_no=rec.sr_no,
                case_no=rec.case_no,
                case_type=rec.case_type,
                first_hearing_date=rec.first_hearing_date,
                marked_government_case_at=rec.marked_government_case_at,
                source_created_at=rec.source_created_at,
                source_updated_at=rec.source_updated_at,
                received_at=now,
                received_via="AUTO_FETCH" if self.source_kind == IngestSourceKind.API else "BACKFILL",
                status=CaseStatus.RECEIVED,
            )
            session.add(case)
            session.flush()  # assigns case.id
            session.add(
                CaseEvent(
                    case_id=case.id,
                    event_type="CASE_CREATED",
                    actor="SYSTEM",
                    detail={"cnr": rec.cnr, "case_no": rec.case_no, "received_via": case.received_via},
                )
            )

        if proceeding is None:
            proceeding = CaseProceeding(
                case_id=case.id,
                cnr=rec.cnr,
                sr_no=rec.sr_no,
                case_no=rec.case_no,
                case_type=rec.case_type,
                first_hearing_date=rec.first_hearing_date,
                raw_first_hearing_date=rec.raw_first_hearing_date,
                efiled_at=rec.efiled_at,
                registered_sr_at=rec.registered_sr_at,
                cnr_issued_at=rec.cnr_issued_at,
                marked_government_case_at=rec.marked_government_case_at,
                source_created_at=rec.source_created_at,
                source_updated_at=rec.source_updated_at,
            )
            session.add(proceeding)
        else:
            for field, value in (
                ("case_no", rec.case_no),
                ("case_type", rec.case_type),
                ("first_hearing_date", rec.first_hearing_date),
                ("raw_first_hearing_date", rec.raw_first_hearing_date),
                ("efiled_at", rec.efiled_at),
                ("registered_sr_at", rec.registered_sr_at),
                ("cnr_issued_at", rec.cnr_issued_at),
                ("marked_government_case_at", rec.marked_government_case_at),
                ("source_created_at", rec.source_created_at),
                ("source_updated_at", rec.source_updated_at),
            ):
                if getattr(proceeding, field) != value:
                    setattr(proceeding, field, value)
                    proceeding_changed = True

        # source-text refresh runs BEFORE the unchanged decision: a feed
        # correction that touches only petitioner/respondent text leaves every
        # proceeding field equal and must still land on the canonical case.
        # Never regress to an older re-delivery.
        older = (
            rec.source_updated_at is not None
            and case.source_updated_at is not None
            and rec.source_updated_at < case.source_updated_at
        )
        if not older:
            for field, value in (
                ("court", rec.court),
                ("petitioner_name", rec.petitioner_name),
                ("respondents", rec.respondents),
            ):
                if getattr(case, field) != value:
                    setattr(case, field, value)
                    source_changed = True

        if not proceeding_changed and not source_changed:
            return "unchanged"

        # (re)pick the main proceeding and sync canonical source fields
        proceedings = list(
            session.execute(select(CaseProceeding).where(CaseProceeding.case_id == case.id)).scalars()
        )
        main = pick_main_proceeding(proceedings)
        for p in proceedings:
            p.is_main = p is main
        if main is not None:
            case.sr_no = main.sr_no
            case.case_no = main.case_no
            case.case_type = main.case_type
            case.first_hearing_date = main.first_hearing_date
            case.marked_government_case_at = main.marked_government_case_at
            case.source_created_at = main.source_created_at
            case.source_updated_at = main.source_updated_at

        # routing only for brand-new cases (never overwrite a decision)
        if new_case:
            self._route_new_case(session, case)

        if new_proceeding and not new_case:
            session.add(
                CaseEvent(
                    case_id=case.id,
                    event_type="PROCEEDING_ADDED",
                    actor="SYSTEM",
                    detail={"sr_no": rec.sr_no, "case_no": rec.case_no, "case_type": rec.case_type},
                )
            )
        return "inserted" if (new_case or new_proceeding) else "updated"

    # ------------------------------------------------------------------
    def _route_new_case(self, session: Session, case: Case) -> None:
        result = self.route_fn(case.respondents)
        dept_name = getattr(result, "department", None)
        if dept_name:
            dept = session.execute(
                select(Department).where(Department.name == dept_name)
            ).scalar_one_or_none()
            if dept is not None:
                case.routed_department_id = dept.id
                case.routed_at = case.received_at
                case.routing_source = RoutingSource.AUTO_RULES
                case.routing_reason = getattr(result, "evidence", "")
                case.status = CaseStatus.WITH_DEPARTMENT
                session.add(
                    CaseEvent(
                        case_id=case.id,
                        event_type="ROUTED",
                        actor="SYSTEM",
                        detail={
                            "department": dept_name,
                            "confidence": getattr(result, "confidence", None),
                            "evidence": getattr(result, "evidence", ""),
                            "secondary_departments": getattr(result, "secondary_departments", []),
                        },
                    )
                )
                return
        # The feed only returns cases the Registry marked as government cases,
        # so an unresolved case is a ROUTING GAP for human review - never a
        # reason to drop it or to mark it as a non-government case.
        unmatched = list(getattr(result, "unmatched_governmental", []) or [])
        case.status = CaseStatus.NOT_DECIDED
        case.needs_review = True
        case.review_reason = "UNMATCHED_GOVERNMENT_RESPONDENT" if unmatched else "NO_DEPARTMENT_MATCHED"
        session.add(
            CaseEvent(
                case_id=case.id,
                event_type="ROUTING_FAILED",
                actor="SYSTEM",
                detail={"review_reason": case.review_reason, "unmatched": unmatched[:5]},
            )
        )

    # ------------------------------------------------------------------
    def _record_skipped(self, now: datetime) -> IngestResult:
        with self.session_factory() as session:
            with session.begin():
                run = FetchRun(
                    source=self.source_kind.value,
                    selection="updated",
                    status=FetchRunStatus.SKIPPED_CONCURRENT,
                    attempts=1,
                    error="another ingestion run holds the advisory lock",
                    window_until=now,
                    finished_at=utcnow(),
                )
                session.add(run)
                session.flush()
                return IngestResult(run.id, FetchRunStatus.SKIPPED_CONCURRENT.value, error="concurrent run")

    def _record_failed(
        self, since: datetime | None, now: datetime, *, error: str, attempts: int = 1
    ) -> IngestResult:
        with self.session_factory() as session:
            with session.begin():
                run = FetchRun(
                    source=self.source_kind.value,
                    selection="updated",
                    window_since=since,
                    window_until=now,
                    status=FetchRunStatus.FAILED,
                    attempts=attempts,
                    error=error,
                    finished_at=utcnow(),
                )
                session.add(run)
                session.flush()
                return IngestResult(
                    run.id, FetchRunStatus.FAILED.value, error=error, attempts=attempts,
                    window_since=since, window_until=now,
                )
