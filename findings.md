# CCMS Rebuild — Findings

**Milestones 1–3: reliable ingestion, routing + workflow, e-filing classification.**
Full-stack developer case study. Everything below was verified by running code
against the supplied data (`scripts/mine_routing.py`, `scripts/mine_routing2.py`,
`backend/tests/`, `routing_service/tests/`); nothing is taken from the interviews
or tickets on trust.

All 99 automated tests pass against real PostgreSQL (`pytest backend/tests
routing_service/tests`, ~75 s), including the full historical dataset
(6,198 High Court rows, 6,528 legacy CCMS rows) and the supplied vendor mock
middleware end-to-end.

---

## 1. Why court cases reached officers too late — verified causes

### 1.1 WP/47321/2026 (Mr. Senthil's case): three failures, not one

| # | Failure | Evidence | Caught by the rebuild? |
|---|---|---|---|
| 1 | **Cursor committed before the fetch.** `ccms_fetch.py` saved `last_fetched` *before* the HTTP call, so any failed call permanently skipped its 2-hour window. | 151 `ERROR` lines in `logs/ccms_fetch.log` (each = one lost window). Of the 15 CNRs missing from CCMS, 13 were marked on 23 Nov in windows that failed 502/503 — after the last manual sync (20 Nov), so nothing papered over them. | Yes — the batch, the watermark advance and the audit row commit in ONE transaction; a failed call leaves the watermark untouched and the next run refetches the same window. |
| 2 | **Selection by marking timestamp misses records created after their marking.** The middleware creates a record ~15 min after Registry marks it; a marked-window fetch at 16:00 cannot see a record created 16:07, and the next marked window never selects it again (marked 15:52 ≤ since 16:00). | WP/47321: marked 12 Nov 15:52:10, created 16:07:11. 164 HC rows have `created_at` crossing the next even-hour boundary after `marked_government_case_at`. Reproduced against the real vendor mock in `test_original_failure_reproduced_and_fixed_against_real_middleware`. | Yes — selection is `by=updated` (the feed's supported mode) with a 2-hour overlap; the record arrives on the very next run. |
| 3 | **The router cannot read "Public (Services.B) Dept."** — no `Department,` token at all, so the old regex never matches, and even the correct department name `Public` requires an alias. | The old router leaves **1,189 of 6,198** rows unrouted. WP/47321 finally entered CCMS via MANUAL_SYNC on 20 Nov and sat in "Not Decided" for 8 more days because of this. | Yes — alias table + `Public (Services.A/B, Protocol, Special.A)` → `Public`; WP/47321 routes to Public at ingest time. |

### 1.2 Other verified defects

| Ticket | Defect | Verified numbers | Fix |
|---|---|---|---|
| T-102 | Same case under two ASOs | **103 proceedings** in the legacy data are held by >1 active ASO (e.g. WP/21522/2026 under U1128+U1129, CONT P/1864/2026 under U1145+U1152) | `UNIQUE(cnr)` canonical case + partial unique index `uq_aso_active_per_case (case_id) WHERE status='ACTIVE'` + service-level check; legacy conflicts preserved verbatim, flagged `CONFLICTING_LEGACY_ASSIGNMENTS` for review (103 review items) |
| T-103 | Petitioner names truncated | old `sanitize()` cut at 30 bytes → `நா. ராஜேஸ்வரி` stored as `நா. ராஜேஸ்வ` | no truncation anywhere; test asserts every canonical name equals the source string |
| T-104 | Swapped hearing dates | old parser tried `%m/%d/%Y` before `%d/%m/%Y` → **1,066 unique proceedings** carry a date that is *exactly* the dd/mm swap of the High Court's date (my verification; all mismatches are pure swaps, none are stale data) | `dd/mm/yyyy`-only parsing; test asserts every stored date equals the HC feed |
| T-105 | Municipality cases unroutable | WP/41118/2026 was fetched but `routed_department` empty → invisible to the nodal officer | organization rules: `Commissioner, X Municipality/Corporation` → Municipal Administration and Water Supply |
| T-106 | Rejections vanish into a menu nobody checks | WP/30456/2026 rejected 29 Oct, `reassigned_at` empty | rejection releases the assignment and returns the case to the nodal officer's review queue (`/api/departments/{name}/queue`) |
| — | No notifications | 10,756 WhatsApp messages in the gateway log, **100% login OTPs**; zero case notifications | notifications arrive in the Phase F milestone (outbox design documented in README) |

### 1.3 "Duplicates" in the legacy data — what is actually duplicated

6,528 CCMS rows − 4,982 unique CNRs = 1,546 excess rows, but they are two
different things (this is why `UNIQUE(cnr)` alone was not applied blindly):

- **1,397** are a *second proceeding sharing a CNR*: 993 CNRs in the High Court
  feed contain a WP **and** its WMP (e.g. HCMA011018652026 = WP/14228/2026 +
  WMP/43332/2026, with distinct `sr_no`s). Merging them away would delete real
  proceedings that need their own counters.
- **~149** are true duplicate deliveries of the same proceeding — a WP fetched
  early (while under scrutiny, `case_no` = `SR/…`) and again later with its
  regular number: CCMS stored both as separate rows.

So the identity model is: **canonical case per CNR** (the acceptance baseline
expects 4,997 canonical cases), every proceeding preserved under
**`(cnr, sr_no)`** (stable across the SR→WP transition), and the canonical row
carries the *main* proceeding (non-WMP preferred, earliest scrutiny). 210
legacy rows still carry `SR/…` as their case number — re-fetching the same
proceeding through the new pipeline refreshes it.

### 1.4 Where the days actually go (recorded milestones only)

Median / p90 elapsed days between recorded milestones, per unique CNR
(earliest milestone timestamps), computed from the data:

| Stage | median | p90 |
|---|---|---|
| received → routed | 0.00 | 11.94 |
| routed → department action | 1.23 | 6.93 |
| department action → ASO first view | 3.73 | 15.10 |
| **ASO first view → sent for vetting** | **14.00** | **25.03** |
| sent for vetting → vetted | 2.79 | 8.83 |
| **vetted → Secretary approval** | **9.06** | **15.00** |
| Secretary approval → counter filed | 1.74 | 4.09 |

The two recorded bottlenecks are ASO drafting (14 days median) and Secretary
approval (9.06 days). Paper stages (Under Secretary, Law Department) are not
recorded in CCMS and are deliberately not estimated. Stage distribution of the
4,982 unique legacy cases: counter filed 4,222; with ASO 355; vetted 209;
secretary approved 31; with law officer 69; routed awaiting department 50;
not decided 46.

---

## 2. What is implemented in this push

### 2.1 Database schema (PostgreSQL, Alembic migration `d19afb01e0a7`)

`departments` (38 from the supplied `data/ai/departments.csv` — a test pins the
code master to the CSV so they cannot drift) · `department_aliases` · `users`
(213: 38 nodal officers, 174 ASOs, 1 CCMS cell, legacy IDs kept so tickets stay
readable) · `cases` (canonical, `UNIQUE(cnr)`) · `case_proceedings`
(`UNIQUE(cnr, sr_no)`, `is_main`) · `case_events` (audit: every transition,
actor + payload JSON) · `aso_assignments` (history + partial unique index → at
most one ACTIVE per case) · `legacy_ccms_cases` (all 6,528 rows verbatim,
canonical link, conflict flag) · `fetch_runs` (audit of every ingestion
attempt, failures included) · `ingest_watermarks`.

Design decisions:
- **CNR is the canonical identity; `(cnr, sr_no)` identifies proceedings.**
  Blind `UNIQUE(cnr)` would have deleted 1,397 legitimate second proceedings
  (§1.3); storing proceedings separately keeps the acceptance baseline
  (4,997 canonical) *and* loses nothing.
- **Legacy workflow is historical truth**: where legacy CCMS routed a case, the
  canonical case keeps that routing (`routing_source=LEGACY`); rules fill the
  gaps (all 65 not-decided legacy rows route immediately under the new rules —
  verified agreement: on the 6,463 legacy-routed rows the new router agrees
  6,463/6,463, differs 0).
- Workflow columns on `cases` are **never written by re-delivery** — only by
  officer actions.

### 2.2 Ingestion pipeline (`app/services/ingestion/`)

Sequence per run (the reversal of the old job is the whole point):

1. `pg_try_advisory_lock` — a second concurrent run records
   `SKIPPED_CONCURRENT` instead of interleaving.
2. Read watermark; window = (watermark − overlap, now]; **overlap is free**
   because upserts are idempotent.
3. Fetch `GET /api/cases?since&until&by=updated` with `httpx`:
   exponential backoff + jitter, configurable attempts/timeout (timeout must
   stay below the feed's 35 s hangs).
4. **One transaction**: upserts by `(cnr, sr_no)` / `cnr` → route new cases →
   events → watermark advance → `fetch_runs` SUCCESS row. Any failure rolls
   back all of it and records a FAILED run.
5. Re-delivery refreshes **source fields only** (never newer→older, never
   workflow); `SR/…` → regular number transitions update `case_no` in place;
   new WMPs join as proceedings.

Sources: `ApiSource` (vendor mock) and `CsvSource` (snapshot backfill /
periodic reconciliation — idempotent re-import verified on the real data:
4,997 → 4,997, 0 re-routes, 0 duplicates). The scheduler is a dedicated
APScheduler worker process (`python -m app.workers.scheduler`, `--once` for
ops), never started inside the API server.

### 2.3 Department routing (`routing_service/respondent_rules.py`)

Rules were **mined from the data** (`scripts/mine_routing.py`,
`scripts/mine_routing2.py`), not written from a manual:

- Secretary forms: both `Secretary to Government, X Department` *and*
  `Secretary to Government, Department of X` (the prefix form appears in
  hundreds of rows and is invisible to the old regex).
- Alias table for the feed's abbreviations (`Human Resources Management`,
  `Municipal Administration & Water Supply`, `Home`, `Co-operation`,
  `Information Technology`, `Public (Protocol)`, …) and **typo-tolerant
  matching** for the feed's misspellings (`pbulic`, `manageemnt`,
  `co-operatoin`,…) with an ambiguity margin measured against the best *rival*
  department — never against an alias of the same department.
