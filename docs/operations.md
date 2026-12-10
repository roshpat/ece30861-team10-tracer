# Tracer operations runbook

How to deploy, check and keep Tracer running. Storage and database setup details are in
[PostgreSQL and Vercel operations](vercel-preparation.md); configuration variables are listed in
the README.

## What runs where

| Component | Where | Notes |
|---|---|---|
| System API (`/system`), Tester API (`/tester`), dashboard (`/dashboard`), `/health`, `/metrics` | One Vercel Python function (`server.py`), region iad1 | 300 s maximum duration per request (`vercel.json`) |
| Database | Managed PostgreSQL (Neon) via `DATABASE_URL` | Restricted app role; owner credentials never in Vercel |
| Drafting LLM | Google Gemini, OpenAI-compatible endpoint | `GEMINI_API_KEY`, `GEMINI_MODEL`; only drafting depends on it (REQ-20) |

## Deploy or redeploy

1. Merge to `main` with CI green (tests, static, secrets, postgres jobs).
2. Bump `RELEASE_VERSION` in `tracer/__init__.py` for a release and tag it, for example
   `git tag v1.4.0-phase6 && git push origin v1.4.0-phase6`.
3. Deploy from the Vercel project owner's account (Aakarsh). In this project, pushes from other
   GitHub accounts have not triggered production deploys.
4. Verify, in this order:
   - `GET /health` returns `200 {"status":"ok"}` (database reachable).
   - `GET /system` and `GET /tester` report the new `version`.
   - `GET /metrics` shows `internal.database.status` = `ok`.
   - Run the suite against the deployed system and keep the report:
     `python scripts/run_suite.py --tester-url https://tracer-team10.vercel.app/tester --target-url https://tracer-team10.vercel.app/system`
5. Record the commit SHA, tag and run date with the release notes.

**Rollback:** in the Vercel dashboard, promote the previous production deployment (Instant
Rollback). The database schema is unchanged between releases, so no data step is needed.

## Monitoring health

`GET /metrics` reports what one server instance has observed since it started. Vercel starts and
stops instances on demand, so read it as a sample, and use the Vercel dashboard (Logs, Observability)
for platform-wide request counts and errors.

| Metric | Field | Healthy | Act when |
|---|---|---|---|
| Availability (customer-facing) | `customer_facing.availability` | 1.0 apart from rare drafting 503s | Below 0.99, or any 5xx on core incident operations |
| Latency per operation (customer-facing) | `operations[...].p95_ms` | Core operations well under 2,000 ms | p95 above 2,000 ms on incident, evidence, determination or filing operations |
| Drafting availability (customer-facing) | `customer_facing.drafting.unavailable_503` | 0, or occasional | Repeated 503s: check the Gemini key, quota and model |
| Database round trip (internal) | `internal.database.latency_ms`, `status` | Tens of ms, `ok` | `unavailable`, or above 1,000 ms (a cold Neon compute resumes within seconds) |
| Tester run time (internal) | `internal.tester_runs.p95_seconds` | Expected about 70 s on the deployed system (133 s before the AC-21 overlap in 1.4.0) | Approaching the 240 s suite limit |
| Tester aborts (internal) | `internal.tester_runs.aborted_500` | 0 | Any: read the stored report and the function log |
| Instance age (internal) | `instance.uptime_seconds` | Minutes to hours | Constant restarts: look for crashes in the logs |

`/health` stays the readiness check: it answers 503 when the database is unavailable.

## Common problems

| Symptom | Likely cause | What to do |
|---|---|---|
| `/health` 503 | Database unreachable or credentials wrong | Check `DATABASE_URL` in Vercel and the Neon project status; run `python scripts/setup_db.py --check-only` from an owner shell |
| Drafts return 503 `Drafting unavailable` | Gemini error, quota or a 60 s timeout | Check `GEMINI_API_KEY`/`GEMINI_MODEL`; the rest of the workflow keeps working (REQ-20). For demos set `TRACER_LLM_BASE_URL` to the tester stub |
| `/tester/test/run` returns 500 | Suite aborted (target unreachable or tester fault) | `GET /tester/test/report?session_id=...` returns the stored partial report; start a new session for a rerun |
| Report lookup keeps answering 409 | Run still in progress | Wait; after `TRACER_STALE_RUN_SECONDS` (330 s) a run whose function was killed is closed as aborted on the next lookup (LIM-03) |
| Run slower than usual | Slow target or cold database | Time each case with `python scripts/time_suite.py --target-url ...` |

## Maintenance

- **Dependencies:** CI runs `pip-audit` on every push; update the pinned version and redeploy when it reports a vulnerability.
- **Secrets:** rotate `GEMINI_API_KEY` in Google AI Studio, update it in Vercel, redeploy. Gitleaks scans history in CI (REQ-23).
- **Schema:** the app never creates tables. Any schema change needs a reviewed, versioned migration run by the database owner (`scripts/setup_db.py`).

## Known limits

- `/metrics` counters are per instance and reset on restart; there is no alerting service.
- `X-User-Id`/`X-User-Role` headers are course test identities, not authentication (LIM-02).
- Drafting depends on Gemini availability and quota (LIM-01).
