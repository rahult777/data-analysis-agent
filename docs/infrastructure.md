# Infrastructure — LangGraph Flow, API Endpoints, Supabase Schema, Folder Structure

This document contains the complete infrastructure specification for the Data Analysis Agent system. Load this doc when building or modifying the FastAPI backend, LangGraph orchestrator, API endpoints, database schema, or folder structure. Do not build or modify infrastructure without reading this document in full first.

---

## LangGraph Orchestration Flow — All 23 Steps

The pipeline is defined in `backend/agents/orchestrator.py`. This file contains the LangGraph graph definition only — no business logic. Business logic lives in the individual agent files.

The complete pipeline executes as follows:

**Step 1:** User uploads file via the frontend drag-and-drop zone with an optional context field (what they want to understand) and optional user type selection (Business Owner, Data Analyst, Data Scientist).

**Step 2:** Backend validates file format. CSV and Excel only (`.csv`, `.xls`, `.xlsx`). If the format is invalid, return immediately with `USER_ERROR: Unsupported file type. Please upload a CSV or Excel file.` Do not create a database record for invalid files. **Known gap:** `.xls` passes this check but currently fails later in the Profiler, because xlrd is not installed (errors.md, 2026-09-18).

**Step 3:** Backend validates file size, then content. All checks live in `validate_file` (`backend/utils/file_handler.py`), which the upload endpoint runs in a worker thread via `asyncio.to_thread`, because reading a large Excel workbook can take seconds. Maximum size is 100MB; if exceeded, return immediately with `USER_ERROR: File too large. Maximum supported file size is 100MB.` The size check runs before the file is parsed. A 0-byte file returns `USER_ERROR: This file is empty. Please upload a file with data.` A file with no data rows (header only, blank lines only, or an empty workbook) returns `USER_ERROR: This file has no data rows. Please upload a file with at least one row of data.` The data-row check reads only the first data row (`nrows=1`) with the same pandas defaults the Profiler uses (first sheet, first row as header). For Excel, an empty result is confirmed with a full read before rejecting: the `nrows=1` read drops a blank second row, so without the full read a valid workbook laid out as title row, blank row, table would be rejected. In the data-row check, only an empty result or pandas' `EmptyDataError` rejects the file; any other read failure (bad encoding, corrupted file, `.xls` without xlrd) is logged and the file continues unchanged to the Profiler, which reports it as `SYSTEM_ERROR` (decisions.md, 2026-09-18). Do not create a database record for any rejected file.

**Step 4:** Generate a UUID session_id. Create an analyses record in Supabase with status `profiling`, storing: session_id, original_filename, stored_filename (UUID-based to prevent conflicts), file_size, created_at, updated_at.

**Step 5:** Return UploadResponse to the frontend containing analysis_id and session_id. The frontend stores session_id in localStorage (`session_id_{analysis_id}`) on the uploading browser; it is sent only on the state-changing requests (POST question, POST resume).

**Step 6:** The LangGraph pipeline starts asynchronously. The frontend begins polling `/api/analysis/{id}/status` every 3 seconds.

**Step 7:** Comprehender (profiler.py) runs. It reads data provenance signals, forms a domain hypothesis with a confidence score, examines every column completely, examines dataset structure, produces a capability assessment, and flags the top 3 concerns and top 3 interesting patterns.

**Step 8:** Save ProfileReport to `analyses.profile_report`. Update `analyses.row_count` and `analyses.column_count`. Update `analyses.updated_at`.

**Step 9:** Evaluate domain confidence score from ProfileReport.
- If below 80%: enter PAUSE state. Present the domain hypothesis and its supporting signals to the user. Offer two options: confirm the hypothesis or provide the correct domain. Wait for user response. Update ProfileReport with the confirmed domain before proceeding.
- If 80% or above: proceed directly to Step 10.

**Step 10:** Update `analyses.status` to `cleaning`.

**Step 11:** Check if any column has over 30% missing values OR if any domain-sensitive outlier decision is needed (medical data with extreme values, financial data with potential fraud signals). If yes: enter PAUSE state, one question per run. Present the specific decisions needed to the user with the options available for each. Wait for user responses. If no: proceed directly to Step 12. The Cleaner's LLM asks the question, but Python checks it before it is stored or shown (cleaner.py `validate_cleaner_pause`): the exact option ids, an executable imputation method, counts recomputed by Python, a fourth missing-value option (`preserve_missingness`) written by Python, and a loud error rather than a loop if an answered (pause type, column) pair is asked again. If the LLM returns a full report while a column is still over 30% missing and unanswered, Python turns it into that column's pause (`apply_missingness_backstop`); if the report routes a column's outliers medical or financial in its `outlier_review` but emitted no pause, Python turns it into that outlier pause (`apply_outlier_backstop`, Build F3b). Every answer accumulates in pipeline state (`answered_cleaner_pauses`) and is sent to each later Cleaner run.

**Step 12:** Thoughtful Cleaner (cleaner.py) executes with all user inputs incorporated. The LLM decides and explains; Python executes and records. Every LLM decision names one operation from a closed set (`convert_type`, `standardize_values`, `fill_missing`, `leave_missing`, `flag_outliers`, `note`) that Python validates and runs; nothing is executed from a decision's wording, and a decision with no valid operation is recorded as not executed. The order is fixed: Python removes exact duplicate rows itself (a system step with its own count), then the LLM's conversions, value standardizations and fills, then the user's pause choices (executed by option id in `apply_user_decisions`, attributed to the user), then the LLM's outlier flags. On a column the user decided, only an LLM `note`, a `flag_outliers` where the user answered only the missing-value pause, or a `fill_missing` / `leave_missing` where the user answered only the outlier pause, is kept. Every decision record is written by Python from what ran, with Python's counts; each operation checks its own effect, and failed checks go to `re_profile_verification.discrepancies`. `cleaning_report.operations` logs every operation with its status and facts (Build G).

**Step 13:** Save CleaningReport to `analyses.cleaning_report`. Save the decisions list separately to `analyses.cleaning_decisions`. Update `analyses.updated_at`.

**Step 14:** Serialize the cleaned DataFrame to parquet format. Upload to Supabase Storage bucket `cleaned-datasets` with key `{analysis_id}.parquet` (upsert, so a re-sent upload overwrites the same bytes). Verify the upload by checking that the object exists (Storage `exists()`); the file size is not read back.

**Step 15:** After successful upload verification, delete the original uploaded file from temporary local storage. If deletion fails, log the error to `errors.md` but do not fail the pipeline. The parquet file in Supabase Storage is now the authoritative cleaned dataset.

**Step 16:** Update `analyses.status` to `analyzing`.

**Step 17:** Deep Investigator (analyzer.py) runs on the cleaned data. It runs all mandatory analysis, investigates every concern flagged by the Profiler, investigates all correlations above 0.7, explains every anomaly, generates all required charts. The self-evaluation loop runs with maximum 3 iterations against the 5-point checklist.

**Step 18:** Save AnalysisReport to `analyses.analysis_report`. Save chart paths to `analyses.chart_paths`. Update `analyses.data_quality_score`. Update `analyses.updated_at`.

**Step 19:** Update `analyses.status` to `explaining`.

**Step 20:** Translator and Advisor (explainer.py) runs with the full context of all previous agents. It leads with the single most practically important finding. It produces output at all three layers simultaneously — Executive (5 bullets), Analyst (full narrative), Technical (complete methodology).

