# Enterprise AI Analytics Chatbot

[Technical report (PDF, 4 pages)](paper/enterprise-analytics.pdf) · [LaTeX source](paper/enterprise-analytics.tex) · [Evaluation results](evaluation/RESULTS.md)

Finlytics is an internal analytics chatbot for a synthetic B2B software company. Sales can review its own pipeline, Engineering can investigate hosting costs, and Finance and Procurement can reconcile spend and check invoice approvals.

The React client submits jobs to FastAPI. A worker retrieves the employee's catalog, asks Groq for a typed plan, and runs either a scoped PostgreSQL report or a policy lookup. Three reviewed PDFs are indexed in pgvector. PostgreSQL applies row-level security to report data and policy clauses. Redis caches scoped results and uses a separate instance for per-employee rate limits. Server-sent events stream job progress to the UI.

## How an answer is produced

The worker loads permitted metrics and dimensions through a private, in-process MCP tool. LangGraph passes this catalog to the planner. The LLM chooses a metric, date range, grouping and filters. Pydantic validates the plan and the backend compiles it into parameterized SQL.

Policy searches combine full-text and vector rankings over authorized clauses and return reviewed excerpts with page citations directly. Invoice reviews apply explicit approval rules to the recorded invoice.

## Project layout

- `finlytics/` - authentication, API, job queue, worker, LLM planning, report execution, evidence and shared utilities.
- `frontend/` - React chat interface.
- `migrations/` and `scripts/generate_data.py` - PostgreSQL schema, permissions and deterministic company dataset.
- `reporting/policies/` - three internal policy PDFs.
- `deployment/` - local setup, verification, database recovery and monitoring.
- `tests/` and `evaluation/` - unit/integration checks and 13 business questions.
- `compose.yaml` is the normal stack; `compose.test.yaml` substitutes a controlled model for offline testing.

## Database migrations

`migrations/versions/initial_schema.py` applies `schema.sql`, `reporting.sql`, and `security.sql` in that order. It retains the existing `evidence_access` revision ID: databases already at that revision require no migration. For an older intermediate revision, upgrade using the previous migration files before switching to this baseline (or use a fresh disposable demo database). Do not stamp an incomplete database as migrated.

## Fresh local demo

From a fresh checkout with Docker Desktop and Python 3.12, create a local release configuration and start one Compose project. The controlled model stub keeps this demo offline from Groq.

```powershell
python -m pip install -r requirements-release.txt
python -m deployment.stack
docker compose --env-file .local/release.env -f compose.yaml -f compose.test.yaml up -d --build --wait
```

