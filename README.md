# CCMS — Court Case Monitoring System (rebuild)

Making sure every High Court case filed against the Tamil Nadu Government
reaches the right officer in time to reply. This repository contains
**milestones 1–5 of the rebuild**: reliable ingestion, department routing and
case workflow, the e-filing classification service, the officer-facing
frontend, and the grounded case assistant — with the full
automated test suite, including tests that run against the real historical
data and the supplied vendor mock middleware.

**Start with [`findings.md`](findings.md)** — the verified diagnosis of the
old system (why cases reached officers too late, with numbers) and the
reasoning behind every design decision below.

## Architecture

```text
┌────────────────────┐   GET /api/cases?by=updated    ┌──────────────────────┐
│ High Court          │ ◄───────────────────────────── │ ingest worker         │
│ middleware (mock)   │   httpx + backoff + retries    │ (APScheduler process, │
│  code/mock_hc_      │                                │  every 2 hours)        │
│  middleware.py      │ ────────────────────────►      └──────────┬───────────┘
└────────────────────┘   CSV snapshot backfill/                  │ one transaction:
                         reconciliation (data/hc_….csv)          │ upsert + watermark
                                                     ┌──────────▼───────────┐
┌────────────────────┐   REST (rules + TF-IDF/LogReg) │ PostgreSQL             │
│ e-filing routing    │ ◄───────────────────────────── │ cases · proceedings    │
│ service (Phase C)   │                                │ events · assignments   │
│ routing_service/    │                                │ fetch_runs · watermark │
│  :8010              │                                │ legacy staging         │
└─────────▲──────────┘                                └──────────▲───────────┘
          │ POST /api/routing/efiling-suggest (proxy,             │ SQLAlchemy 2
          │ 503+manual-review if down)                             │
┌─────────┴────────────────────────────────────────────────────── ─┴──────────┐
│ FastAPI backend  app/main.py :8000                                            │
│  cases · departments · review queues · routing · workflow · ingestion status │
└──────────────────────────────────────────────────────────────────────────────┘
```

- **Canonical case identity = CNR** (`UNIQUE(cnr)`); every proceeding is
  preserved under `(cnr, sr_no)` — one CNR can hold a WP *and* its WMP, and a
  `case_no` starts as `SR/…` (scrutiny) before becoming `WP/…` while `sr_no`
  stays stable.
- At most **one ACTIVE ASO assignment** per case — partial unique index + service check.
- All 6,528 legacy CCMS rows are staged verbatim; conflicting legacy
  assignments (103 proceedings held by two ASOs — ticket T-102) are flagged
  for review, never silently resolved.
- Deterministic routing rules live in exactly one module,
  `routing_service/respondent_rules.py`, used by both the ingestor and the ML
  service (and pinned to `data/ai/departments.csv` by a test).

## Quickstart (local)

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

# 1. PostgreSQL (any 16+ instance), or: docker compose up -d db
export CCMS_DATABASE_URL='postgresql+psycopg://ccms:ccms@localhost:5432/ccms'

# 2. schema (Alembic)
cd backend && alembic upgrade head && cd ..

# 3. one-shot historical import: departments + users + HC snapshot backfill
#    (6,198 rows -> 4,997 canonical cases, all routed) + legacy merge
#    (6,528 rows staged, conflicts flagged for review)
python scripts/import_historical_data.py

# 4. the High Court mock feed (vendor code, realistic failures/resends)
python code/mock_hc_middleware.py &          # :8025