**Step 21:** Save ExecutiveSummary to `analyses.executive_summary`. Save FullInsightReport to `analyses.insight_report`. Update `analyses.status` to `complete`. Update `analyses.updated_at`.

**Step 22:** Frontend receives `complete` status on the next poll. It stops polling and renders the full results at all three layers.

**Step 23 (Custom Questions — runs on demand after Step 21):** User types a question in the QuestionInput component. Frontend POSTs to `/api/analysis/{id}/question` with the session_id header. Backend validates session_id. Backend creates a question record in the questions table with status `pending`. Explainer downloads `{analysis_id}.parquet` from Supabase Storage. Explainer translates question to a pandas operation. Executes on real cleaned data. Saves answer and pandas_code to the question record. Updates question status to `complete`. Returns QuestionResponse to the frontend. Frontend displays answer with pandas code shown.

**If any step fails:** Update `analyses.status` to `error`. Write the error message to `analyses.error_message` with the appropriate prefix — `USER_ERROR:` for user-fixable errors (wrong file type, file too large), `SYSTEM_ERROR:` for pipeline failures. Update `analyses.updated_at`. The frontend detects the error status on the next poll and displays the appropriate error UI.

---

## Pause State Design

The pipeline has two pause states — domain confirmation (Step 9) and missing value / outlier decisions (Step 11). Both pause states follow the same pattern:

1. Pipeline halts and waits
2. Frontend receives a special status indicating a pause is active
3. Frontend displays the question and options to the user
4. User responds via the frontend
5. Frontend POSTs the response to the backend
6. Backend resumes the pipeline with the user's input incorporated

The pause states are **DB-polling nodes**, not LangGraph `interrupt()` — the installed LangGraph 0.2.0 does not support `interrupt()` (decisions.md, 2026-05-08). Each pause-wait node clears `user_pause_response` in Supabase, sets `status` to the specific pause value, then polls every 3 seconds until a response appears. They are not timeouts — the pipeline waits indefinitely for user input. A failed poll does not end the pause: see Supabase Client and Retry Policy below.

**Pause question persistence:** the pause-wait node writes the active question — the Profiler's or Cleaner's raw pause-signal JSON — to `analyses.pause_data` in the same single update that sets the pause status. `pause_data` is non-null only while `status` is `domain_pause`, `missing_value_pause` or `outlier_pause`. GET `/status` returns it in those statuses only; GET `/api/analysis/{id}` never carries it. POST `/resume` validates the answer against it (`pause_type`, `option_id`, and `column_name` or `corrected_domain`) and clears it in the same update that restores the status. Contract and shapes: decisions.md 2026-09-22. Python writes or checks every stored question before it is shown: domain pauses are built from one template (`apply_confidence_gate` and `rebuild_model_domain_pause`, exactly `confirm`/`correct`), Cleaner pauses pass `validate_cleaner_pause` (a missing-value pause has 4 options, or 2 when the column has no recorded values). The frontend renders the question inline and answers it through POST /resume (Build L; see `docs/ui-and-frontend.md`, Pause State Display).

**Limitation — the run lives in one process.** The pipeline is a background task inside the server process, and answers accumulate in in-memory LangGraph state (`answered_domain_pause`, `answered_cleaner_pauses`). If the server restarts during a run, the database keeps the last status (a pause keeps its `pause_data`), but nothing continues it: a /resume on such a pause still returns 200 and sets `profiling`/`cleaning`, and the row stays there. There is no heartbeat, and a pause waiting for its answer looks the same as a stranded one. The frontend's only mitigation is a client-side notice after 10 minutes in the same non-pause status. Backend detection is a logged backlog item (errors.md 2026-09-28).

---

## API Endpoints

Read-only GET endpoints are public by analysis_id: the UUID4 id is the access capability, and no `session-id` header is required or checked (dependency `get_public_read_access` in backend/main.py, which also returns 404 for a malformed id). Endpoints that change state or can trigger an LLM call — POST question and POST resume — require a `session-id` header matching the `session_id` stored in the analyses record (dependency `get_session`). POST /api/upload has no auth. Every agent-work route runs only when agent work is enabled (AGENT_WORK_ENABLED and tracing); a browser request from an origin not in ALLOWED_ORIGINS gets 403. See decisions.md 2026-09-21.

| Method | Endpoint | Description | Auth Required |
|--------|----------|-------------|---------------|
| POST | `/api/upload` | Upload CSV or Excel. Returns analysis_id and session_id. | No (agent work must be enabled) |
| GET | `/api/analysis/{id}/status` | Get current pipeline status and current_agent name. | No (public by id) |
| GET | `/api/analysis/{id}` | Get full analysis result including all agent outputs. | No (public by id) |
| POST | `/api/analysis/{id}/question` | Submit a custom question. Returns question_id with status pending; 409 unless the analysis is complete. | Yes |
| GET | `/api/analysis/{id}/question/{question_id}` | Poll a submitted question for its computed answer and pandas code. Filters on both ids. | No (public by id) |
| POST | `/api/analysis/{id}/resume` | Submit the user's response to an active pause state (`{"response": {...}}`). Only valid when status is `domain_pause`, `missing_value_pause`, or `outlier_pause`; returns 400 before any write unless `response.pause_type` matches the status and `option_id` (plus `column_name`, or `corrected_domain` for a domain `correct`) matches the stored `pause_data` (if no usable option ids are stored, `option_id` is skipped but `column_name` is still checked — decisions.md 2026-09-22), which is what rejects a stale tab's answer when the active pause is on a different column; restores status to `profiling` or `cleaning` and clears `pause_data` in one update that applies only if the pause read by this request (status and `updated_at`) has not changed before the write, else 409; the polling pause-wait node then picks it up. | Yes |
| GET | `/api/analysis/{id}/charts` | Get list of chart file paths for this analysis (not currently called by the frontend). | No (public by id) |
| GET | `/charts/{filename}` | Serve chart image file. Handled by FastAPI StaticFiles mount. | No |

### POST /api/upload

**Request:** multipart/form-data with fields:
- `file`: the CSV or Excel file
- `context` (optional): string — what the user wants to understand
- `user_type` (optional): string — "business_owner", "data_analyst", or "data_scientist"

**Response:** UploadResponse
````
{
  "analysis_id": "uuid",
  "filename": "original_filename.csv",
  "status": "profiling",
  "message": "Analysis started. Use analysis_id to poll for results.",
  "session_id": "uuid"
}
````

### GET /api/analysis/{id}/status

**Response:** StatusResponse
````
{
  "analysis_id": "uuid",
  "status": "analyzing",
  "current_agent": "analyzer",
  "progress_pct": 60.0,
  "error_message": null
}
````

`current_agent` values: `"profiler"`, `"cleaner"`, `"analyzer"`, `"explainer"`, `null` (when complete or error).

`progress_pct` values: profiling=20, cleaning=40, analyzing=60, explaining=80, complete=100.

### GET /api/analysis/{id}

**Response:** AnalysisResponse — all fields are optional since the response is valid at any pipeline stage.

### POST /api/analysis/{id}/question

**Request body:** QuestionRequest
````
{
  "question": "Which product category had the highest return rate in Q3?"
}
````