Open [Finlytics](http://127.0.0.1:18000). The demo users include `finance`, `engineering`, `sales_east`, `sales_west`, `manager`, and `procurement`. Find the demo password in your local `.local/release.env`.

**Try the controlled demo.** Sign in as `finance` and choose October bookings to see the results by customer. As `engineering`, choose November hosting costs to see spending by vendor. The stub supports fixed report examples and smoke-test prompts, plus limited glossary and policy requests. Use the live model for arbitrary questions. First-time image builds require network access for dependencies and model weights.

For live answers, set `GROQ_API_KEY` in the local release configuration and start the main Compose file.

```powershell
docker compose --env-file .local/release.env up -d --build --wait --remove-orphans
```

## Local checks

Install `requirements-dev.txt` and run `python -m pytest -q -rs`. Integration tests migrate and seed a **disposable** PostgreSQL database with pgvector and a name ending in `_test` via `DATABASE_URL`. The rate-limit integration test needs `ADMISSION_REDIS_URL`. See [.github/workflows/ci.yml](.github/workflows/ci.yml) for service configuration.

From `frontend/`, run `npm ci` followed by `npm run build` with Node.js 22 to type-check and bundle the UI.

## Verify the release

- `python -m deployment.smoke` checks browser sign-in, results, history and document access. It also sends four simultaneous submissions with three unique keys and checks that three jobs produce matching reports. This is a concurrency check, not a sustained load test. Install the Playwright browser with `python -m playwright install chromium`.
- `python -m evaluation.run` scores 13 cases against the default `sales-spending-2` demo dataset. Use it with Groq enabled by running the release stack with only the main Compose file. Pass `--origin` to test a stack on a different port. Release verification requires all cases to pass, including both the restricted-access and cash-payment refusal cases.
- `python -m deployment.recovery --project finlytics` restores a temporary database and checks totals, saved answers, and evidence permissions. Run this after a successful smoke test against a quiet demo stack.

Add `--profile monitoring` to the Compose command to start Prometheus and [Grafana](http://127.0.0.1:13000/d/finlytics). The dashboard shows latency, queue age, provider tokens, retries, cache lookups, and throttling.

For a complete check of the running live demo on its default ports, use the following commands when no one else is using it. The smoke test briefly restarts the API and worker, then reopens both saved reports. Recovery restores a backup into a temporary database on the same cluster and removes only that copy.

```powershell
python -m deployment.smoke --mode live --restart-project finlytics
python -m deployment.recovery --project finlytics
docker compose --env-file .local/release.env exec -T worker python -m evaluation.retrieval
python -m evaluation.run
```

### Reading the evaluation

Use the live worker and the default demo seed (42). On Windows with Edge installed, PowerShell can use `$env:BROWSER_CHANNEL = 'msedge'` instead of downloading Chromium. For a server on port 18100, run:

```powershell
python -m evaluation.run --origin http://127.0.0.1:18100
```

The runner writes each outcome to `.local/evaluation.json`. Check `started_utc` and `complete` before quoting results. Use `--case <id>` to investigate one failure without overwriting the full report.

The evaluation measures the complete application rather than the LLM in isolation. For example, fully specified single-month budget variance requests can be mapped directly to a validated report plan without a model call. This route uses the same SQL compiler, employee permissions, cutoff and policy citation checks as model-generated plans. Questions outside the supported grammar still use the LLM planner.

| Metric | What counts as correct |
| --- | --- |
| Task success | All applicable checks pass for the scenario, including any follow-up, source verification or expected refusal (13 scenarios). |
| Report exact match | The report, requested period, expected result rows and any specified filters, cutoff and selection checks match (7 report turns, counting the follow-up separately). Row order and decimal formatting do not matter. |
| Policy citation Hit@1 | The first citation in the answer matches the reference clause (3 standalone policy questions). This measures the returned citation, not the raw vector ranking. |

A missing answer earns no credit. A correct report with a missing citation can still match the numerical reference but fails the overall task. These figures describe a small fixed regression suite, not production accuracy.

### Evaluating PDF retrieval

See [recorded benchmark results](evaluation/RESULTS.md) for the keyword, vector and hybrid comparison and the separate live application scores.

The retrieval benchmark covers 36 authored questions across 18 clauses in three reviewed PDFs. Six questions require two clauses. Each question supplies the document, and every clause in that document competes for rank. This isolates ranking from document selection, topic filtering, citation formatting and the LLM. The demo Finance identity must see the whole index under row-level security. The benchmark fails if any expected candidate is missing.

With the updated worker image running, compare PostgreSQL full-text search, pgvector cosine distance and hybrid Reciprocal Rank Fusion (RRF) on identical candidates. No Groq calls are needed.

```powershell
docker compose --env-file .local/release.env exec -T worker python -m evaluation.retrieval
```

Add `--json` to inspect every ranked list and reference label. For a local vector-only baseline, run `python -m evaluation.retrieval --offline-vector` with the project dependencies and cached MiniLM model. It uses dot products of normalized PDF and question embeddings without PostgreSQL or permission checks.

Scores are averaged per question. Hit@1 measures whether the first result is relevant. MRR averages the reciprocal rank of the first relevant result across the full list, with zero for misses. Recall@3 measures the fraction of required clauses found in the first three. Precision@3 divides relevant hits by three even when fewer matches are returned. With 42 labelled clauses across 108 result slots, the maximum possible mean Precision@3 here is 38.89%. Keyword search omits nonmatches. Ties use the evidence ID.

The product still requests one fused result. Recall@3 measures potential coverage if three results were available. Two documents contain only four clauses each, so Hit@1 and MRR are especially important. Treat the labels in `evaluation/retrieval_cases.json` as a development benchmark. Review ambiguous labels and use separate unseen questions before making generalization claims.