# 5. API + ingestion worker + e-filing ML service
cd backend && uvicorn app.main:app --port 8000 &            # http://localhost:8000/ = CCMS frontend
python -m app.workers.scheduler &                            # every 2 hours, own process
cd .. && uvicorn routing_service.main:app --port 8010 &      # Phase C ML
```

Reconciliation at any time (idempotent): `python scripts/backfill_cases.py`.
The ML artifacts are committed; retrain deterministically with
`python scripts/train_router.py`.

### Frontend + assistant (Milestones 4-5)

The frontend is one self-contained page served by the backend at
http://localhost:8000/ — no build step, no npm. The top-right demo role
selector previews Deputy Secretary, department nodal officer, section ASO,
and CCMS cell workspaces. Nodal officers see their department's incoming and
returned queue and assign ASOs; ASOs see only cases actively assigned to
their selected demo identity and can reject or send drafts for vetting.
These are presentation views, not real authentication or authorization.
The Deputy Secretary dashboard uses a single aggregate API and includes
workflow-stage counts, department workload, measured milestone-delay charts,
overdue counter deadlines, and the WP/47321/2026 priority case. The human
review queue supports explicit resolution of legacy ASO conflicts and
ambiguous routing, with an audit event for each decision. The page also
includes case search/detail, print view, department queues, and the assistant.

The assistant answers questions about cases, departments, hearings and
workflow, grounded in retrieved CCMS records. It is off until you give it a
key (it answers 503 with a clear message instead of guessing). Configure the
key in the server environment; for Docker Compose, put it in the repository
root `.env` file so Compose can pass it into the backend container:

```bash
export CCMS_ASSISTANT_API_KEY='your-gemini-api-key'   # server-side only, never sent to the browser
# Optional override; default is gemini-3.5-flash-lite
export CCMS_ASSISTANT_MODEL='gemini-3.5-flash-lite'
```

Guardrails (all covered by tests): answers only from retrieved records;
every cited case number is validated against them (invented citations are
stripped and reported); case text is sent as data inside `<record>` tags
with a system prompt that forbids following embedded instructions; no legal
advice; unreachable/no-key model fails honestly.

## Tests

```bash
# Run against real PostgreSQL (never SQLite)
export CCMS_TEST_DATABASE_URL='postgresql+psycopg://ccms:ccms@localhost:5432/ccms_test'
#   or: pip install pgserver  (embedded PostgreSQL, used automatically when unset)
pytest backend/tests routing_service/tests
```

Covered: the ten ingestion failure modes (failed fetches don't advance the
watermark; the create-after-marking race that lost WP/47321; duplicate
re-delivery; transaction rollback; concurrent-run lock; re-delivery never
overwrites officer work), the ten routing scenarios + all 2,000 labelled
e-filings + all 6,198 real HC rows, the workflow rules, the API, ML quality
gates and reproducibility, the grounded assistant (grounding, prompt-injection
resistance, citation validation, retry and no-key paths — the Gemini API is
mocked, no key needed), the frontend (page served, hearing-window filters, demo role selector and
keyboard-focusable case rows), dashboard aggregate calculations, explicit
human-review resolution and audit history, and the **real historical dataset end to end**
(4,997 canonical / 6,198 proceedings / 6,528 legacy rows / WP/47321 present,
routed to Public, hearing 2026-11-25). A dedicated historical dashboard test
asserts the 4,997 case total, all 38 departments, Mr. Senthil's case and
non-empty measured delay samples from the supplied data — not fabricated
fixtures. The historical integration module imports the actual pack files,
so it must not be replaced by mocked examples. The historical suite also reproduces the original failure against the supplied mock middleware and proves the fix.

## Configuration

All settings are environment variables with a `CCMS_` prefix (see
[`.env.example`](.env.example)): database URL, middleware URL, source
(`api`/`csv`), window/overlap/backoff/timeout, routing-service URL, CORS,
assistant key/model.

## API

`GET /api/health` · `GET /api/dashboard/summary` (aggregate counts, department
workload, status distribution, measured delay medians, priority case) ·
`GET /api/demo/users` (role-preview directory, no mobile numbers) ·
`GET /api/cases?status=&department=&assigned_to=&needs_review=&hearing_from=&hearing_to=&q=&page=`
· `GET /api/cases/{id}` / `GET /api/cases/by-cnr/{cnr}` (proceedings,
assignments, events, legacy rows) · `POST /api/cases/{id}/assign-aso` ·
`POST /api/cases/{id}/reject` · `POST /api/cases/{id}/route` ·
`POST /api/cases/{id}/milestone` · `GET /api/departments` (+case counts) ·
`GET /api/departments/{name}/queue` (nodal officer view: new + rejected
cases) · `GET /api/review/queue` · `GET /api/review/{case_id}/options` ·
`POST /api/review/{case_id}/resolve` (audited human decision) · `POST /api/routing/suggest` (deterministic
rules) · `POST /api/routing/efiling-suggest` (ML service proxy) ·
`GET /api/ingest/runs` · `GET /api/ingest/status` · `POST /api/ingest/run` ·
`POST /api/assistant/ask` (grounded Q&A, citations validated) ·
routing service: `POST /api/v1/predict`, `POST /api/v1/predict/batch`,
`GET /health`, `GET /api/v1/rules` · frontend: `GET /` (single-page UI).

Demo acting user: the top-right selector sends `X-Acting-User`, validated
against the users table for audit attribution. This is not production
authentication or role-based authorization. Interactive docs at `/docs`.

## Docker

```bash
docker compose up --build     # db + migrations + backend :8000 + scheduler + routing :8010 + mock :8025
```

## Deployment (next milestone)

Backend (web service) + scheduler (background worker) + managed PostgreSQL
(Neon/Render) + the routing service; scheduled ingestion must keep running
independently of the web service (worker process or a platform cron hitting
`POST /api/ingest/run`). Dockerfiles and `docker-compose.yml` in this
repository already define the same topology.

## Status and roadmap

Implemented: reliable ingestion, department routing and workflow, the
e-filing routing service, the officer-facing role-preview workspaces, the
Deputy Secretary dashboard and audited human-review resolution. The
role selector is intentionally a demo switcher; production authentication
and server-side role authorization are not implemented. The existing global
CCMS assistant is grounded in case records, but the assignment's full
case-specific WhatsApp/help-desk communications integration remains a
separate gap because the supplied WhatsApp export contains OTP traffic only
and the current repository has no help-desk ticket source integration.

The selected small additional feature is conflict-aware human review: 103
same-proceeding legacy assignment conflicts are made actionable, with
explicit ASO choice and preserved history. Remaining work includes deployment
and optional event-driven notifications. The ML department classifier remains
a TF-IDF + Logistic Regression fallback behind deterministic respondent rules;
grouped-CV results are documented in findings.md.