**Response:** QuestionResponse
````
{
  "question_id": "uuid",
  "analysis_id": "uuid",
  "question": "Which product category had the highest return rate in Q3?",
  "answer": "Electronics had the highest return rate in Q3 at 14.3%, compared to the overall average of 6.1%.",
  "pandas_code": "df[df['quarter']=='Q3'].groupby('category')['returned'].mean().sort_values(ascending=False).head(1)",
  "status": "complete"
}
````

---

## Supabase Database Schema

### Table: analyses

| Column | Type | Default | Notes |
|--------|------|---------|-------|
| id | uuid | gen_random_uuid() | Primary key |
| created_at | timestamptz | now() | |
| updated_at | timestamptz | now() | Set by the backend in its own writes (status changes, report saves, pause stamps); no database trigger |
| session_id | uuid | gen_random_uuid() | Capability for POST question and resume; nullable (see the notes below) |
| original_filename | text NOT NULL | — | The name the user uploaded |
| stored_filename | text NOT NULL | — | UUID-based name on disk |
| file_size | integer | — | Bytes |
| status | text NOT NULL | 'profiling' | See AnalysisStatus enum |
| error_message | text | — | Prefixed USER_ERROR: or SYSTEM_ERROR: |
| profile_report | jsonb | — | Full ProfileReport object |
| cleaning_report | jsonb | — | Full CleaningReport object |
| cleaning_decisions | jsonb | — | Just the decisions list for easy frontend display |
| analysis_report | jsonb | — | Full AnalysisReport object |
| insight_report | jsonb | — | Full FullInsightReport object (all 3 layers) |
| executive_summary | jsonb | — | ExecutiveSummary (5 bullets) |
| chart_paths | text[] | — | Chart file names, not paths (e.g. `{analysis_id}_histogram_revenue.png`), served at `/charts/{name}` |
| row_count | integer | — | Populated after profiling (from the upload, not the cleaned data: errors.md 2026-10-03) |
| column_count | integer | — | Populated after profiling (from the upload) |
| data_quality_score | numeric | — | 0.0 to 1.0, populated after analyzing |
| user_pause_response | jsonb | — | The latest pause answer, written by POST /resume and cleared by each pause-wait node before it polls (not cleared at completion) |
| pause_data | jsonb | — | The active pause question, non-null only while a pause is active (migration `20260922035037`) |

**21 columns.** This table groups them by purpose; the physical order is the baseline migration's (`supabase/migrations/20260413000000_baseline_analyses_questions_bucket.sql`), with `user_pause_response` at 20 and `pause_data` at 21. NOT NULL: `id`, `original_filename`, `stored_filename`, `status`. Every other column is nullable, including `session_id`: it has a default and `/upload` always writes one, but a row inserted without it would weaken the `get_session` check (errors.md 2026-10-05).

**Correction note:** `profile_report`, `analysis_report`, `insight_report`, and `executive_summary` are stored as raw LLM-contract dicts, not validated instances of the pydantic models named above — the model field names above do not match the actual stored keys. See decisions.md `2026-05-07 | Raw dict save to Supabase JSONB...` and `2026-06-04 | AnalysisResponse relaxes profile_report, analysis_report, insight_report, executive_summary to dict...` for the authoritative stored shapes and rationale. `cleaning_report` and `cleaning_decisions` are unaffected — they validate cleanly against their pydantic models.

### Table: questions

| Column | Type | Default | Notes |
|--------|------|---------|-------|
| id | uuid | gen_random_uuid() | Primary key |
| analysis_id | uuid | — | References analyses(id) |
| created_at | timestamptz | now() | |
| question | text NOT NULL | — | The user's question |
| answer | text | — | The computed answer in plain language |
| pandas_code | text | — | The exact pandas code used |
| status | text | 'pending' | See QuestionStatus enum |

NOT NULL: `id`, `question`; `analysis_id` is nullable. Foreign key `questions.analysis_id` → `analyses(id)` with NO ACTION on delete and update: an analysis that has questions cannot be deleted until its questions are.

### Indexes

````
CREATE INDEX idx_analyses_status ON analyses(status);
CREATE INDEX idx_analyses_created_at ON analyses(created_at);
CREATE INDEX idx_questions_analysis_id ON questions(analysis_id);
````

### Database Access and Row Level Security

Only the backend reads or writes the database, through `backend/utils/supabase_client.py` with `SUPABASE_SECRET_KEY` (role `service_role`, which has BYPASSRLS and keeps full privileges on both tables). Since Build K (migration `20260927183902_enable_rls_on_analyses_and_questions.sql`, decisions.md 2026-09-28):

- `analyses` and `questions` have RLS enabled with **zero policies**, so `anon` and `authenticated` see no rows.
- `anon` and `authenticated` hold **no privileges** on either table (`REVOKE ALL`). This also removes TRUNCATE, which RLS does not govern, and hides both tables from the GraphQL schema. Data API calls with the publishable key get 401 / `42501`.
- Default privileges for role `postgres` in `public` no longer grant new tables or sequences to `anon`/`authenticated`. Default EXECUTE on new functions is unchanged (errors.md 2026-09-28).
- The security advisor's two INFO lints `rls_enabled_no_policy` (0008) are expected and accepted: zero policies is the design.

### Supabase Client and Retry Policy

Since Build L.2 (decisions.md 2026-09-28), the database, Storage and auth clients share one injected **HTTP/1.1** `httpx.Client` (`build_http_client()` in `backend/utils/supabase_client.py`: connect and pool timeouts 10 s, read and write 120 s, at most 20 connections, idle connections dropped after 5 s). Over HTTP/1.1 each concurrent request has its own connection, so one dropped connection fails one request, not every request in flight (the HTTP/2 default did, errors.md 2026-09-28).

Every Supabase call goes through `supabase_call` (`backend/utils/supabase_retry.py`); a structural test in `tests/test_supabase_retry.py` fails on any call site that bypasses it.

- **Retried:** only transient transport errors — `RemoteProtocolError`, `ReadError`, `WriteError`, `ConnectError`, `ConnectTimeout`, `PoolTimeout` — 3 attempts, waiting 0.5 s then 1.5 s, with a warning logged for each.
- **Never retried:** postgrest `APIError`, `StorageApiError` and `HTTPStatusError` (HTTP answers, including gateway 5xx pages — a logged gap), validation errors, and read or write timeouts.
- **Writes that cannot be repeated blindly** get a "did it land?" check before a re-send:
  - Inserts (`/upload`, `/question`; ids are made in Python): a row with this id (and, for `/upload`, this `session_id`) already exists → landed. A duplicate key on a re-send also means landed.
  - POST `/resume`'s conditional update: a re-read decides — this answer stored and `pause_data` cleared → 200; the row unchanged since the pre-read → the same conditional update is re-sent; anything else → 409.
  - The pause-wait write: landed if the row shows this pause, or already holds an answer to it (matched by pause type and, for a Cleaner pause, column). The previous pause's answer, still in the row, does not count. A pause write is never repeated over an answer that arrived.
- **Everything else** (absolute `update().eq("id")` writes, reads, Storage `exists`/`download`) is a plain retry. Storage uploads use `upsert` (the string `"true"`), so a re-sent upload overwrites the same bytes.
- **The pause poll** retries each read through `supabase_call`; if that still fails, the wait loop keeps polling and raises only after 120 s of consecutive failures.

