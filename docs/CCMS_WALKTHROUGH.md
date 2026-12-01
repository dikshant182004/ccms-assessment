# CCMS — Simple Technical Walkthrough for the Demo Video

This document is a plain-language guide to explaining the Case and Correspondence Management System (CCMS). It follows the implementation in this repository and is intended to be used as a video narration aid.

## 1. What problem does CCMS solve?

CCMS helps track cases filed against the Tamil Nadu Government and makes sure that each case reaches the right department and officer in time.

The system brings together three important jobs:

1. **Ingestion:** bring case information from the High Court feed and historical files into one reliable database.
2. **Routing and classification:** identify the government department responsible for a case, and send uncertain cases for human review.
3. **Workflow and dashboard:** let different users see the cases they need to act on and follow progress until the counter is filed.

The main workflow moves through stages such as **Received → With Department → With ASO → Vetting / approval → Counter Filed**. Some cases may also be rejected and returned for reassignment.

---

## 2. Overall flow

The following diagram gives the high-level picture.

```mermaid
flowchart TD
    A["High Court feed / historical CSV files"] --> B["Ingestion and validation"]
    B --> C["Normalize case and proceeding details"]
    C --> D["PostgreSQL: one canonical case per CNR"]
    D --> E["Respondent-based department routing"]
    E --> F{"Department matched?"}
    F -- Yes --> G["Assign department and record routing event"]
    F -- No --> H["Mark for human review"]
    G --> I["Case workflow and officer assignments"]
    H --> I
    I --> J["Dashboard and role-specific workspaces"]
    J --> K["Nodal Officer / ASO / CCMS Cell / Deputy Secretary"]
    L["Separate e-filing classifier"] --> M["Rules first, ML fallback"]
    M --> N["Department suggestion or human review"]
    N --> I
```

The e-filing classifier is a separate service. It supports classification suggestions; it does not replace the core historical case-ingestion pipeline.

---

## 3. How ingestion is made

### In simple words

Ingestion means collecting case records from an external source, checking that the records are usable, and saving them in our database without creating duplicates or losing earlier work.

The project supports two source paths:

- **API ingestion:** fetches records from the High Court middleware feed.
- **CSV ingestion:** reads the supplied historical High Court snapshot for backfill and reconciliation.

### Ingestion flowchart

```mermaid
flowchart TD
    A["Start ingestion run"] --> B["Read last successful watermark"]
    B --> C["Choose time window (or full historical backfill)"]
    C --> D["Fetch API records or read CSV"]
    D --> E{"Fetch successful?"}
    E -- No --> F["Record failed run; keep old watermark"]
    E -- Yes --> G["Validate each record"]
    G --> H["Identify case by CNR"]
    H --> I["Identify proceeding by CNR + scrutiny number"]
    I --> J["Insert new data or update source fields"]
    J --> K["Apply routing to brand-new cases"]
    K --> L["Save events, audit run and new watermark"]
    L --> M["Commit all changes in one transaction"]
    M --> N["Finish"]
```

### Explain these ideas simply

- **CNR is the main identity of a case.** We use it to avoid creating a second case when the same case appears again in a later feed.
- A single CNR can have more than one proceeding, so proceedings are stored separately using the CNR and scrutiny number.
- The system validates incoming records before saving them.
- Repeated records are handled as updates instead of blindly inserting duplicates.
- Existing workflow decisions and officer assignments are protected when the source sends the same case again.
- The ingestion process uses a **watermark**, which is like a bookmark showing how far the last successful fetch reached.
- The data changes and watermark are committed in one database transaction. If the operation fails, the transaction rolls back and the watermark does not move forward. This prevents a failed fetch from causing a missing time window.
- A database advisory lock prevents two runs of the same ingestion source from processing concurrently.

### Historical data import

The one-time historical import script performs these steps:

1. Loads the department master data and demo user records.
2. Imports the supplied High Court middleware CSV.
3. Stores legacy CCMS rows separately without throwing away their original values.
4. Connects legacy workflow information to the canonical cases.
5. Checks the imported totals and a known priority case.

The repository's documented baseline is:

| Historical data check | Expected baseline |
|---|---:|
| High Court source rows | 6,198 |
| Canonical cases after CNR de-duplication | 4,997 |
| Legacy CCMS rows staged | 6,528 |
| Department master | 38 departments |

A known case, **WP/47321/2026**, is used as a concrete verification example. The import script checks that it exists, is routed to Public, and has the expected hearing date of 25 November 2026.