- Organization rules disambiguate officer titles: WRD→Water Resources,
  PWD→Public Works, TANGEDCO/TNEB→Energy, TNSTC→Transport, HR&CE and
  Arulmigu temples→Tourism, Local Planning Authority and TNUHDB→Housing,
  Municipality/Corporation→Municipal Administration, University→Higher
  Education, Government Medical College→Health, Government Arts College→Higher
  Education, Labour Court-style fora→not state.
- **Non-state markers** (central PSUs, judicial fora, private parties):
  `Union of India`/`Ministry of …`, Kendriya Vidyalaya, `Indian Oil
  Corporation`/`Life Insurance Corporation of India` (the bare "corporation"
  pattern alone produced 149 false routings to Municipal Administration —
  found by checking rules against the labelled N rows), State Bank, Mercantile
  Bank, Passport Officer, `(private respondent)`, `M/s.`, educational trusts.
- Scanning order: R-1, R-2, … (the state respondent is not always R-1; 125
  labelled Y rows have it at R-2, 3 at R-3); first mapped respondent wins,
  later departments are kept as secondary stakeholders.
- An unmatched **government-looking** respondent never becomes "not a
  government case": the case goes `NOT_DECIDED` + `needs_review` with the
  unmatched respondent recorded (the `/api/cases` feed only contains
  Registry-marked government cases, so an unroutable case is always a routing
  gap, never noise).