Every model call goes through `call_model` (`backend/utils/model_call.py`) in the same way, with its own structural test in `tests/test_model_call.py`. It always streams, sends the effort, and checks why the reply stopped before it returns the last text block: a truncated, refused or empty reply raises its own error, which never carries the reply's text. The SDK does not repeat a stream that breaks off in the middle, so `call_model` asks once more after 3 s, and raises if that reply breaks off too. An HTTP error from before the stream opened is the SDK's to retry, and is never repeated here.

### Supabase Storage

Bucket: `cleaned-datasets`

Keys follow the pattern: `{analysis_id}.parquet`

The bucket must exist before the Cleaner runs. The baseline migration (`supabase/migrations/20260413000000_baseline_analyses_questions_bucket.sql`) creates it as a private bucket, so applying the migrations is enough on a new project; on the original project it was created in the dashboard (decisions.md 2026-05-01, corrected 2026-10-05). Objects are removed only through the Storage API: SQL deletes on the storage tables are blocked.

The bucket is private (`public = false`), and `storage.objects` has RLS enabled with no policies, so only the backend's secret key can list, upload or download objects; the publishable key gets 400 on download and sees no buckets (verified 2026-09-28).

### Schema Migrations

**Rule 4 in CLAUDE.md is absolute:** Never modify the Supabase schema directly from Claude Code or by hand in the dashboard. All schema changes go through migration files. Migration files are committed to the repository before being applied.

Files live in `supabase/migrations/<timestamp>_<name>.sql`, end with a commented `-- DOWN (manual rollback):` block, and are committed first. Until 2026-10-11 they were then applied with the Supabase MCP `apply_migration` using the same `<name>`; the MCP is read-only since then, so applying the next one needs a temporary write path the owner approves at the time (decisions.md 2026-10-11). The remote history records its own apply-time version, not the filename's (decisions.md 2026-09-22).

**Baseline.** The first file, `20260413000000_baseline_analyses_questions_bucket.sql`, recreates the tables, indexes, RLS, revokes and bucket that existed before migrations were tracked. All three files together were proved on a fresh project to rebuild the live schema exactly (decisions.md 2026-10-05). The baseline is never applied to the live project: live already has that schema, its history does not list the baseline, and it records the other two files under apply-time versions. The repair sequence for adopting the Supabase CLI is in decisions.md 2026-10-05.

**New-table rule:** a migration that creates a table in `public` must, in the same file, `ENABLE ROW LEVEL SECURITY` on it. If the backend is the only client, it grants nothing to `anon`/`authenticated`; any grant to them needs its own decision and matching policies. A migration that creates a function in `public` must `REVOKE EXECUTE ... FROM PUBLIC, anon, authenticated` unless the function is meant to be public (errors.md 2026-09-28). `tests/test_migrations.py` enforces the table rules for every table the backend uses.

---

## Complete Project Folder Structure

````
backend/
  __init__.py
  main.py                         FastAPI entry point. Mounts StaticFiles at
                                  /charts -> backend/outputs/charts/
  config.py                       All environment variables, read once at
                                  import. Single source of truth: no other
                                  module reads an environment variable.
  agents/
    __init__.py
    profiler.py                   The Comprehender
    cleaner.py                    The Thoughtful Cleaner
    analyzer.py                   The Deep Investigator
    explainer.py                  The Translator and Advisor; also answers
                                  custom questions
    orchestrator.py               The LangGraph graph, its routing and its
                                  pause handling (the pause-wait nodes,
                                  which poll Supabase), and run_pipeline.
                                  The agents' logic lives in their own
                                  files.
  tools/
    __init__.py
    viz_tools.py                  Chart generation with matplotlib, seaborn,
                                  plotly. Saves to backend/outputs/charts/
    code_executor.py              Runs a custom question's model-written
                                  pandas code; not isolated (errors.md
                                  2026-10-05)
  models/
    __init__.py
    schemas.py                    25 pydantic models and 2 enums
  prompts/
    profiler_system.md            System prompt for The Comprehender
    cleaner_system.md             System prompt for The Thoughtful Cleaner
    analyzer_system.md            System prompt for The Deep Investigator
    explainer_system.md           System prompt for The Translator and
                                  Advisor
    question_code_generator_system.md
                                  System prompt for a custom question's
                                  pandas code
    question_answer_system.md     System prompt for a custom question's
                                  answer
  utils/
    __init__.py
    supabase_client.py            Single shared Supabase client instance
                                  (one HTTP/1.1 httpx client)
    supabase_retry.py             supabase_call: every Supabase call,
                                  retried on transient transport errors
    model_call.py                 call_model: every model call, streamed;
                                  a reply that breaks off is repeated once
    agent_guard.py                agent_work_allowed(), the route guard and
                                  the shared refusal texts
    request_gate.py               ASGI gate: Origin check, read-only refusal
                                  before the body, size caps
    langsmith_client.py           LangSmith tracing setup
    file_handler.py               Upload validation (validate_file),
                                  temporary local files, Supabase Storage
                                  upload and download, cleanup_temp_file()

