# Finlytics

Finlytics is an internal analytics chatbot for a synthetic B2B software company. Sales can review its own pipeline, Engineering can investigate hosting costs, and Finance and Procurement can reconcile spend and check invoice approvals.

The React client submits jobs to FastAPI. A worker retrieves the employee's catalog, asks Groq for a typed plan, and runs either a scoped PostgreSQL report or a policy lookup. Three reviewed PDFs are indexed in pgvector. PostgreSQL applies row-level security to report data and policy clauses. Redis caches scoped results and uses a separate instance for per-employee rate limits. Server-sent events stream job progress to the UI.

## Project layout

- `finlytics/` — authentication, API, job queue, worker, LLM planning, report execution, evidence and shared utilities.
- `frontend/` — React chat interface.
- `migrations/` and `scripts/generate_data.py` — PostgreSQL schema, permissions and deterministic company dataset.
- `reporting/policies/` — three internal policy PDFs.
- `deployment/` — local setup, verification, database recovery and monitoring.
- `tests/` and `evaluation/` — unit/integration checks and 13 business questions.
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

For live answers, set your Groq key in the local release configuration and start the main Compose file.

```powershell
docker compose --env-file .local/release.env up -d --build --wait --remove-orphans
```

## Verify the release

- `deployment.smoke` checks browser sign-in, results, history, and document access. Install the Playwright browser with `python -m playwright install chromium`.
- `python -m evaluation.run` scores 13 cases against the default `sales-spending-2` demo dataset. Use it with Groq enabled by running the release stack with only the main Compose file. Pass `--origin` to test a stack on a different port. The suite requires at least 11 passes, including both the restricted-access and cash-payment refusal cases.
- `python -m deployment.recovery --project finlytics` restores a temporary database and checks totals, saved answers, and evidence permissions. Run this after a successful smoke test against a quiet demo stack.

Add `--profile monitoring` to the Compose command to start Prometheus and [Grafana](http://127.0.0.1:13000/d/finlytics). The dashboard shows latency, queue age, provider tokens, retries, cache lookups, and throttling.
