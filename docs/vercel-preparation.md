# PostgreSQL and Vercel operations

Team 10 releases Tracer to Vercel manually. Record the commit SHA for each
release and verify /health and both API entrypoints after deploying. Keep Phase 6
preview storage separate from the graded Phase 5 deployment.

## Storage and permissions

Local development still defaults to SQLite. Setting `DATABASE_URL` selects
PostgreSQL for both system data and tester sessions/reports. On Vercel this
variable is mandatory. The application never creates PostgreSQL tables.

Provision a dedicated managed PostgreSQL database. Require TLS using the
provider's connection settings (typically `sslmode=require`, or `verify-full`
with the provider CA). Use a direct owner connection for setup; use a provider
pooled application connection for runtime if available. Use a dedicated database.
Preview deployments should have a separate database from production.

Set `ADMIN_DATABASE_URL` and `DATABASE_URL` in a local setup shell, then run:

```powershell
python scripts/setup_db.py
python scripts/setup_db.py --check-only
```

The script creates the `tracer` schema, records schema version 1, and creates the
application login if absent. The owner must be permitted to create roles and
tables. Existing app credentials are verified, not silently rotated. Environment
variables are read directly; `.env.example` is documentation, not auto-loaded.
Existing SQLite records are not imported or deleted; retain the SQLite file if
you need historical local runs. This is an initial PostgreSQL schema migration.
Future schema changes require another reviewed versioned migration.

The app role receives SELECT/INSERT/UPDATE on runs, incidents and tester sessions;
audit receives SELECT/INSERT only. It cannot DELETE/TRUNCATE project tables,
create tables in `tracer`/`public`, or update schema versions. Audit triggers also
reject UPDATE/DELETE/TRUNCATE. A trigger rejects updates to finalized tester
sessions. Evidence is embedded in incident JSON, so database privileges cannot
separately protect individual evidence fields; the API controls those changes.
Owner access can change protections and must stay outside the running service.

The setup command verifies effective privileges, role attributes, memberships,
ownership and app login. A failure after setup commits can mean app credentials
or connectivity failed; resolve configuration and rerun `--check-only`. A failed
transaction before commit rolls back the schema/grant changes.

## Concurrency and tests

Short PostgreSQL operations acquire one transaction-scoped advisory lock, matching
the existing SQLite serialization guarantee across server instances. No lock is
held during outgoing HTTP calls. This favors transactional correctness over high
throughput. A database statement timeout bounds lock waits.

CI starts an isolated PostgreSQL service, runs setup twice and permission checks,
then exercises the full black-box suite against the PostgreSQL-backed app plus
cross-instance duplicate setup and database protection checks. To run those tests
locally, point `TRACER_TEST_DATABASE_URL` at a disposable, initialized database:

```powershell
python -m pytest tests/test_postgres.py -q
```

## Vercel configuration

- Use the repository root as the Vercel project root.
- FastAPI entrypoint: `server.py`, exposing `/system`, `/tester`, and `/health`.
- Python 3.12; dependencies come from `requirements.txt`.
- Set `DATABASE_URL` to the restricted app connection. Never set
  `ADMIN_DATABASE_URL` in the runtime or build environment.
- Enable Fluid Compute and confirm the project accepts the configured 300-second
  function duration. Suite timeout defaults to 240 seconds. Update any existing TRACER_SUITE_TIMEOUT_SECONDS override and redeploy; keep the suite budget below the platform duration limit.
- Set `TRACER_APPROVED_TARGETS` to the authorized system URLs before
  exposing the tester. The default project request timeout is 10 seconds. Draft checks allow
  75 seconds to observe the System response after its 60-second LLM deadline.
- Make testing endpoints reachable without an interactive Vercel login.
- Verify health, both OpenAPI/docs endpoints, and both testing directions.
  Restart/redeploy between setup and run/report to verify persistence.

The tester currently executes inside the run request. Its shielded asyncio task
survives caller cancellation only while that instance remains alive; it is not a
durable job queue. If the platform kills the function mid-run, the session stays
`running` until a report lookup after `TRACER_STALE_RUN_SECONDS` (default 330)
closes it as aborted, keeping the checks recorded before the kill. Do not retry
that session's run; create a new session. See [the operations runbook](operations.md).

References: https://vercel.com/docs/frameworks/backend/fastapi and
https://vercel.com/docs/functions/configuring-functions/duration