frontend/
  README.md                       The frontend's guide: its two modes and
                                  its commands
  package.json                    Scripts, dependencies and Node 24
                                  (engines)
  package-lock.json               The lock that npm ci installs
  .npmrc                          ignore-scripts=true
  .env.example                    The template for .env.local: the API's
                                  address (local mode) and the public
                                  build's two settings
  .gitignore
  .eslintrc.json
  next.config.mjs                 Picks the data source at build time
                                  (NEXT_PUBLIC_DATA_SOURCE) and validates
                                  the public build's settings
  vercel.json                     Vercel's install and build commands, Git
                                  deploys and the two header sets
  tailwind.config.ts
  postcss.config.mjs
  tsconfig.json
  playwright.config.ts            e2e: local mode, every API call
                                  route-mocked
  playwright.public.config.ts     e2e: the public build of a synthetic
                                  snapshot
  playwright.snapshot.config.ts   e2e: the public build of the committed
                                  snapshot
  playwright.live.config.ts       The snapshot suite's browser specs against
                                  a running site (the live check)
  app/
    layout.tsx                    Root layout: the site-wide head and the
                                  fonts
    page.tsx                      "/": the upload page in local mode, the
                                  landing page in the public build
    not-found.tsx                 The 404 page, in both modes
    robots.ts                     robots.txt (public build)
    sitemap.ts                    sitemap.xml (public build)
    globals.css                   Theme tokens and global styles
    icon.svg                      The site's icon. scripts/brand-assets.mjs
                                  renders favicon.ico, apple-icon.png and
                                  opengraph-image.png from it and from
                                  scripts/brand/og-card.html
    favicon.ico
    apple-icon.png
    opengraph-image.png           The link-preview card
    opengraph-image.alt.txt       The card's alt text
    analysis/
      [id]/
        page.tsx                  "/analysis/<id>": the saved run's results,
                                  rendered at build time in the public
                                  build; AnalysisPageClient in local mode
        AnalysisPageClient.tsx    Local mode's analysis page: the live
                                  progress, then the results
    fonts/                        Two unused font files from the Next.js
                                  starter (tasks.md, Frontend backlog)
  components/
    FileUpload.tsx                Drag-and-drop upload zone
    AnalysisProgress.tsx          Live agent pipeline progress indicator
    PauseQuestion.tsx             The active pause question, shown inline
    AnalysisResults.tsx           The results view
    InsightReport.tsx             Three-layer report display
    ChartGrid.tsx                 Interactive chart grid
    CorrelationMatrix.tsx         The correlation matrix
    CodeBlock.tsx                 Code display with copy to clipboard
    QuestionInput.tsx             Custom question input and answer display
    SiteHeader.tsx                The public site's header
    SiteFooter.tsx                The public site's footer
    ui/                           The base components: accordion, button and
                                  input on Base UI; label and textarea as
                                  plain elements
  lib/
    mode.ts                       The data source, fixed at build time by
                                  NEXT_PUBLIC_DATA_SOURCE
    api.ts                        Local mode's API calls (axios)
    api-public.ts                 The public build's stand-in for api.ts: no
                                  axios and no request
    chart-url.ts                  Where a chart file is served, in each mode
    types.ts                      TypeScript interfaces matching schemas
    pause.ts                      Narrowing for the pause question that GET
                                  /status returns
    results.ts                    Helpers for the results view
    snapshot.ts                   The public build's data, read from
                                  snapshot/ at build time
    snapshot-rules.mjs            The snapshot's checks, which fail the
                                  public build closed
    site.ts                       The public site's name and its two
                                  build-time settings
    site-settings.mjs             The checks of those two settings
    vercel-headers.mjs            The headers vercel.json gives a path,
                                  matched as Vercel matches them
    utils.ts                      cn(), the class-name helper
    mode.test.mjs                 Unit tests of the build-time mode:
                                  next.config.mjs, mode.ts, site.ts, api.ts,
                                  api-public.ts and chart-url.ts
    results.test.mjs              Unit tests of results.ts
    site-settings.test.mjs        Unit tests of site-settings.mjs
    snapshot-rules.test.mjs       Unit tests of snapshot-rules.mjs
    package-config.test.mjs       Unit tests of package.json and .npmrc
    vercel-config.test.mjs        Unit tests of vercel.json
  e2e/                            Playwright, local mode: every API call
                                  route-mocked (mockApi.ts)
    fixtures/                     The pause questions the mocked API returns
                                  (captured_*.json and synthetic_*.json)
      snapshot/                   The synthetic snapshot the public suite
                                  builds
        analyses/
        charts/
      snapshot-broken/            Five broken snapshots, one folder each,
                                  for npm run test:builds
        chart-mismatch/
          analyses/
          charts/
        fixture-guard/
          analyses/
        forbidden-key/
          analyses/
        missing-manifest/
          analyses/
        missing-plotly/
          analyses/
          charts/
  e2e-public/                     Playwright: the public build of the
                                  synthetic snapshot; also the static server
                                  (serve-static.mjs) and the helpers the
                                  other suites share
  e2e-snapshot/                   Playwright: the public build of the
                                  committed snapshot;
                                  playwright.live.config.ts runs its browser
                                  specs against the live site
  public/                         third-party-notices.txt, served at
                                  /third-party-notices.txt
  scripts/                        The snapshot export and its unit tests,
                                  the chart copy step of build:public, the
                                  brand assets, the broken-build tests and
                                  the live check
    brand/                        The link-preview card's HTML source
  snapshot/                       The committed snapshot of one saved run:
                                  manifest.json, analyses/ and charts/
    analyses/
    charts/

tests/
  __init__.py
  conftest.py                     Suite-wide settings: no .env, dummy
                                  credentials, tracing and agent work off
  fake_supabase.py                An in-memory stand-in for the Supabase
                                  table API, with fault injection
  fake_model.py                   Streamed model replies, read by the real
                                  SDK over an in-memory transport
  test_profiler.py
  test_cleaner.py
  test_analyzer.py
  test_explainer.py
  test_orchestrator.py
  test_api.py                     The API endpoints
  test_request_gate.py            The browser-origin settings and the
                                  request gate
  test_tracing.py                 Rule 8 as enforced in code
  test_startup.py                 The start from the repository root only
  test_file_handler.py            validate_file
  test_code_executor.py
  test_viz_tools.py               The interactive charts
  test_supabase_retry.py          supabase_call and the shared client
  test_model_call.py              call_model, the one shared model call
  test_migrations.py              The migrations and the backend's Supabase
                                  key wiring
  fixtures/
    iris.csv                      15 rows, 5 columns, clean. Basic
                                  functionality tests.
    messy_data.csv                30% missing values, duplicate rows.
                                  Cleaning tests.
    time_series_data.csv          Date column, numeric values over time.
                                  Time series tests.
    ambiguous_domain.csv          An unclear domain: the Profiler's and the
                                  orchestrator's pause tests
    sparse_pairs.csv              Few complete pairs: the Analyzer's tests
    domain_pause_tierA.json       A golden domain pause: the Profiler's
                                  tests

docs/
  intelligence-philosophy.md
  architecture.md
  agents/
    profiler.md
    cleaner.md
    analyzer.md
    explainer.md
  infrastructure.md               (this file)
  ui-and-frontend.md
  plugins-and-mcps.md

supabase/
  migrations/                     The schema: three migration files, applied
                                  in filename order (Schema Migrations,
                                  above)

README.md                         The project's front page
LICENSE                           MIT
SECURITY.md                       How to report a vulnerability
CLAUDE.md                         Lean spine - always loaded
decisions.md                      Append-only decision log
tasks.md                          Current build progress
errors.md                         Error log
requirements.txt                  The backend's lock: every package, pinned
requirements-dev.txt              requirements.txt plus the test tools
                                  (pytest)
.python-version
.nvmrc
.env.example                      The template for .env
.gitignore
.claudeignore                     Token conservation
````

The block lists every tracked folder and names most files; a folder whose files it does not name is described by role. `git ls-files` lists every tracked file. A local setup also creates these, which git ignores: `backend/outputs/charts/` and `backend/uploads/`, made when the backend starts; `.env` and `frontend/.env.local`, copied from the templates and never committed; and in `frontend/`, `node_modules/`, the builds' `.next/` and `out/`, and the e2e suites' `test-results/`.

---

## Run Locally

Tested with Python 3.11.3 and Node 24 (`.python-version`, `.nvmrc`, and `engines` in `frontend/package.json`).

**Database.** Create your own Supabase project and apply every file in `supabase/migrations/` in filename order: paste each into the SQL editor, or run `supabase db push` against your own fresh project. Then copy `.env.example` to `.env` and fill it in.

**Backend.** From the repository root (the backend refuses to start from any other directory):

````
pip install -r requirements.txt    # or requirements-dev.txt, which adds pytest for the tests
python -m uvicorn backend.main:app --host 127.0.0.1 --port 8000 --workers 1 --loop asyncio --http h11
````

`--reload` is for local development only; `watchfiles`, which is in the lock, is used only by `--reload`.

**Regenerating requirements.txt** (decisions.md 2026-10-05 and 2026-11-14). The lock is the `pip freeze` of a clean install, not a hand edit. In a new, empty venv made with Python 3.11.3 (and the pip it brings, 22.3.1), install the header's direct pins, constrained to the lock, from wheels only:

````
python -m pip install --only-binary=:all: -r direct.txt -c constraints.txt
````