**Validation against the real data**: on all 2,000 labelled e-filings the rules
route **1,134/1,134** state filings to the correct answering department and
fire on **0/866** non-state filings; on the 6,198 real HC feed rows they route
**6,198/6,198** (the old router: 5,009/6,198, 1,189 unrouted).

### 2.4 Workflow (Phase B)

States: `RECEIVED → WITH_DEPARTMENT → WITH_ASO → WITH_LAW_OFFICER → VETTED →
SECRETARY_APPROVED → COUNTER_FILED`, with `NOT_DECIDED`, `AWAITING_REVIEW`,
`REJECTED_REASSIGNMENT_REQUIRED` as exception states. Every transition is
validated and recorded in `case_events` with actor and payload. A rejection
releases the active assignment and puts the case in the nodal officer's review
queue — it cannot disappear. Duplicate active assignments are refused at the
service level *and* by the partial unique index (both are tested). ASOs must
belong to the routed department. The CCMS cell can route/re-route by hand
(clears the review flag). Legacy status/timestamps/assignments are merged onto
canonical cases, with the furthest-milestone-wins status and `ca_due_date`
carried over.

### 2.5 E-filing classification service (Phase C, `routing_service/`)

Two-stage, **rules first, ML second, human review third**:

1. **Is the State a respondent?** — deterministic rules first (any recognized
   state pattern ⇒ state, certainty). TF-IDF (word 1–2 g + char 3–5 g, sublinear)
   + Logistic Regression decides the rest. Threshold tuned on out-of-fold
   probabilities to the highest value still achieving recall ≥ 0.998 →
   **0.65**. Predicted "no" but p(state) ≥ 0.30 ⇒ `review_required` (an
   uncertain filing is never silently discarded).
