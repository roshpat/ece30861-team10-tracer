# Tracer

Tracer is a FastAPI service for tracking cybersecurity incidents, importing
evidence, recording human materiality determinations, and maintaining an
append-only audit trail. A separate tester API runs HTTP checks against a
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
| Database health | `/health` | Returns 503 when storage is unavailable |

Deployed services:

- System: https://tracer-team10.vercel.app/system
- Tester: https://tracer-team10.vercel.app/tester
- System documentation: https://tracer-team10.vercel.app/system/docs
- Tester documentation: https://tracer-team10.vercel.app/tester/docs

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
- Role checks, atomic writes, and append-only audit protection.
- Persistent PostgreSQL storage for deployment and SQLite for local development.
- Stored tester reports with pass, fail, error, and skip outcomes.

The current Phase 3 scope leaves due dates null and flags empty. Filings,
amendments, and drafting are deferred; unavailable operations return `501`.
Optional grouping, evidence tagging, and stale-version rejection are not enabled.
See [operation status](contracts/operation-status.json) for endpoint coverage.

## Validation

```bash
python -m pytest -q
python -m coverage run --source=tracer -m pytest -q
python -m coverage report
```

CI checks regression tests, PostgreSQL integration and permissions, and repository
history for secrets. The HTTP suite contains 13 cases. Coverage measures exercised
behavior; it does not imply that every feature is implemented.

## Deployment configuration

| Variable | Purpose |
|---|---|
| `DATABASE_URL` | Restricted PostgreSQL application connection; required on Vercel |
| `TRACER_DB_PATH` | Local SQLite path; defaults to `data/tracer.sqlite3` |
| `TRACER_APPROVED_TARGETS` | Comma-separated allowed system base URLs for the tester |
| `TRACER_PROJECT_TIMEOUT_SECONDS` | Per-target request timeout; defaults to 10 |
| `TRACER_SUITE_TIMEOUT_SECONDS` | Suite timeout; defaults to 120 |

The application is deployed on Vercel. Setup credentials belong only in the
owner-operated database setup environment. See the
[deployment guide](docs/vercel-preparation.md) for configuration details.