`direct.txt` holds the header's 18 `name==version` pins and `constraints.txt` every line of the lock's body, each with the intended version changes applied. Install requirements-dev.txt's three test pins the same way and run `python -m pip check`; `python -m pip freeze` without pytest, iniconfig and pluggy is the new body, in the freeze's order. Keep the header as it is, rewriting in place only the direct pins that changed, with one blank line before the body. A first run with no changes must reproduce the committed file byte for byte. Then M1's acceptance check: a clean venv installed from `requirements-dev.txt` exits 0, `pip check` is clean, its freeze minus the three test pins equals the lock, and the backend suite passes in it.

**Frontend.** In `frontend/`, copy `.env.example` to `.env.local`, run `npm ci`, then `npm run dev` (or `npm run build && npm start`). `frontend/.npmrc` sets `ignore-scripts=true`: npm runs no package's install script (the frontend needs none) and none of our own scripts' pre or post hooks. `npm run dev` and `npm start` listen on 127.0.0.1 only. `npx next dev -H 0.0.0.0` lets another device on the network view the local pages, but their API calls go to localhost and fail there. The backend stays on 127.0.0.1, because on the network any device could reach it: requests without an Origin pass the gate, so with agent work on, that means paid runs. For small-screen checks, use the Playwright viewports or the public build.

**Public snapshot build.** In `frontend/`, `npm run build:public` builds the public site as static files in `out/`: `next build` with `NEXT_PUBLIC_DATA_SOURCE=snapshot` set inline, then a step that copies the chart files into `out/demo/charts/`. It reads the committed snapshot in `frontend/snapshot/` (the demo analysis, exported in M2b.3a) and fails closed on anything wrong with it (decisions.md 2026-10-09 and 2026-10-13). Its `manifest.json` lists each analysis with its "About this example" note, which the analysis page shows above the results (decisions.md 2026-10-17). `npm run dev` refuses snapshot mode.

**The public build's two settings.** `npm run build:public` needs `NEXT_PUBLIC_SITE_URL`, the site's address, and `NEXT_PUBLIC_GITHUB_URL`, its GitHub repository, and fails without them, naming each missing or invalid one (decisions.md 2026-11-11). The site's address is `https://<host>`: https, a public host name (with a dot; not localhost or an IP address), no path and no trailing slash. The repository is `https://github.com/<owner>/<repo>`, with nothing after it and no `.git`. Set both inline, in `frontend/`:

````
NEXT_PUBLIC_SITE_URL=https://<host> NEXT_PUBLIC_GITHUB_URL=https://github.com/<owner>/<repo> npm run build:public
````

or put both lines in `frontend/.env.local` (`frontend/.env.example` lists them, empty): Next loads it before `next.config.mjs`, and a value set inline wins. Local mode (`npm run dev`, `npm run build`, `npm start`) ignores both, even when `.env.local` sets them, and the test suites set their own values. Any valid address works for a local check, but a deployed build must carry the real one: the canonical links, the link-preview card's address and the sitemap use it. On Vercel (M3) both are project environment variables for Production only: `frontend/vercel.json` deploys main alone, so no preview is built (M3b.1).

The footer's "Built by" link goes to the GitHub profile of the repository's owner, which lib/site.ts derives from `NEXT_PUBLIC_GITHUB_URL` (its origin plus the owner segment), so that setting must be the site owner's own repository: a fork's address, or any repository under another account, would link that account's profile under the site owner's name (decisions.md 2026-11-12).

**vercel.json and the host's headers** (decisions.md 2026-11-13). `frontend/vercel.json` sets the Next.js preset (`"framework": "nextjs"`), the install and build commands, Git deploys, `"trailingSlash": false` (a path ending in "/" answers 308 to the path without it) and no `outputDirectory` (the Next builder finds `out/` itself). The Next builder runs both commands with `sh -c` and prints each before it runs (M3b.1; decisions.md 2026-11-28). `"installCommand": "npm ci --ignore-scripts"` installs exactly the lock, where Vercel's default `npm install` promises less, and runs no install script, as `frontend/.npmrc` also says. `"buildCommand": "node -v && npm -v && echo VERCEL=${VERCEL:-unset} && npm run build:public"` puts the Node and npm versions in the build log, then `VERCEL=1`, which the SNAPSHOT_DIR guard relies on, or `VERCEL=unset` when the project hides Vercel's system variables, then the public build (without a build command the preset runs `npm run build`, the local build). `"git": {"deploymentEnabled": {"main": true, "**": false}}`: a push to main deploys, and no other branch builds. Its headers come in two disjoint sets. On `/((?!demo/charts/).*)` the page set: a Content Security Policy (`default-src 'self'`, scripts and styles `'self' 'unsafe-inline'`, `script-src-attr 'none'` so that no inline event handler runs (M3a), images, fonts, connections and frames `'self'`, `object-src 'none'`, `base-uri 'none'`, `form-action 'none'`, `frame-ancestors 'none'`), `X-Content-Type-Options: nosniff`, `Referrer-Policy: strict-origin-when-cross-origin`, a Permissions-Policy that turns off camera, microphone, geolocation, payment and USB, and `Cross-Origin-Opener-Policy: same-origin` (M3a; decisions.md 2026-11-20). On `/demo/charts/(.*)` the chart set: M2b.2's chart CSP, `script-src 'self' 'unsafe-inline'; sandbox allow-scripts`, with nosniff, `X-Robots-Tag: noindex` and `Referrer-Policy: no-referrer`. Scripts need `'unsafe-inline'`: Next's inline scripts change with every build, and a committed file cannot carry per-build hashes. HSTS is Vercel's default: the production domain sends `max-age=63072000; includeSubDomains; preload` (measured 2026-12-02 and 2026-12-04, M3b.2). If the Next builder misbehaves on Vercel, the fallback is `"framework": null` with `"outputDirectory": "out"` and `"cleanUrls": true`; under it a URL ending in `.html` answers 308 instead of 404, so e2e-public/serve-static.mjs and e2e-public/analysis.spec.ts change with it. Locally, `node e2e-public/serve-static.mjs <root dir> <port> <vercel.json>` serves `out/` with those headers, matched as Vercel matches them (lib/vercel-headers.mjs, with next's bundled path-to-regexp), and with the 308; both public e2e suites run that way.

**The live check** (M3b.1; decisions.md 2026-11-28). Two commands, run in `frontend/`, check the deployed site. The site's address, its repository and the two generated URLs are typed when they are run; the commands keep them as the placeholders below, as instructions for any deployment of this code (README.md names this repository's own site):

````
node scripts/live-check.mjs https://<host> --protected <commit URL> <branch URL>
E2E_LIVE_URL=https://<host> E2E_SITE_URL=https://<host> E2E_GITHUB_URL=https://github.com/<owner>/<repo> npx playwright test -c playwright.live.config.ts
````

