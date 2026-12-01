"""Test fixtures: a real PostgreSQL test database.

Test database resolution order:
1. CCMS_TEST_DATABASE_URL environment variable (CI / docker-compose: point it
   at the postgres service);
2. an embedded PostgreSQL (pip package ``pgserver``), cluster in the
   repo-local .pgserver directory (socket only), database ``ccms_test``.

In both cases a missing database is created automatically (the connecting
role needs CREATEDB; the ``postgres`` superuser has it), so a fresh checkout
can simply run pytest — no manual ``CREATE DATABASE`` and no ``psql`` needed.

The application database URL is forced to the test database BEFORE any
``app.*`` import, so every component under test (engine, session factory,
ingestor) runs against the same real Postgres instance. SQLite is never
used: the schema relies on partial unique indexes and advisory locks.
"""
from __future__ import annotations

import os
import sys
import warnings
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
for p in (str(REPO), str(REPO / "backend"), str(REPO / "scripts")):
    if p not in sys.path:
        sys.path.insert(0, p)

warnings.filterwarnings("ignore", category=DeprecationWarning)


def _create_test_database(url: str) -> None:
    """Create the database named in ``url`` if the server does not have it yet.

    Fresh checkouts have no test database (and Windows machines often have no
    ``psql`` on PATH), so the suite creates it itself instead of erroring with
    'database "ccms_test" does not exist'.
    """
    import psycopg
    from sqlalchemy.engine import make_url

    parsed = make_url(url)
    name = parsed.database or "ccms_test"
    admin = parsed.set(drivername="postgresql", database="postgres")
    try:
        conn = psycopg.connect(admin.render_as_string(hide_password=False))
    except psycopg.errors.InvalidCatalogName:  # servers without a postgres database
        conn = psycopg.connect(
            admin.set(database="template1").render_as_string(hide_password=False)
        )
    with conn:
        conn.autocommit = True
        if conn.execute("SELECT 1 FROM pg_database WHERE datname = %s", (name,)).fetchone():
            return
        safe = name.replace('"', '""')
        try:
            conn.execute(f'CREATE DATABASE "{safe}"')
        except psycopg.errors.InsufficientPrivilege as exc:
            raise RuntimeError(
                f"Test database {name!r} does not exist and this role may not "
                f"create databases. Create it once as a superuser, e.g.:\n"
                f"  psql -h <host> -U postgres -d postgres -c 'CREATE DATABASE {name};'"
            ) from exc


def _test_database_url() -> str:
    url = os.environ.get("CCMS_TEST_DATABASE_URL")
    if url:
        _create_test_database(url)
        return url
    try:
        import pgserver
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError(
            "No test database: set CCMS_TEST_DATABASE_URL to a PostgreSQL URL "
            "(integration tests must run against real PostgreSQL, not SQLite)"
        ) from exc
    server = pgserver.get_server(REPO / ".pgserver", cleanup_mode=None)
    base = server.get_uri()
    import psycopg

    with psycopg.connect(base) as conn:
        conn.autocommit = True
        exists = conn.execute("SELECT 1 FROM pg_database WHERE datname = 'ccms_test'").fetchone()
        if not exists:
            conn.execute("CREATE DATABASE ccms_test")
    return f"postgresql+psycopg://postgres:@/ccms_test?host={REPO / '.pgserver'}"


TEST_DATABASE_URL = _test_database_url()
os.environ["CCMS_DATABASE_URL"] = TEST_DATABASE_URL

import pytest  # noqa: E402
from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

from app.models import Base  # noqa: E402


@pytest.fixture(scope="session")
def engine():
    eng = create_engine(TEST_DATABASE_URL, pool_pre_ping=True)
    yield eng
    eng.dispose()


@pytest.fixture()
def db(engine):
    """Fresh schema per test + seeded departments and users."""
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(bind=engine, autoflush=False, future=True)
    with Session() as session:
        from seed_departments import seed_departments, seed_users

        by_name = seed_departments(session)
        seed_users(session, by_name)
        session.commit()
    yield Session
    from sqlalchemy.orm import close_all_sessions

    close_all_sessions()


@pytest.fixture()
def session_factory(db):
    return db


def make_record(**overrides) -> dict:
    """A minimal valid middleware record (as the API would return it)."""
    base = {
        "cnr": "HCMA010000012026",
        "sr_no": "SR/90001/2026",
        "case_no": "WP/90001/2026",
        "case_type": "WP",
        "court": "Madras",
        "petitioner_name": "சு. லட்சுமி",
        "respondents": "R-1 The Secretary to Government, School Education Department, Secretariat, Chennai 600 009",
        "marked_government_case_at": "2026-11-20 10:00:00",
        "first_hearing_date": "02/12/2026",
        "efiled_at": "2026-11-18 09:00:00",
        "registered_sr_at": "2026-11-19 09:00:00",
        "cnr_issued_at": "2026-11-19 10:00:00",
        "created_at": "2026-11-20 10:05:00",
        "updated_at": "2026-11-20 10:05:00",
    }
    base.update(overrides)
    return base


class FakeSource:
    """In-process source for API-mode tests: canned failures and windows.

    Mirrors the middleware semantics that matter for ingestion:
    * selection by updated_at (since, until];
    * a record only exists from its created_at onward (as_of);
    * optional scripted failures to test retries;
    * optional re-delivery of previously returned records.
    """

    def __init__(self, records: list[dict], *, fail_times: int = 0, resend: bool = False):
        self.records = [dict(r) for r in records]
        self.fail_times = fail_times   # first N fetch_window calls raise
        self.resend = resend           # return every earlier record again
        self.calls = 0
        self.returned: list[dict] = []
        self.max_attempts = 5

    def fetch_window(self, since, until):
        from datetime import datetime

        from app.services.ingestion.records import MiddlewareCase

        self.calls += 1
        if self.calls <= self.fail_times:
            raise ConnectionError("middleware unavailable (scripted failure)")
        out = []
        for r in self.records:
            created = datetime.fromisoformat(r["created_at"])
            updated = datetime.fromisoformat(r["updated_at"])
            if since is not None and not (since < updated <= until):
                continue
            if created > until:  # as_of: the record does not exist yet
                continue
            out.append(MiddlewareCase.from_feed(r))
        if self.resend and self.returned:
            out = list(self.returned) + out
        self.returned = list(self.returned) + [dict(r) for r in out]
        return out, 1