2. **Which department?** — rules when they match (0.99 confidence); otherwise
   the ML classifier; below the department threshold ⇒ review.

Evaluation (artifacts in `routing_service/artifacts/metrics.json`,
reproducible with seed 42 — a test retrains into a temp dir and compares):

| Scheme | stage 1 (state) | stage 2 (department) |
|---|---|---|
| stratified 5-fold OOF | P 1.00 / R 0.999 @ t=0.65 | macro-F1 1.00, top-2 1.00 |
| **GroupKFold-5 by first-respondent authority** (leakage-resistant) | P 0.79 / R 0.999 | macro-F1 0.996, accuracy 0.999 |
| fixed 20% holdout (t=0.65) | P 1.00 / R 1.00, FN=0 | — |

The grouped row is the honest number for *unseen* respondent patterns; the
random-split row is reported for comparability and is optimistic precisely
because filings sharing an authority are near-duplicates. On this labelled set
the rules alone already cover every positive and no negative, so the COMBINED
system's labelled-set accuracy is 100% — the ML numbers measure the fallback
for patterns the rules do not know yet. On the fallback's real job (rule-silent
filings — all 693 in the labelled training set are N) the grouped-CV false
alarm rate is 21.7%: over-routing to human review, never a silent miss.

**All 500 unlabelled filings were scored** (`artifacts/unlabelled_predictions.csv`,
`review_report.md`): 267 predicted state (100% of them resolved to a
department by rules), 233 predicted non-state, none fell inside the review
band — the report lists the highest-p(state) non-state filings (all
"Union of India"-type respondents, p ≤ 0.07) as the first places an unknown
future pattern would surface. The 33 Indian Oil / LIC "Corporation" filings
that a naive bare-`corporation` rule would have routed to Municipal
Administration are correctly non-state.

REST API (`uvicorn routing_service.main:app --port 8010`): `POST /api/v1/predict`,
`POST /api/v1/predict/batch` (≤200), `GET /health`, `GET /api/v1/rules`
(introspection). The backend proxies it at `POST /api/routing/efiling-suggest`
and fails gracefully with 503 + "send for manual review" when it is down.

