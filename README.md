# Tracer

Tracer is a FastAPI service for tracking cybersecurity incidents, importing
evidence, recording human materiality determinations, computing SEC Form 8-K
deadlines, recording filings and amendments, and maintaining an append-only
audit trail. A separate tester API runs HTTP checks against a
compatible system using the agreed API contract.

## Local development

Requires Python 3.12.

```bash
python -m venv .venv
```

Activate with `.venv\Scripts\activate` on Windows or
`source .venv/bin/activate` on macOS/Linux, then run:

```bash
python -m pip install -r requirements-dev.txt
python -m uvicorn tracer.app:app --host 127.0.0.1 --port 8000
```

Local development defaults to SQLite. Set `DATABASE_URL` to use PostgreSQL.
Initialize PostgreSQL with the owner-only setup tool before starting the service;
see [database and deployment configuration](docs/vercel-preparation.md).

## APIs

| Interface | Base path | Documentation |
|---|---|---|
| System | `/system` | `/system/docs` |
| Tester | `/tester` | `/tester/docs` |
| Dashboard | `/dashboard?session_id=...` | Read-only HTML view of a session's incidents, due dates and flags |
| Database health | `/health` | Returns 503 when storage is unavailable |

Deployed services:

- System: https://tracer-team10.vercel.app/system
- Tester: https://tracer-team10.vercel.app/tester
- System documentation: https://tracer-team10.vercel.app/system/docs
- Tester documentation: https://tracer-team10.vercel.app/tester/docs
- Dashboard: https://tracer-team10.vercel.app/dashboard

`GET /system` and `GET /tester` return service name, version, status, and
documentation URL. Use `/health` to check database readiness.

Both API applications serve `/openapi.json` relative to their base paths.
System operations use `X-Test-Run`, `X-User-Id`, and `X-User-Role` headers.
These are testing identity conventions rather than production authentication.

Run the tester against a local system:

```bash
python scripts/run_suite.py --tester-url http://127.0.0.1:8000/tester --target-url http://127.0.0.1:8000/system
```

The command saves `test-results/report.json`. Each session runs once. If a run
response is lost, retrieve its report using the session ID instead of resending
the run request.

## Supported behavior

- Isolated test sessions with a controlled test clock.
- Incident creation and retrieval, ticketing/SIEM evidence imports, human
  determinations, workflow transitions, and audit retrieval.
- Form 8-K due dates four business days after the determination, skipping
  weekends and observed U.S. federal holidays (REQ-10); Form 6-K with no clock
  and a recorded home-country disclosure date for foreign private issuers (REQ-12).
- `warning`, `overdue` and `at_risk` flags computed from the session clock on every
  read (REQ-09, REQ-11), shown in the API and on the dashboard.
- Filing records with form type, date and EDGAR accession number (REQ-13) and
  8-K/A amendments with their own due date (REQ-14).
- Stale-version rejection with `409 STALE_VERSION` (REQ-21).
- Role checks, atomic writes, and append-only audit protection.
- Persistent PostgreSQL storage for deployment and SQLite for local development.
- Stored tester reports with pass, fail, error, and skip outcomes.

LLM drafting (REQ-15, REQ-16) is deferred to Phase 5 and returns `501`. Optional
grouping, evidence tagging and voluntary Item 8.01 disclosure are not built. See
[operation status](contracts/operation-status.json) for endpoint coverage.

## Validation

```bash
python -m pytest -q
python -m coverage run --source=tracer -m pytest -q
python -m coverage report
```

CI checks regression tests, PostgreSQL integration and permissions, and repository
history for secrets. The HTTP suite reports 156 individual checks covering AC-01
to AC-03, AC-06 to AC-15, AC-20, AC-22 and AC-23 (one per AC-06 state pair, one per
refused edit/delete and role, one per invalid input). Each check is its own result,
so one failure does not hide the checks after it. Clock-dependent checks are
reported as `skip` when a target has no settings PATCH, and AC-10/AC-22 are skipped
when the target does not list REQ-09/REQ-21 as built. AC-11's
730-date comparison against the `holidays` library runs in the unit tests.
Coverage measures exercised behavior; it does not imply that every feature is
implemented.

## Deployment configuration

| Variable | Purpose |
|---|---|
| `DATABASE_URL` | Restricted PostgreSQL application connection; required on Vercel |
| `TRACER_DB_PATH` | Local SQLite path; defaults to `data/tracer.sqlite3` |
| `TRACER_APPROVED_TARGETS` | Comma-separated allowed system base URLs for the tester |
| `TRACER_PROJECT_TIMEOUT_SECONDS` | Per-target request timeout; defaults to 10 |
| `TRACER_SUITE_TIMEOUT_SECONDS` | Suite timeout; defaults to 240. Vercel maxDuration is 300 seconds. Update any existing Vercel environment override to 240 and redeploy; the platform must support the configured function duration |

The application is deployed on Vercel. Setup credentials belong only in the
owner-operated database setup environment. See the
[deployment guide](docs/vercel-preparation.md) for configuration details.