The exact totals are verification targets from the supplied data pack, not estimates.

---

## 4. How department routing works

### Main case-routing logic: deterministic rules

For cases entering through the main High Court ingestion pipeline, the system uses respondent-based rules.

In plain language:

1. Read the respondent names in order: R-1, R-2, and so on.
2. Clean the text by normalizing case, punctuation and common formatting.
3. Check known department names and aliases.
4. Handle common abbreviations and spelling mistakes.
5. Recognize government secretaries, departments, organizations and certain officer titles.
6. Use the first respondent that can be safely matched as the primary department.
7. Keep later matches as secondary evidence.
8. If a respondent appears to be governmental but cannot be matched safely, mark the case for human review instead of silently assigning a wrong department.

The department master contains 38 canonical department names. Aliases help map variations in the source data to the same official department name. A fuzzy text match is only accepted when it is sufficiently similar and clearly better than the next possible department.

### Main routing flowchart

```mermaid
flowchart TD
    A["New case arrives"] --> B["Read respondents in order"]
    B --> C["Normalize respondent text"]
    C --> D["Check department names and aliases"]
    D --> E["Check organization / officer patterns"]
    E --> F{"Safe department match?"}
    F -- Yes --> G["Choose first match as primary department"]
    G --> H["Store routing reason and evidence"]
    H --> I["Set case to With Department"]
    F -- No --> J{"Looks governmental?"}
    J -- Yes --> K["Mark Not Decided + Needs Review"]
    J -- No --> L["Keep unresolved; do not invent a department"]
    K --> M["CCMS Cell reviews and resolves"]
    L --> M
```

### Why use rules for the main case routing?

The rules are explainable. An officer or reviewer can see which respondent text caused a department match. The same routing rules are shared by the backend and the e-filing classifier, which avoids having two separate rule sets that disagree.

A key design decision is that uncertain cases are not silently discarded or assigned to a random department. They remain visible for human review.

---

## 5. How the separate e-filing classification service works

The e-filing service handles a related but different question:

- Is the State a respondent in this filing?
- If yes, which department should handle it?

It uses a **two-stage approach**.

### Stage 1 — Is this a State respondent?

- First, run the deterministic respondent rules.
- If a rule clearly identifies a government department or State respondent, treat it as a State filing.
- If the rules cannot decide, use a trained text model to estimate the probability.
- The threshold is selected with recall in mind, because incorrectly missing a government case is costly.
- A prediction close to the decision boundary can be sent for review.

### Stage 2 — Which department?

- First, use the deterministic department rules again.
- If no rule matches but the filing is classified as a State respondent, use the department model to suggest a department.
- The model uses **TF-IDF text features and Logistic Regression**.
- If the model confidence is below the configured threshold, do not force a department assignment; mark it for human review.

The text features include respondent names, case type, court and prayer text. Petitioner names are deliberately excluded from the model text to avoid using a name as a shortcut for predicting the department.

### E-filing classification flowchart

```mermaid
flowchart TD
    A["New e-filing"] --> B["Build text from respondents, case type, court and prayer"]
    B --> C["Run deterministic respondent rules"]
    C --> D{"Rules identify State / department?"}
    D -- Yes --> E["Confirm State respondent"]
    D -- No --> F["Stage 1: TF-IDF + Logistic Regression"]
    F --> G{"State probability above threshold?"}
    G -- Yes --> E
    G -- No --> H{"Near review boundary or government-like unmatched text?"}
    H -- Yes --> I["Human review"]
    H -- No --> J["Predict not a State respondent"]
    E --> K{"Department rule matched?"}
    K -- Yes --> L["Use rule-based department"]
    K -- No --> M["Stage 2: department TF-IDF + Logistic Regression"]
    M --> N{"Department confidence high enough?"}
    N -- Yes --> O["Return department suggestion"]
    N -- No --> I
```

The classifier returns its prediction, confidence, evidence and review flag. It is a decision-support service, not a replacement for an officer's final decision.

---

## 6. What each dashboard role sees

The frontend includes a demo role selector. It changes the workspace shown on screen so the video can demonstrate how different users interact with the same case system.

**Important:** these are role-preview workspaces, not production authentication or secure backend authorization.

### Deputy Secretary / senior overview

The senior overview is for monitoring the overall workload.

It shows:

- Total cases and counts by workflow stage.
- Department-wise workload.
- Measured milestone delays and delay summaries.
- Cases with approaching or overdue counter deadlines.
- A priority case view, including the configured example case.
- A high-level picture of where work is waiting.

### Department Nodal Officer

The nodal officer focuses on their department's queue.

They can:

- See cases routed to their department.
- Review new and returned cases.
- Assign a case to an ASO.
- Follow the case's progress through the department workflow.

### Assistant Section Officer (ASO)

The ASO workspace focuses on work assigned to the selected demo ASO identity.

They can:

- View their active assigned cases.
- Open case details and relevant proceedings.
- Work on the case and update the workflow.
- Reject or return a case where reassignment is needed.
- Send a draft for vetting as part of the workflow.

### CCMS Cell

The CCMS Cell supports central coordination and exception handling.

It can:

- View the wider case and department picture.
- Inspect cases that could not be routed safely.
- Review conflicting legacy ASO assignments.
- Resolve review items through an explicit human decision.
- Preserve an audit event for the review decision.

### Dashboard overview

```mermaid
flowchart TD
    A["CCMS dashboard"] --> B["Demo role selector"]
    B --> C["Deputy Secretary"]
    B --> D["Department Nodal Officer"]
    B --> E["ASO"]
    B --> F["CCMS Cell"]
    C --> C1["Overall workload, departments, delays and deadlines"]
    D --> D1["Department queue, new / returned cases and ASO assignment"]
    E --> E1["My assigned cases, case details and workflow actions"]
    F --> F1["Central queues, unresolved routing and legacy conflicts"]
```

The page also includes case search and detail views, department queues, a print view and a case assistant. The assistant answers questions grounded in retrieved CCMS records; it should not be described as a full case-specific WhatsApp or help-desk integration.

---

## 7. How we tested the system with historical data

We did not rely only on small made-up examples. The repository includes tests that use the supplied historical CSV files and labelled e-filing data.

### A. Ingestion tests

The ingestion tests check important failure and re-delivery cases, including:

- A failed fetch does not advance the watermark.
- A duplicate record does not create another canonical case.
- A later feed update refreshes source information without overwriting officer workflow decisions.
- A database transaction failure rolls back the batch.
- Concurrent ingestion is prevented by the database lock.
- A new proceeding under an existing CNR is handled without creating a duplicate case.

### B. Historical integration tests

The historical integration tests import the actual supplied data files and check the expected result:

- 6,198 High Court source rows are processed.
- They produce 4,997 canonical cases after CNR-based consolidation.
- 6,528 legacy CCMS rows are staged.
- Legacy workflow data is connected to canonical cases.
- Known case and dashboard values are checked against the historical data.
- The known case WP/47321/2026 is checked.
- The tests also reproduce the old middleware failure scenario and verify that the ingestion design does not lose the affected time window.

The legacy import also checks conflicting active ASO assignments. Instead of silently hiding the conflict, it preserves the source rows and marks the canonical case for human review.

### C. Routing and classification tests

The routing tests cover both individual rule scenarios and the supplied labelled dataset:

- All 2,000 labelled e-filing rows are checked by the deterministic respondent rules.
- The labelled data contains 1,134 State-positive rows and 866 State-negative rows.
- The tests check that positive rows map to their labelled department and negative rows do not trigger a department route.
- The 500 unlabelled filings are checked against the committed prediction output.
- A State-positive prediction must have a department suggestion or a review flag.
- Tests cover the prediction API, batch API, rules endpoint and degraded health behaviour when model artifacts are missing or corrupt.

The model evaluation records both random stratified and authority-grouped validation. Grouped validation is important because similar respondent authorities can otherwise appear in both training and test data and make the score look better than it generalizes.

### D. Workflow, dashboard and assistant tests

Other tests cover:

- Workflow transitions and case assignment rules.
- API endpoints and dashboard aggregate calculations.
- Historical dashboard totals, all 38 departments and measured delay samples.
- Human review resolution and audit history.
- Frontend page rendering and role selector behaviour.
- Assistant grounding, citation validation, prompt-injection resistance and unavailable-model paths.

The assistant's external Gemini call is mocked in tests, so the assistant tests do not require a live API key.

### Test flowchart