### 2.6 Backend API (FastAPI)

`/api/health` · cases: `GET /api/cases` (status/department/needs_review/q
filters, pagination), `GET /api/cases/{id}`, `GET /api/cases/by-cnr/{cnr}`,
`POST .../assign-aso`, `.../reject`, `.../route`, `.../milestone` ·
`GET /api/departments` (+counts), `/api/departments/{name}/queue` (nodal view
incl. rejected), `/api/departments/{name}/cases`, `/api/departments/{name}/asos`
· `GET /api/review/queue` · routing: `POST /api/routing/suggest`,
`POST /api/routing/efiling-suggest`, `GET /api/routing/aliases` · ingestion:
`GET /api/ingest/runs`, `GET /api/ingest/status` (watermark + last runs +
middleware/routing-service health — failure visibility), `POST /api/ingest/run`.

Acting user is passed via `X-Acting-User` and validated against the users
table; full OTP login arrives with the frontend milestone.

### 2.7 Test evidence (all executed; `pytest backend/tests routing_service/tests`)

**77 passed in ~72 s** against real PostgreSQL (never SQLite — the schema uses
partial unique indexes and advisory locks):

- `test_ingestion.py` — the ten failure modes: success; failed request;
  retry-then-success (attempts=3 recorded, `by=updated` asserted on every
  call); watermark unchanged on failure; duplicate feed response → one
  canonical case; repeated full sync idempotent; **record created after its
  marking timestamp caught on the next run**; mid-batch DB failure → full
  rollback; advisory lock → `SKIPPED_CONCURRENT`; re-delivery updates without
  touching assignments; SR→WP number refresh; WMP joins as a proceeding;
  unroutable government case → review, not the void.
- `test_routing_rules.py` (26) — all canonical names; aliases; fuzzy typos;
  the `Department of X` form; District Collector/Tahsildar; Municipality with
  secondary department; central-PSU corporations excluded; multiple
  respondents in order; unknown respondent; **WP/47321's exact respondents →
  Public**; organization disambiguation; unresolved secretary → review;
  Labour Court / Passport Office not state; **real data: 1,134/1,134 correct,
  0/866 false fires, master == departments.csv**.
- `test_workflow.py` — assignment, duplicate prevention (service + index),
  department match, rejection → nodal queue, reassignment, full milestone walk,
  illegal transitions, manual routing clears review.
- `test_api.py` — health, filters, detail, Tamil search, the officer flows
  over HTTP, 401/404/409/422 paths, graceful 503 when the ML service is down,
  failure visibility in `/api/ingest/runs`.
- `test_historical_integration.py` (11) — **real historical data**: 6,198 rows
  → 4,997 canonical / 6,198 proceedings, 6,528 legacy rows staged; repeat
  import idempotent; WP/47321 present/Public/2026-11-25/manual-sync linked/
  ca_due 2026-12-16; Tamil names intact globally; **every hearing date equals
  the HC feed**; T-105/T-106/T-102 outcomes; and the end-to-end test against
  the supplied vendor mock: the original `by=marked` windows provably cannot
  fetch WP/47321, the new pipeline catches it at the next run, and with
  `RESEND_RATE=1` (every record re-delivered) no duplicates are created.
  `python -m app.workers.scheduler --once` verified as a real process.
- `test_ml.py` — reproducible training (retrain → identical metrics),
  recall gates (holdout FN=0, grouped recall ≥ 0.99), department macro-F1 /
  top-2 gates, rules-first + review policy, batch, invalid input (422),
  500-unlabelled coverage, "predictions are not ground truth" disclaimer.

---

## 3. Ambiguities encountered and how they were resolved

1. **"CNR is the unique identity" vs one CNR holding several proceedings** —
   resolved as canonical-per-CNR + proceedings table (§1.3, §2.1); the
   acceptance baseline (4,997 canonical, one active assignment) holds and no
   proceeding is lost.
