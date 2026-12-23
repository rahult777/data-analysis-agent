# Omnalynt

<img src="frontend/app/opengraph-image.png" width="600" alt="Omnalynt. An agentic analytics pipeline: LLM reasoning, deterministic execution, human checkpoints.">

Omnalynt runs a CSV or Excel (.xlsx) file through four AI agents that profile it, clean it, analyze it and write one report at three depths. Code does the computing and the model the reasoning; where a choice belongs to a person, the run stops and asks.

**Live site:** [omnalynt.vercel.app](https://omnalynt.vercel.app) shows one saved run of the real pipeline on a small synthetic sales dataset, as the agents wrote it, known errors included. It is a read-only copy: it cannot take a file or start an analysis.

**Video:** [a real run in about three and a half minutes](https://www.youtube.com/watch?v=aoyZ4NDZo2I), recorded on the local app with the same dataset: the upload, the three questions the run stops to ask, and the report. The waits are sped up.

## Highlights

- **Four agents in one LangGraph pipeline.** The Profiler works out what kind of data it is, the Cleaner cleans it, the Analyzer investigates it, and the Explainer writes the report.
- **Two human checkpoints.** The run stops and asks the person running it when the Profiler's confidence in the data's domain is below 80 out of 100, and when a column is more than 30% empty or extreme values need a person's call.
- **Code computes, the model reasons.** Python computes the column statistics (all but the Profiler's missing-value percentage), the duplicate counts, the correlations and every chart. The Cleaner's model chooses from a fixed set of operations, which Python checks and runs. A correlation that rests on fewer than 30 complete pairs is labelled "Cannot Determine" instead of being reported as a finding.
- **One report at three depths:** a summary for decision-makers, the full narrative for analysts, and the methods and limits for data scientists.
- **A static public site and a local backend.** The public site is static files, with no backend, database or key online. The backend runs on its author's computer, and its agents run only when that is turned on for one session, with tracing on.
- **Tests:** more than 1,000 backend tests and more than 300 browser tests in three suites, plus unit tests, build tests and a live check of the deployed site.

## How it works

In the docs the project is called the Data Analysis Agent, after the repository.

### The pipeline

```mermaid
flowchart TD
    upload["Upload a CSV or .xlsx file"] --> checks["File type, size and content checks"]
    checks -->|rejected| rejected["Error message, and no record is created"]
    checks -->|accepted| profiler["Profiler"]
    profiler -->|domain confidence below 80| domain_pause["Pause: the person confirms or corrects the domain"]
    domain_pause -->|answer| profiler
    profiler -->|no question| cleaner["Cleaner"]
    cleaner -->|a cleaning question| cleaning_pause["Pause: the person makes one cleaning decision"]
    cleaning_pause -->|answer| cleaner
    cleaner -->|no question| analyzer["Analyzer"]
    analyzer --> explainer["Explainer"]
    explainer --> report["Report at three depths"]
    report -->|on request| question["Custom question: model-written pandas code runs on the cleaned data"]
```

In words: an upload is checked for its file type, its size and its content, and a rejected file gets an error message and no database record. An accepted file starts the pipeline, which runs asynchronously while the page polls its status every 3 seconds. If the Profiler's confidence in the data's domain is below 80, the run pauses until the person confirms or corrects the domain, and the Profiler runs again with the answer. When the Cleaner has a question (a column more than 30% empty, or extreme values that need a person's call), the run pauses for that one decision, and the Cleaner runs again with the answer. Then the Analyzer and the Explainer run, and the report is ready at three depths. Each agent's report is saved to Supabase, and the cleaned data is stored in Supabase Storage as a parquet file, which custom questions read. If an agent fails, the run ends with an error status. Custom questions exist only in the local app. The flow step by step: [docs/infrastructure.md](docs/infrastructure.md).

### Two deployments

```mermaid
flowchart LR
    subgraph local_app ["Local app on one computer, and the services it calls"]
        browser["Browser"] --> frontend["Next.js frontend"]
        frontend --> backend["FastAPI backend on 127.0.0.1"]
        backend --> pipeline["LangGraph pipeline with the four agents"]
        pipeline --> claude["Claude, through the Anthropic API"]
        pipeline --> langsmith["LangSmith tracing"]
        backend --> supabase["Supabase database and storage"]
        pipeline --> supabase
    end
    subgraph public_site ["Public site, with no backend, database or key"]
        vercel["Vercel serving static files"] --> visitors["Visitors"]
    end
    backend -->|export script| snapshot["Snapshot of one saved run, committed to the repository"]
    snapshot -->|static build on each push to main| vercel
```

In words: the full app runs on one computer. The browser uses the Next.js frontend, which calls the FastAPI backend on 127.0.0.1. The backend runs the LangGraph pipeline, whose agents call Claude through the Anthropic API and are traced in LangSmith, and the data is kept in Supabase's database and storage. An export script (frontend/scripts/export-snapshot.mjs) reads one finished run from that backend, with GET requests to a loopback address only, and writes it to frontend/snapshot/, which is committed. On each push to main, Vercel builds the public site from that snapshot as static files and serves them to visitors. The site makes no API request.

## Design and safety

- **Static files online.** The public site has no backend, database or key online.
- **The backend stays local.** It is started on 127.0.0.1 by its documented command, and it is read-only by default: agent work runs only when `AGENT_WORK_ENABLED` is `true` for one session, and only with LangSmith tracing on. Otherwise every request that would start or continue agent work is refused with 503, in layers, the first before the request body is read. A request other than GET, HEAD or OPTIONS from a browser origin outside `ALLOWED_ORIGINS` is refused with 403, and request sizes are capped.
- **Keys** live only in the backend's `.env`, which is never committed. The frontend holds none.
- **The database** is reached only by the backend. Its tables have Row Level Security on with no policies, and the public client roles hold no privileges on them, so the publishable key can neither read nor write them. The storage bucket is private. There are no per-user accounts.
- **The public site's headers:** a Content Security Policy and other security headers on every page, a separate set on the chart files, and HSTS. Every generated Vercel URL is behind Vercel's login (Standard Protection), and the largest file has a rate limit.

Accepted, and why:

- npm audit reports advisories for Next.js 14.2.35 and for development-only packages. The public site serves static files with no server code online, and the development packages are not shipped. The upgrades are planned in [tasks.md](tasks.md), under "Next.js upgrade".
- Custom-question code execution is not isolated from the server's files or network and has no enforced time or resource limit (errors.md, 2026-10-05). It is reachable only on a local backend with agent work turned on, and public interactive use needs both fixed first.

To report a vulnerability, see [SECURITY.md](SECURITY.md).

## Stack

- **Backend:** Python 3.11, FastAPI and Uvicorn, LangGraph, the Anthropic SDK, LangSmith (with langchain-core for its callbacks), the Supabase client, pandas, numpy, matplotlib, seaborn, plotly, pydantic and pyarrow. Every package, direct and transitive, is pinned in requirements.txt.
- **Frontend:** Next.js 14 (App Router), TypeScript in strict mode, Tailwind CSS 3, Base UI, Framer Motion, and axios in local mode.
- **Services:** Supabase (Postgres and Storage), Claude through the Anthropic API, LangSmith, and Vercel for the public site.
- **Tests:** pytest, Playwright and Node's built-in test runner.

## Run it locally

The full steps are in [docs/infrastructure.md](docs/infrastructure.md#run-locally). In short:

1. **Prerequisites:** Python 3.11 and Node 24 (tested with Python 3.11.3), and a Supabase project of your own. Agent work also needs an Anthropic API key and a LangSmith account.
2. **Database:** apply every file in `supabase/migrations/` to your project, in filename order. Then copy `.env.example` to `.env` and fill it in.
3. **Backend:** from the repository root, run `pip install -r requirements.txt`, then `python -m uvicorn backend.main:app --host 127.0.0.1 --port 8000 --workers 1 --loop asyncio --http h11`. It starts read-only.
4. **Frontend:** in `frontend/`, copy `.env.example` to `.env.local`, run `npm ci`, then `npm run dev`.
5. **Agent work:** put `AGENT_WORK_ENABLED=true` in front of the backend's command, for that session only, never in `.env`. It needs tracing on (`LANGCHAIN_TRACING_V2=true`) and the LangSmith and Anthropic settings, or the start fails and names what is missing. Each analysis and each custom question then makes paid calls to the Anthropic API.
6. **The public build:** in `frontend/`, `NEXT_PUBLIC_SITE_URL=https://<host> NEXT_PUBLIC_GITHUB_URL=https://github.com/<owner>/<repo> npm run build:public` builds the static site into `out/` from the committed snapshot.

## Tests

- **Backend:** after `pip install -r requirements-dev.txt`, run `python -m pytest tests` from the repository root: more than 1,000 tests. The suite never reads `.env`, uses dummy credentials that reach no real service, and turns tracing and agent work off (tests/conftest.py).
- **Frontend**, in `frontend/` (more in [frontend/README.md](frontend/README.md)):
  - `npm run test:unit`: unit tests, with Node's built-in test runner;
  - `npm run test:e2e`: the local app, with every API call route-mocked;
  - `npm run test:e2e:public`: the public build of a synthetic snapshot;
  - `npm run test:e2e:snapshot`: the public build of the committed snapshot;
  - `npm run test:builds`: five broken snapshots, each of which must fail the build.

  The three Playwright suites hold more than 300 browser tests. Run `npx playwright install chromium` once first, and run the builds and the suites one after the other: they share `.next` and `out/`.
- **The live site:** two commands check the deployed site's statuses, types and headers, and run the snapshot suite's browser tests against it ([docs/infrastructure.md](docs/infrastructure.md), "The live check").

## The records

- [decisions.md](decisions.md): the architectural and design decisions, dated, as a rule logged when each is made.
- [tasks.md](tasks.md): the roadmap, what is done, and the backlog.
- [errors.md](errors.md): the errors and known issues, each with its cause and its fix or its status.
- [docs/](docs/): the architecture, the infrastructure (the pipeline's flow, the API, the database, running and deploying), the UI, the four agents, the intelligence philosophy, and when and how plugins and MCPs are used.
- [CLAUDE.md](CLAUDE.md): the rules the coding agent works under.

In the three logs, existing text is not rewritten (decisions.md, 2026-09-25, records the one exception): corrections and status updates are added as dated notes, and only status markers change in place, such as a task's checkbox or "not yet committed" replaced by the commit hash.

Key decisions, each dated as in [decisions.md](decisions.md):

- 2026-04-14: every report is written at three layers at once, for an executive, an analyst and a data scientist.
- 2026-04-14: the run pauses for a person when the domain confidence is below 80%, and when a column is more than 30% missing.
- 2026-05-08: LangGraph runs the pipeline, and the pauses are nodes that poll the database for the answer.
- 2026-09-17: Python owns the Profiler's column statistics (all but the missing-value percentage), and overwrites the model's copies of them.
- 2026-09-26: the Cleaner's decisions run only as named operations from a closed set, which Python validates and runs.
- 2026-09-27: a correlation on fewer than 30 complete pairs of values is labelled Cannot Determine, enforced in Python.
- 2026-09-28: Row Level Security with no policies, and no privileges for the public client roles.
- 2026-10-06: the public demo is a static snapshot, and agent work is opt-in, traced and refused in layers.
- 2026-10-09: the public site is a static export, chosen at build time, and its build fails closed.
- 2026-11-13: the public site gets two separate header sets, one for the pages and one for the chart files.
- 2026-11-28: Vercel installs exactly the lock, only main deploys, and the live check is code.
- 2026-12-04: the site is live, with every generated URL behind Vercel's login and a rate limit on the largest file.
- 2026-12-23: the agents move from Claude Sonnet 4.6 to Claude Sonnet 5.6, and every model call goes through one function.

## Known limitations

- An .xls file passes the upload checks but then fails in the Profiler, because xlrd is not installed (errors.md, 2026-09-18). Use .xlsx or CSV.
- A run lives in one server process: if the backend restarts during a run, nothing continues it, and its status stays where it was (docs/infrastructure.md, "Pause State Design").
- The Technical layer's code blocks are written by the Explainer's model to illustrate each step. They are not the code that ran, and the page says so (errors.md, 2026-10-14).
- The site's saved run (2026-10-03) and the video (2026-12-17) were made on Claude Sonnet 4.6, before the agents moved to Claude Sonnet 5.6. The known errors in the saved report are logged in [errors.md](errors.md).
- The saved run's charts include flag columns drawn as if they were measures; the pipeline draws its identifier columns that way too, and those two charts are left out of the site (errors.md, 2026-10-06).
- starlette 0.37.2's known advisories wait for the backend's web-stack upgrade, planned in [tasks.md](tasks.md).

## How it was built

Omnalynt was built with Claude Code, Anthropic's coding agent, directed by its author. The work follows a written process: a plan before each change and an evaluation before each complex one, tests and reviews after it, and its decisions, tasks and failures recorded in decisions.md, tasks.md and errors.md. The rules the agent works under are in CLAUDE.md.

## License

The project's own code and documents are under the [MIT license](LICENSE). The repository also holds third-party files, each under its own terms: plotly.min.js, the chart library's bundle (in the committed snapshot and two test fixtures), whose notices are in [frontend/public/third-party-notices.txt](frontend/public/third-party-notices.txt); two font files from the Next.js starter, frontend/app/fonts/GeistVF.woff and frontend/app/fonts/GeistMonoVF.woff, which the app does not use; and 15 rows of the Iris data set, in tests/fixtures/iris.csv. The components in frontend/components/ui/ and frontend/lib/utils.ts began as shadcn/ui components, generated into the frontend's scaffold.

Built by Rahul Tanikanti ([rahult777](https://github.com/rahult777)).