```mermaid
flowchart TD
    A["Automated test suite"] --> B["Ingestion tests"]
    A --> C["Routing and ML tests"]
    A --> D["Historical integration tests"]
    A --> E["Workflow, dashboard and assistant tests"]
    B --> B1["Retries, watermark, duplicates, rollback and concurrency"]
    C --> C1["Rules, 2,000 labelled rows, 500 unlabelled predictions and API"]
    D --> D1["Actual CSV imports, 4,997 canonical cases and 6,528 legacy rows"]
    E --> E1["Role views, dashboard totals, workflow, review audit and assistant guardrails"]
    B1 --> F["Check expected behaviour"]
    C1 --> F
    D1 --> F
    E1 --> F
```

### How to run the tests

From the repository root, configure a PostgreSQL test database and run:

```bash
export CCMS_TEST_DATABASE_URL='postgresql+psycopg://ccms:ccms@localhost:5432/ccms_test'
pytest backend/tests routing_service/tests
```

On Windows PowerShell, use:

```powershell
$env:CCMS_TEST_DATABASE_URL = "postgresql+psycopg://ccms:ccms@localhost:5432/ccms_test"
pytest backend/tests routing_service/tests
```

The tests use PostgreSQL, not SQLite. Run them in the target environment before quoting a pass count or saying the entire suite passes. The document describes test coverage and the historical assertions; it does not claim a fresh test run was performed while writing this guide.

---

## 8. A simple video narration

You can use the following as a short explanation while showing the flowcharts and dashboard:

> "This is our Case and Correspondence Management System. The first part is ingestion. We take case information from the High Court feed or historical CSV files, validate it, and store it in PostgreSQL. We use the CNR as the main case identity, so repeated records update the existing case instead of creating duplicates. We also use a watermark and a single database transaction so a failed ingestion run does not skip records.
>
> "Next is routing. For the main case workflow, we inspect the respondents and match department names, aliases, organizations and officer patterns against our department master. If we find a safe match, we route the case and save the reason. If we cannot match a government respondent safely, we send it for human review instead of guessing.
>
> "We also have a separate e-filing classification service. It checks whether the State is a respondent and then suggests a department. It uses deterministic rules first, with TF-IDF and Logistic Regression as a fallback. Low-confidence cases can be reviewed by a person.
>
> "The dashboard changes based on the selected demo role. The Deputy Secretary gets the overall workload and delay view. Nodal Officers manage their department queue and assign ASOs. ASOs see their assigned work. The CCMS Cell handles central coordination and exceptions such as unresolved routing and legacy assignment conflicts.
>
> "Finally, we tested more than just sample records. Our integration tests use the supplied historical data: 6,198 High Court rows, 4,997 canonical cases and 6,528 legacy CCMS rows. We also test 2,000 labelled e-filings and 500 unlabelled predictions, along with ingestion failures, duplicate records, workflow transitions, dashboard calculations and human-review behaviour."

---

## 9. What is intentionally not claimed

For an accurate demo, keep these limitations clear:

- The role selector is a demo preview, not production login or secure role-based authorization.
- The mock middleware simulates the external High Court integration; it is not a live production government connection.
- The e-filing classifier produces suggestions and review flags; an officer remains responsible for uncertain cases.
- The assistant is a grounded case-record Q&A feature, not a complete WhatsApp/help-desk ticket integration.
- A successful health endpoint confirms service and database connectivity, not that every workflow or integration has been independently acceptance-tested.
- Test coverage described above should not be confused with a fresh test run or a claim that every test currently passes.

## 10. Useful source files in this repository

If you want to show code briefly during the video, these are the main implementation locations:

| Area | File |
|---|---|
| Main ingestion pipeline | `backend/app/services/ingestion/ingestor.py` |
| API and CSV source readers | `backend/app/services/ingestion/sources.py` |
| Legacy data merge | `backend/app/services/ingestion/legacy_import.py` |
| One-time historical import | `scripts/import_historical_data.py` |
| Shared respondent routing rules | `routing_service/respondent_rules.py` |
| E-filing classifier | `routing_service/classifier.py` |
| Classifier text preparation | `routing_service/preprocessing.py` |
| Model training and evaluation | `routing_service/train.py` |
| Dashboard API | `backend/app/api/dashboard.py` |
| Historical integration tests | `backend/tests/test_historical_integration.py` |
| Ingestion tests | `backend/tests/test_ingestion.py` |
| Routing rule tests | `backend/tests/test_routing_rules.py` |
| ML service tests | `routing_service/tests/test_ml.py` |

---

**Suggested video order:** problem and overview → ingestion flowchart → main routing flowchart → e-filing classifier → dashboard role selector → historical-data test evidence → limitations and next steps.