2. **1,546 "excess" legacy rows** — decomposed before designing identity;
   only ~149 are true duplicates (the rest are legitimate proceedings), which
   is why the upsert key is `(cnr, sr_no)` and the conflict rule looks at the
   *same proceeding* only (103 review items, not 918 — a WP and its WMP under
   different ASOs is not a conflict).
3. **Legacy routing vs new rules** — legacy routing preserved as historical
   truth (the dashboard must show what actually happened), rules fill the gaps
   (65/65 not-decided rows now route; agreement 6,463/6,463 where legacy
   routed). Re-routing happens only by hand, audited.
4. **Bare `Corporation` keyword** — looked obvious, is wrong (149 false
   routings to Municipal Administration); the labelled N rows caught it.
   Rule: non-state markers are validated against the labels, not assumed.
5. **Grouped vs random validation** — the random split gives a flattering
   1.00; grouped-by-authority is reported alongside it and the difference is
   stated (§2.5) rather than hidden.
6. **`received_via` for snapshot imports** — `BACKFILL` (distinct from
  `AUTO_FETCH`/`MANUAL_SYNC`) so reconciliation runs are distinguishable in
  audit.

## 4. Remaining scope after the role-workspace and dashboard update

The current single-page frontend includes a demo role selector for Deputy
Secretary, department nodal officer, section ASO and CCMS cell. The selector
changes the visible workspace and available UI actions; it is deliberately
not real authentication or server-side authorization. The Deputy Secretary
dashboard now reads a single aggregate endpoint and renders status,
department-workload and milestone-delay charts, overdue counter deadlines,
and the WP/47321/2026 priority case. The nodal workspace shows incoming and
returned department cases; the ASO workspace filters to active assignments
for the selected demo user. The CCMS cell can resolve routing ambiguity and
legacy assignment conflicts through an audited human-review action.

The remaining assistant gap is the assignment's case-specific communication
experience: the current assistant is global CCMS Q&A grounded in database
records, not a case-detail box that retrieves that case's WhatsApp messages
and help-desk tickets. The supplied WhatsApp export contains OTP traffic only,
and there is no help-desk ticket source integrated in this repository, so
those communications must not be fabricated. Deployment and optional
event-driven notifications remain future work.

## 5. How to run it

See `README.md` (quickstart, historical import, tests, Docker, deployment).

## 6. Milestones 4-5: frontend + assistant

**Frontend (M4).** One self-contained page served by the backend at `GET /`
(`backend/app/web/index.html`, no build step, no npm). The top-right demo
selector previews Deputy Secretary, nodal officer, section ASO and CCMS cell
workspaces. Nodal officers see their department's incoming/rejected queue and
ASO assignment controls; ASOs see cases actively assigned to their selected
demo user and the reject/send-for-vetting actions; the CCMS cell sees the
human-review queue. The selector is a presentation mechanism, not production
authentication or authorization. The Deputy Secretary dashboard consumes
`GET /api/dashboard/summary` and renders workflow status, department workload
and median elapsed-days charts, sample coverage, overdue deadlines and the
WP/47321/2026 priority case. Case lists are keyboard-focusable and the layout
is responsive. The dashboard query computes aggregates in SQL and computes
delay medians only from recorded timestamp pairs; missing intervals are not
estimated.

**Assistant (M5).** The intended task is what the officers asked for in the
conversations: administrative questions about cases, departments, hearings
and workflow ("I don't want a dashboard. I want to be told."). Simple by
design: deterministic retrieval from PostgreSQL (case numbers, departments +
aliases, upcoming hearings, review queue, not-decided, free-text) -> strict
grounded prompt -> configurable Gemini model (the current default is
`gemini-3.5-flash-lite`) -> output guardrails. This remains global CCMS Q&A;
case-specific WhatsApp and help-desk ticket retrieval is not implemented
because those source records are not integrated into the repository.