`scripts/live-check.mjs` uses Node's built-ins only. It checks the status, content type and header set of the pages, the 404, the site's files, a chunk, the CSS, a font, every chart, plotly.min.js and a missing chart; the trailing slash's 308; that a URL ending in `.html` answers 404 and that `/_next/image` returns no image; HSTS, compression and the http redirect; and that `/_src`, `/_logs` and the production deployment's commit and branch URLs (on its page in the dashboard) do not serve the site to an anonymous request. It records cache-control, etag and Access-Control-Allow-Origin. Its header check is e2e-public/site.ts's `expectOneHeaderSet`: every header of the path's set with its exact value and none of the other set's own headers; the host's own headers are allowed. Its expected values are literals. It sends requests only to the addresses it is given and, live, to the site's own host over http, and follows no redirect. It uses HEAD where it needs no body (the analysis page, the site's files, Next's hashed files, the charts and plotly.min.js) and GET elsewhere, reading the body of `/`, the 404, the missing chart and the commit and branch URLs, and cancelling it for the 308, the `.html` URLs, `/_next/image`, the http redirect, `/_src` and `/_logs`. It prints one PASS, FAIL or INFO line per check and ends with `LIVE CHECK PASS` (exit 0) or `LIVE CHECK FAIL (<n>)` (exit 1). `playwright.live.config.ts` runs the snapshot suite's browser specs at 320 and 1280 px against the running site, with no web server of its own (`build-output.spec.ts` and `live.spec.ts` are left out). `E2E_SITE_URL` and `E2E_GITHUB_URL` are the two settings the build was made with, which the specs then expect: while `E2E_LIVE_URL` is set, `e2e-public/fixture.ts` takes them from there. So the live config refuses to start unless all three are set, each in its form (`E2E_LIVE_URL` an http or https origin, `E2E_SITE_URL` an https origin, `E2E_GITHUB_URL` `https://github.com/<owner>/<repo>` with nothing after it), and names the one missing or malformed; the other three Playwright configs refuse to start while `E2E_LIVE_URL` is set. Both commands can rehearse against a local build: build with the real settings, serve `out/` with `node e2e-public/serve-static.mjs out <port> vercel.json`, then run `node scripts/live-check.mjs http://127.0.0.1:<port> --local` (what only the host does becomes INFO lines) and the live config with `E2E_LIVE_URL=http://127.0.0.1:<port>`.

If the live config fails, a rerun follows this rule (decisions.md 2026-12-09): a live-config failure whose trace shows only requests with no response at all gets one rerun of the whole config after ten minutes, both runs recorded; any other failure stops at once; no Playwright retries.

While the site itself is unchanged, two runs may differ only in the commit URL's host and in the age, cache state and etag of `/` (decisions.md 2026-12-22).

**Exporting the snapshot.** `frontend/snapshot/` is written by `node scripts/export-snapshot.mjs <analysis id> <base url> --note-file <path> [--hide <chart file name>]...`, run in `frontend/`. It reads only the public GET routes and `/charts/` of a local backend, publishes only the keys the page renders, and writes nothing until the data has passed every check (decisions.md 2026-10-13). `--note-file` names a UTF-8 file holding the analysis's "About this example" note (one leading byte order mark and one trailing newline are dropped); the export writes it into `manifest.json` as `{"analyses":[{"id":"<analysis id>","note":"<note>"}]}`. A note is one line of at most 600 characters (code points), with no control or invisible format (Unicode Cf) character, no UUID and no hit of the exact scan (paths, URLs, emails, key-like strings, service and local hosts, IPv4 addresses); the build applies the same rule. A bad argument or note file exits 2 before any request or write (decisions.md 2026-10-17). Start that backend read-only from the repository root, with tracing off inline so the start makes no LangSmith call and with `AGENT_WORK_ENABLED` unset: `LANGCHAIN_TRACING_V2=false python -m uvicorn backend.main:app --host 127.0.0.1 --port 8000 --workers 1 --loop asyncio --http h11`. Pass `http://127.0.0.1:8000` as the base URL, and stop the backend afterwards. The export refuses to run while `frontend/snapshot/` or its temporary folder `frontend/.snapshot-export/` (gitignored) exists, and it never replaces or deletes either: a failure after its first write leaves the temporary folder for inspection.

**Brand assets.** `frontend/app/favicon.ico`, `apple-icon.png` and `opengraph-image.png` (the link-preview card) are generated from `app/icon.svg` and `scripts/brand/og-card.html` by `node scripts/brand-assets.mjs`, run in `frontend/` after a build (`npm run build` or `npm run build:public`): the card uses the site's own font files, which the script finds through the built CSS in `.next/static/css`, and without a build it stops and says so. It renders in Playwright's Chromium (installed as for the e2e tests) with every network request refused, and writes the three files into `app/`. `node scripts/brand-assets.mjs --check` renders them without writing anything and compares them with the files in `app/` byte for byte (exit 1 on any difference); `--out <dir>` writes them into another folder. The same sources, font files and Chromium give the same bytes (decisions.md 2026-11-11).

**The third-party notice** (decisions.md 2026-10-17 and 2026-11-20). `frontend/public/third-party-notices.txt` ships with both modes at `/third-party-notices.txt`. In order it holds a title and a preamble; plotly.js's own notices for the bundle the interactive chart loads, quoted verbatim from the plotly.js npm package of the bundled version (its LICENSE, and `dist/plotly.min.js.LICENSE.txt`, the header comments of the components bundled into plotly.min.js); then "Full license texts of the components named above": one section per component that plotly.min.js.LICENSE.txt names, in that file's order. A section is a heading line (`<name> <version> (<license>)`), one line saying where its text comes from, the text verbatim between two lines of eight hyphens (`--------`), and, where the version behind a header cannot be pinned and its versions ship two variants of the license, one sentence after the closing line giving the other variant's copyright line and why. Nothing else in the notice may be a line of eight hyphens: e2e-snapshot/build-output.spec.ts splits the notice on those lines and checks, in order, each section's heading line and its text, the text by the sha256 of the license file it comes from (`LICENSE_TEXTS`; each text is hashed with one final newline, as the packed files have), and e2e-public/build-output.spec.ts checks that `out/` ships the file byte for byte. To update it when plotly.js changes (a maintainer step that needs the network, not a CI step):

1. Take `dist/plotly.min.js.LICENSE.txt` from the new version's npm package and list the components it names.
2. Find each one's version and integrity value in plotly.js's `package-lock.json` at that version's tag. A component the lock does not hold (its code sits inside another package's prebuilt file) gets the published versions whose source carries its header, from `npm view <name> versions` and the packed tarballs.
3. In a scratch folder outside the repository, run `npm pack <name>@<version> --ignore-scripts` for each, and check each tarball's integrity against the lock.
4. Copy each license file verbatim into its section. A package without one (native-promise-only 0.8.1) gets a quote of its package.json `license` field and its README's license line, then the standard text of that license with the holder its header names, marked as reconstructed.
5. Set `LICENSE_TEXTS` to the sections' heading lines and the new files' sha256 values, both taken from the files and never typed, and run the snapshot suite's build-output project.

**Frontend tests.** In `frontend/`: `npm run test:unit` (the snapshot rules, the mode flag, the public build's lib/api swap (`lib/chart-url.ts`, `lib/api-public.ts` and next.config.mjs's replacement plugin) and image setting, the site settings, the results view's helpers, vercel.json's shape and header rules, package.json's pins and frontend/.npmrc, and the export script; Node's built-in test runner), `npm run test:e2e` (the local app with every API call route-mocked; `next dev` on port 3100), `npm run test:e2e:public` (the public build from the synthetic fixture in `e2e/fixtures/snapshot/`, served on port 3200 the way Vercel serves a static export, with vercel.json's headers; `E2E_SCREENSHOT_DIR` and `E2E_REQUEST_LOG_DIR` save screenshots and request logs), `npm run test:e2e:snapshot` (the public build from the committed snapshot, served the same way on port 3201; its `e2e-snapshot/live.spec.ts` runs `scripts/live-check.mjs --local` against that server and checks the Playwright configs' refusals) and `npm run test:builds` (five representative broken snapshots, each of which must fail the build with its own message). The builds and the three e2e suites share `.next` and `out/`: run them one after the other. The live check (above) runs against a deployed site, outside the suites.

