# Tracer

Tracer is a FastAPI service for tracking cybersecurity incidents, importing
evidence, recording human materiality determinations, computing SEC Form 8-K
deadlines, recording filings and amendments, drafting the disclosure with an LLM
(Google Gemini) that cites the evidence, and maintaining an append-only audit trail. A separate tester API runs HTTP checks against a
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
| Metrics | `/metrics` | Availability, latency per operation, drafting and tester-run outcomes, database round trip ([operations runbook](docs/operations.md)) |

Deployed services:

- System: https://tracer-team10.vercel.app/system
- Tester: https://tracer-team10.vercel.app/tester
- System documentation: https://tracer-team10.vercel.app/system/docs
- Tester documentation: https://tracer-team10.vercel.app/tester/docs
- Dashboard: https://tracer-team10.vercel.app/dashboard
- Health: https://tracer-team10.vercel.app/health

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
response is lost, the runner polls for the stored report for the rest of its
300-second wait budget. Use `--wait-seconds` to adjust that budget. A later lookup
uses the same session ID.

To see where a run spends its time, time each suite case directly against a system (this
creates one target session and never uses a tester session):

```bash
python scripts/time_suite.py --target-url http://127.0.0.1:8000/system
```

It prints seconds, HTTP requests and seconds per request for each case, and saves
`test-results/case-timings.json`. The AC-21 silent-LLM check waits about 60 s by design, so the
tester runs it in its own target session (`<session>-ac21`) alongside the other cases.

For the human draft reviews (AC-09, AC-16 to AC-18), generate drafts for the synthetic
scenarios in `fixtures/draft_scenarios.json` and a scoring sheet with empty reviewer columns:

```bash
python scripts/export_drafts.py --target-url https://tracer-team10.vercel.app/system --count 10
```

It writes `test-results/draft-review/drafts.json` and `scoring-sheet.csv` (one row per draft
element, with its citations, the cited evidence and any sensitive-detail flags). Use `--count 20`
for the AC-09 materiality review. Each draft calls the target's LLM once.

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

- LLM-drafted Form 8-K Item 1.05 / 6-K disclosures (REQ-15) for material incidents,
  accepted by a Disclosure Approver. Every statement cites evidence of the incident;
  an element without a valid citation is exactly `Not yet determined` (REQ-16). Impact
  may cite any evidence of the incident; impact-category tags are context for the model. Statements that state
  or recommend a materiality conclusion are removed (REQ-08).
- Sensitive technical detail (IP addresses, hostnames, CVEs, unpatched systems,
  firewall rules, ports) is flagged per draft element (REQ-17).
- An LLM error or 60 s of silence returns `503` `Drafting unavailable`; nothing else
  depends on the LLM (REQ-20). Drafting never holds the database lock.
- Voluntary Item 8.01 disclosure for NotMaterial incidents (REQ-18), incident groups
  sharing one determination (REQ-04), and evidence impact-category tags (REQ-05).

See [operation status](contracts/operation-status.json) for endpoint coverage.

### LLM drafting setup

Drafting calls an OpenAI-compatible `POST {llm_base_url}/chat/completions`. A
session's `llm_base_url` defaults to Gemini; the API key is only ever sent to
Google's endpoint, never to another URL a session supplies. For local development
put the key in the git-ignored `.env.local` (only `GEMINI_*` lines are read from it):

```
GEMINI_API_KEY=your-key
GEMINI_MODEL=gemini-3.5-flash-lite
```

On Vercel, add `GEMINI_API_KEY` (and optionally `GEMINI_MODEL`) as encrypted
environment variables. The tester hosts an LLM stub for failure tests (AC-21) at
`/tester/llm-stub/error`, `/silent` and `/cite`; point a session at one with
`PATCH /system/test/sessions/{id}/settings {"llm_base_url": ...}`. Set
`TRACER_LLM_BASE_URL` to a stub to demo drafting without spending API quota.

## Validation

```bash
python -m pytest -q
python -m coverage run --source=tracer -m pytest -q
python -m coverage report
```

Static checks (the same commands run in CI's `static` job):

```bash
python -m ruff check .                    # lint: pyflakes, pycodestyle, bugbear, import order (ruff.toml)
python -m bandit -q -r tracer scripts server.py -x tracer/suite.py,scripts/demo_dashboard.py
python -m bandit -q -s B101 tracer/suite.py scripts/demo_dashboard.py
python -m pip_audit -r requirements-dev.txt   # known CVEs in pinned dependencies
```

Bandit's B101 (use of `assert`) is skipped only for `tracer/suite.py` and the demo script, where
asserts are the checks themselves. Because `python -O` strips asserts, the suite refuses to run when
they are disabled instead of reporting every check as a pass.

CI checks regression tests, static analysis (ruff, bandit, pip-audit), PostgreSQL integration and
permissions, and repository history for secrets. The HTTP suite reports 181 individual checks covering AC-01
to AC-23 (one per AC-06 state pair, one per
refused edit/delete and role, one per invalid input). Each check is its own result,
so one failure does not hide the checks after it. Clock-dependent checks are
reported as `skip` when a target has no settings PATCH, and AC-10/AC-22 are skipped
when the target does not list REQ-09/REQ-21 as built. AC-11's
730-date comparison against the `holidays` library runs in the unit tests.
When the tester checks our own system (same host, or a URL in `TRACER_OWN_SYSTEM_URLS`),
its report also includes `coverage.model`: the design requirements in
[the model coverage mapping](docs/model-coverage.md) that at least one executed check
evaluated. Cross-team reports omit it, as the class testing interface requires.
System code coverage counts distinct executable lines exercised by project
requests in the session on the current source revision. The Tester forwards
the target measurement. The committed verification/ files record the historical
Phase 3 run.

Coverage measures exercised behavior; it does not imply that every feature is
implemented.

## Deployment configuration

| Variable | Purpose |
|---|---|
| `DATABASE_URL` | Restricted PostgreSQL application connection; required on Vercel |
| `TRACER_DB_PATH` | Local SQLite path; defaults to `data/tracer.sqlite3` |
| `TRACER_APPROVED_TARGETS` | Comma-separated allowed system base URLs for the tester |
| `TRACER_PROJECT_TIMEOUT_SECONDS` | Per-target request timeout; defaults to 10 |
| `GEMINI_API_KEY` | Gemini API key for drafting; never committed |
| `GEMINI_MODEL` | Gemini model ID; defaults to `gemini-3.5-flash-lite` |
| `TRACER_LLM_BASE_URL` | Default `llm_base_url` for new sessions; defaults to Gemini |
| `TRACER_STUB_SILENCE_SECONDS` | How long the tester's `silent` LLM stub waits; defaults to 75 |
| `TRACER_OWN_SYSTEM_URLS` | Comma-separated system base URLs that count as our own for `coverage.model`; defaults to the tester's own host |
| `TRACER_SUITE_TIMEOUT_SECONDS` | Suite timeout; defaults to 240. Vercel maxDuration is 300 seconds. Update any existing Vercel environment override to 240 and redeploy; the platform must support the configured function duration |
| `TRACER_STALE_RUN_SECONDS` | Age after which a report lookup closes a tester run still marked running (its process was killed) as aborted, keeping the checks it recorded; defaults to 330 (Vercel's 300 s maxDuration plus 30) |

The application is deployed on Vercel. Setup credentials belong only in the
owner-operated database setup environment. See the
[deployment guide](docs/vercel-preparation.md) for configuration details.