Guardrails, each pinned by a test:
- **Grounding**: the system prompt orders the model to answer only from the
  CONTEXT; the test asserts the prompt carries that instruction and the
  records travel inside `<record>` data tags.
- **Citation validation**: only case numbers that exist in the retrieved set
  survive; invented citations are stripped from the answer and reported in
  `guardrails.invalid_citations_removed`.
- **Prompt-injection resistance**: hostile text in respondent names is sent
  as data inside the record block, never as instructions (asserted by
  position in the outgoing prompt).
- **Scope**: no legal advice, brief plain-language answers.
- **Honest failure**: no key -> 503 with a clear message; unreachable model
  after one retry -> 502; the UI shows the setup hint. The key is a
  server-side setting and never reaches the browser.

The Gemini endpoint is mocked in tests (`httpx.MockTransport`): no key and no
network are needed to run the assistant unit tests. The new dashboard test in
`test_historical_integration.py` deliberately imports the actual historical
pack and asserts 4,997 canonical cases, all 38 departments, WP/47321/2026 and
non-empty delay samples computed from real milestone timestamps. The updated
tests have been added to the suite; they must be run against PostgreSQL before
claiming the current branch is green.

## 7. Post-review hardening

A code review of the running system found six real defects; each was verified
against the code before fixing and is pinned by a test (suite: **99 passed**):

1. **Source-text corrections could be missed.** `_upsert_record()` returned
   "unchanged" after comparing only the *proceeding* fields, so a feed
   correction that changed only petitioner/respondent text (every
   proceeding field identical) never refreshed the canonical case. The
   source-text refresh now runs before the unchanged decision.
2. **`fetch_runs.finished_at` recorded the start time** of a successful run,
   so duration monitoring read ~0. It is now captured after processing,
   before the audit row commits.
3. **Routing-service health was read from the HTTP code alone.** The ML
   service answers 200 + `{"status": "degraded"}` when artifacts are missing
   (and used to crash with a 500 on corrupt ones); `/api/ingest/status`
   called that healthy. The backend now requires 200 AND `status=ok`, and
   the service's `/health` degrades on corrupt artifacts instead of
   crashing. The vendor middleware's plain-200 liveness check is
   intentionally unchanged — its contract is the vendor's.
4. **The e-filing proxy swallowed upstream 4xx into a 200.** A 422
   validation error (or 429) from the ML service now reaches the caller
   with its status and detail; 5xx, timeouts and connection failures still
   map to 503 + "send for manual review".
5. **ASO assignment ignored the case's state.** Assignment is now possible
   only from WITH_DEPARTMENT or REJECTED_REASSIGNMENT_REQUIRED — a filed
   case without an active assignment (the legacy-data shape) could
   previously move back to WITH_ASO. Manual re-routing is refused once a
   case is COUNTER_FILED ("routing is final"); the pre-existing
   active-assignment guard already blocked cross-department moves.
6. **Validation gaps.** `page_size` (case list, department cases) gained a
   lower bound (`ge=1` — Postgres `LIMIT -1` meant "all rows"),
   `/api/ingest/runs` gained `1..200` bounds, and an unknown department in
   `/api/departments/{name}/queue` returns 404 instead of an empty list
   indistinguishable from an empty queue.

Deliberately NOT changed (demo scope, production items recorded for the
deployment milestone):

- **No server-side role authorization on officer actions (intentional demo
  scope).** The top-right role selector previews the Deputy Secretary, nodal,
  ASO and CCMS-cell screens and sends `X-Acting-User` for audit attribution.
  The backend validates that the selected ID exists, but it does not enforce
  the selected user's role or department. This matches the assignment's
  demonstration requirement, not a production security model. Production
  must add authenticated sessions and enforce assign = nodal officer,
  reject/send-for-vetting = assigned ASO, route/review = CCMS cell.
- **`POST /api/ingest/run` (including `full=true`) is unauthenticated.** It
  is an operational endpoint; protect it (authn / rate limit) when the
  deployment milestone lands.