**Agent work on or off.** CLAUDE.md Rule 8 is enforced in code. The backend is read-only by default: it starts with one warning, serves every read-only route and refuses every request that would start or continue agent work. Turn agent work on for one session with `AGENT_WORK_ENABLED=true python -m uvicorn …` (the start command above). Do not set it in `.env`: the start fails if `.env` sets it. It needs `LANGCHAIN_TRACING_V2=true`, `LANGSMITH_API_KEY`, `LANGSMITH_PROJECT`, `ANTHROPIC_API_KEY` and `ANTHROPIC_MODEL`, or the start fails with a message naming what is missing. With tracing on, the backend checks its LangSmith connection at every start, read-only included, and stops if that fails. Refusals: 503 (`SYSTEM_ERROR: Analysis is not available on this server (read-only mode).`) while agent work is off; 403 for a browser request from an origin outside `ALLOWED_ORIGINS`, Swagger's "Try it out" on `/docs` included (use curl instead); 413 for a request over the size limit; 409 for a question before the analysis is complete. Browsing the frontend from another origin on this Mac (another port) needs that origin in `ALLOWED_ORIGINS` for the session; another device on the network cannot use the API, because the backend stays on 127.0.0.1 (the Frontend paragraph above).

---

## Deploy (Vercel)

The public site has been deployed on Vercel since M3b.2 (2026-12-01 to 2026-12-04; decisions.md 2026-12-04). The settings below live in Vercel's dashboard, where the owner changes them by hand; the repository holds `frontend/vercel.json` ("vercel.json and the host's headers", above) and the Node version, in `frontend/package.json`'s engines.

- **Builds.** Vercel's GitHub app is installed on this repository alone ("Only select repositories"). The Vercel project's Root Directory is `frontend`, and `frontend/vercel.json` sets the Next.js preset, the install and build commands and Git deploys: a push to main builds and deploys to production, and no other branch builds (decisions.md 2026-11-28). Node is 24.x, in `frontend/package.json`'s engines and in the project's setting; the build log prints the Node and npm versions and `VERCEL` before the public build.
- **A push that creates no deployment.** A push can fail to create a deployment, as on 2026-12-16 (errors.md 2026-12-16): Deployments shows no new row, and the commit on GitHub has no Vercel check. The way out used then: Deployments, the three-dot menu, Create Deployment, branch main, Deploy to Production.
- **Environment variables**, each for Production only: `NEXT_PUBLIC_SITE_URL` and `NEXT_PUBLIC_GITHUB_URL` (above), and `NEXT_TELEMETRY_DISABLED=1` (since 2026-12-04). Vercel's system environment variables are exposed, so the build sees `VERCEL=1`, which the SNAPSHOT_DIR guard relies on.
- **Protection.** Vercel Authentication with Standard Protection: only the production domain is public, and every generated URL (a deployment's, a branch's, and the extra production name of the form `<project>-<team slug>.vercel.app`) answers 302 to Vercel's login.
- **The firewall.** One rate-limit rule on `/demo/charts/plotly.min.js`, the largest file: 120 requests per IP address in a fixed 10-minute window, then 429 (decisions.md 2026-11-28, change A). Hobby allows one rate-limit rule. A firewall change applies without a redeploy once it is published.
- **The kill switch.** Settings > General > Pause Project makes the whole site answer 503 `DEPLOYMENT_PAUSED`; Resume Project brings it back without a redeploy (drilled 2026-12-04).
- **Before every push to main:** the Security Review, with the push gate (docs/plugins-and-mcps.md, "Before any deployment"). **After every deployment:** the live check ("The live check", above).

---

## Environment Variables Required

The backend's variables are loaded via `backend/config.py`, which fails fast on import if a required one is missing. Always required: `SUPABASE_URL`, `SUPABASE_SECRET_KEY`; `ANTHROPIC_API_KEY` and `ANTHROPIC_MODEL` only with agent work on. `LANGSMITH_API_KEY` and `LANGSMITH_PROJECT` are required only when `LANGCHAIN_TRACING_V2` is "true" (see Run Locally). Templates: `.env.example` (backend) and `frontend/.env.example`. `SUPABASE_PUBLISHABLE_KEY` is not listed: nothing in the backend or frontend uses it, and since Build K the backend no longer loads or requires it. It may stay in `.env` for the `.live/` verification harness, which reads it directly.

| Variable | Purpose |
|----------|---------|
| ANTHROPIC_API_KEY | Claude API access for all agents |
| ANTHROPIC_MODEL | Claude model id the agents call (`.env.example`: `claude-sonnet-5-6`) |
| SUPABASE_URL | Supabase project URL |
| SUPABASE_SECRET_KEY | Supabase secret key (`sb_secret_…`, authenticates as `service_role`, bypasses RLS) — the backend's only database key |
| LANGSMITH_API_KEY | LangSmith tracing — required only when tracing is on |
| LANGSMITH_PROJECT | LangSmith project name — required only when tracing is on |
| LANGCHAIN_TRACING_V2 | "true" (case-insensitive) turns tracing on; agent work also needs AGENT_WORK_ENABLED |
| AGENT_WORK_ENABLED | Unset = off. "true" (case-insensitive) allows agent work, with tracing on; set it inline per session, not in `.env` |
| ALLOWED_ORIGINS | Browser origins the API accepts: exact origins, comma-separated; default `http://localhost:3000,http://127.0.0.1:3000`; "*" refused |
| NEXT_PUBLIC_API_URL | Frontend only (`frontend/.env.local`): the backend's base URL; `lib/mode.ts` falls back to `http://localhost:8000` when it is unset; unused in the public build |
| NEXT_PUBLIC_DATA_SOURCE | Frontend build mode: unset or empty = local; "snapshot" = the public static build, set inline by `npm run build:public`. Never in a `.env` file |
| NEXT_PUBLIC_SITE_URL | Public build only, required: the site's address, `https://<host>` with no path and no trailing slash (canonical links, the link-preview card, robots.txt and sitemap.xml); inline or in `frontend/.env.local`; ignored in local mode |
| NEXT_PUBLIC_GITHUB_URL | Public build only, required: the site's GitHub repository, `https://github.com/<owner>/<repo>` with nothing after it; inline or in `frontend/.env.local`; ignored in local mode |
| SNAPSHOT_DIR | Public build only: the snapshot directory, relative to `frontend/` and inside it, but not in its `public/`, `out/`, `.next/` or `node_modules/` (default `snapshot/`); must be unset on Vercel |
| SNAPSHOT_ALLOW_FIXTURE | Public build only: "1" lets a test fixture (`"fixture": true`) build; only the public e2e sets it |

---

## StaticFiles Mount

In `backend/main.py`, charts are served via FastAPI's StaticFiles:

````
from fastapi.staticfiles import StaticFiles
app.mount("/charts", StaticFiles(directory="backend/outputs/charts"), name="charts")
````

Charts are then accessible at `/charts/{filename}` from the frontend. The frontend references charts using this path, not the filesystem path.
