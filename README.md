# Tracer Phase 3

PostgreSQL deployment support and owner-only schema/permission tooling are now
available. See [PostgreSQL and Vercel preparation](docs/vercel-preparation.md).
Vercel has not been connected or deployed. Local SQLite remains available.

Runnable system API plus standardized tester API, based on the supplied Phase 2 Tracer_V1 1.0.0 contract and the class Cross-team Testing Interface. The Phase 2 attachment was an OpenAPI contract, not the existing Python repository. This package implements that contract's Phase 3 subset; it is not a patch against unseen source files.

## Start locally (Python 3.12)

From this folder:

```bash
python -m venv .venv
```

Activate with `.venv\Scripts\activate` on Windows or `source .venv/bin/activate` in WSL/macOS/Linux, then:

```bash
python -m pip install -r requirements-dev.txt
python -m uvicorn tracer.app:app --host 0.0.0.0 --port 8000 --workers 1
```

Open system docs at `http://127.0.0.1:8000/system/docs` and tester docs at `http://127.0.0.1:8000/tester/docs`. Both services run in this one repository and process. The tester uses real HTTP calls to the supplied target, including when targeting its own system.

In another terminal:

```bash
python scripts/run_suite.py --tester-url http://127.0.0.1:8000/tester --target-url http://127.0.0.1:8000/system
```

Replace only `--target-url` to test another system. The target URL is the address of the system, not the tester and not a URL ending in `/test/setup`. The command writes `test-results/report.json`. A lost run response is handled by report lookup; the script never resends `/test/run`.

## Example links requested

The class examples are placeholders, not live services:

- Tester base URL: `https://team-a.example.edu/tester`
- Target system base URL: `https://team-b.example.edu/system`
- Old Phase 2 generic URL: `https://team-base-url.example`
- LLM stub metadata URI: `https://llm-stub.example/v1` (stored only; Phase 3 makes no LLM calls).

Example cross-team invocation, after replacing example URLs with real deployed addresses:

```bash
python scripts/run_suite.py --tester-url https://team-a.example.edu/tester --target-url https://team-b.example.edu/system
```

Sources and registration:

- Class testing spec: https://docs.google.com/document/d/1GhEVTw3a2tNJY2arfDyWgWS94kVYfgC7/edit?pli=1
- Deployed service registry: https://docs.google.com/spreadsheets/d/1bTCN3IdCcOPDYIAh7nG7WKNnv9WaAfbdkWfnnK97HL4/edit?usp=sharing
- Phase 3 report: https://www.gradescope.com/courses/1380833/assignments/8835335

Register two distinguishable actual base URLs, the shared specification URL, and timeout/access notes. Deadline supplied by course announcement: October 18. This package has not been deployed or registered for you.

## Interfaces

### System (`/system`)

- `POST /test/setup`: `{"session_id":"unique-id","setup":{"test_now":"2026-10-05T15:00:00Z","registrant_type":"Domestic"}}`; returns `201 {"session_id":"unique-id"}`. Existing ID returns 409. Empty setup uses those deterministic defaults.
- `GET /test/report?session_id=unique-id`: code coverage response, not snapshots. Code instrumentation is unavailable per session, so counts are null/null with an explanation. This is allowed by the class interface. Aggregate local unit-test coverage is a separate measure.
- `GET /test/report/unique-id`: retained pod extension returning run metadata, incidents, groups, and audit snapshots.
- `PATCH /test/sessions/unique-id/settings`: proposed pod extension for test_now, at_risk_threshold_days, and llm_base_url; returns TestRun metadata. Rejects any registrant_type update. Replaces the old repeated-setup update flow.
- All Phase 3 incident/create/read/import/determination/transition/audit endpoints; forbidden edits/deletes return 405. All project calls carry X-Test-Run=session_id, X-User-Id, and X-User-Role.
- Original groups/evidence-tagging endpoints return 501 because optional REQ-04/05 are absent. Filings/drafts/draft acceptance have explicit 501 placeholders and are **not implemented requirements** in this phase.

### Tester (`/tester`)

- `POST /test/setup`: `{"target_url":"http://127.0.0.1:8000/system"}`. Generates session ID, passes it to system setup, waits, and returns 201 only after readiness. System setup failures preserve status/message/source. No runnable tester session on failure.
- `POST /test/run`: `{"session_id":"returned-id"}`. Runs one ordered suite; returns 200 with complete report even if tests fail. Concurrent/later calls return 409. Tester abort returns 500 and persists partial results with error/skip outcomes.
- `GET /test/report?session_id=returned-id`: stored immutable report; 409 before end; 404 unknown session. Never reruns tests.

Test-control errors use message/source. Project errors use the original flat error/message/field schema. Error outcomes identify tester/system/communication/unknown sources. Expected project rejections are passing tests.

## Phase 3 behavior

- Incident starts UnderAssessment, version 1. Only a human DisclosureApprover request records materiality.
- Successful determination edges: UnderAssessment -> DeterminedMaterial or DeterminedNotMaterial.
- Successful `/transitions` edges: DeterminedMaterial -> DisclosureDelayed; DisclosureDelayed -> DeterminedMaterial; DeterminedNotMaterial -> Closed.
- Each determination/transition increments version. Import does not increment incident version. Required request versions are validated, but stale-version rejection (optional REQ-21) is absent and not advertised.
- Material domestic required_form is `8-K Item 1.05`; material FPI is `6-K`; NotMaterial is null. due_date remains null and flags empty in this Phase 3 profile.
- One bad evidence item rejects the complete batch. Normalize only source-matching fixtures. Evidence IDs are opaque and scoped to the incident/session.
- Identity/role checks precede body validation. Error order: missing headers -> unknown session -> forbidden role -> unknown incident -> invalid body -> invalid state. Forbidden method check follows identity/role/incident checks; unimplemented optional routes check identity/role before returning 501 and do not validate unused bodies.
- Date rules use the session UTC test_now date. Discovery cannot be in the future; determination dates can equal discovery or test today. Import, recorded-at, and audit timestamps use actual UTC server time.
- Successful mutations and audit writes share a SQLite transaction. Rejected project requests do not change data or add mutation audit entries. One audit entry per import request. Audit reads are ordered; database triggers also reject UPDATE/DELETE on the audit table.

## Automated checks and coverage

```bash
python -m pytest -q
python -m coverage run --source=tracer -m pytest -q
python -m coverage report
```

The deployed black-box suite has 13 reported test cases, each containing multiple checks. It includes 100-incident AC-01, 40-fixture AC-03, all 33 phase-eligible AC-06 state pairs, AC-02/07/08/20, API portions of AC-09/23, plus identity/role, optional-operation, transition validation, and control checks. Test IDs map to ACs in `tracer/suite.py`. Expected outputs come from the original contract and the explicitly documented Phase 3 profile, not from reading the target's internal implementation.

The tester's default suite is Domestic with a fixed October 5 clock. FPI required_form behavior is implemented and tested in local contract tests, and staff can prepare an FPI system session directly. The deployed suite does not claim FPI scenario coverage.

Component denominator: session control, incident storage, evidence ingestion, workflow, audit (5). Component coverage counts project/control components contacted in this suite. System denominator: nine Phase 3 API ACs, counting an AC once when at least one planned check is attempted. It measures exercised criteria, not success. AC-06 is 33/49 of final state-pair scope; AC-09 and AC-23 are API portions only. Neither 9/9 AC coverage nor pass results mean complete final-project compliance. These proposed denominators and rules require shared pod agreement.

AC-24 is the separate gitleaks full-history CI job; it is not remotely measurable via the project API. Set both CI jobs as required checks in repository branch protection. The workflow uses the official Gitleaks CLI Docker image with --log-opts="--all" so the whole fetched history is scanned; it does not require a gitleaks-action organization license. No full-history scan of your actual repository has been performed here because the repository was not supplied. SQLite audit triggers demonstrate append-only behavior, but do not constitute a PostgreSQL role-permission review.

## Deployment and configuration

Docker is supplied. Example:

```bash
docker build -t tracer-phase3 .
docker run --rm -p 8000:8000 -v tracer-data:/data tracer-phase3
```

Use a persistent volume/disk for `/data` and a host supporting a long HTTP request for the suite. One worker is the documented deployment profile. Sessions and snapshots persist in SQLite; reports also persist. There is no automatic cleanup or reset that deletes historical records. Store settings with environment variables:

| Variable | Default | Purpose |
|---|---|---|
| TRACER_DB_PATH | data/tracer.sqlite3 | Persistent system and tester storage |
| TRACER_PROJECT_TIMEOUT_SECONDS | 10 | Timeout for each outgoing target call; no automatic retries |
| TRACER_SUITE_TIMEOUT_SECONDS | 120 | Suite deadline, including coverage collection |
| TRACER_APPROVED_TARGETS | unset | Optional comma-separated list of approved system base URLs |

Register system setup limit 20 seconds, tester setup limit 20 seconds, and tester run limit 130 seconds for the default configuration; caller timeout should exceed these limits. Project request timeout is 10 seconds, no retries. Server/proxy hosting must allow those limits. Request cancellation does not trigger a repeat: suite task is retained independently and stores its report. A process crash may leave no final report; start a new session to repeat.

SQLite is the local development adapter; `DATABASE_URL` selects PostgreSQL for deployment. Run the owner-only setup tool before starting with PostgreSQL. No credentials are embedded. This service implements the assignment's test identity convention, not production authentication, and uses synthetic evidence only.

## Files and integration

- `tracer/system.py`: system setup/report, retained snapshots/settings, and project behavior.
- `tracer/tester.py`: tester orchestration and lifecycle/report storage.
- `tracer/suite.py`: black-box tests and AC mapping.
- `tracer/store.py`: transactional storage and append-only audit triggers.
- `tracer/validation.py`: original-schema validation and flat project errors.
- `contracts/phase2-original.json`: exact structured contract extracted from your attachment.
- `contracts/system-openapi.json`, `tester-openapi.json`: proposed updated descriptions. Each app serves its description at its own `/openapi.json` and `/docs`.
- `contracts/operation-status.json`: inventory of every original operation and its Phase 3 status.
- `fixtures/`: 20 ticketing and 20 SIEM items. Freeze fixture edits with expected-output changes.
- `tests/`: direct contract, isolation, rollback, database, concurrency, and tester failure/lifecycle checks.

To integrate into an existing FastAPI repository, port/mount the system and tester apps, adapt the storage layer, and keep old snapshot access. The standardized setup now requires supplied session_id; callers that expect server-generated run_id or setup updates must change.

## Pod decisions before submission

This is a proposed `1.1.0-phase3` profile, not an already approved pod contract. Agree with both teams on snapshot/settings extensions, optional-operation/error precedence, null due_date/empty flags, coverage denominators, and partial transition coverage. The other team's PDF has conflicting version wording; this implementation follows its specific import-no-increment rule. Re-determination remains 409; adding it in Phase 4 needs a contract change. Required filings/deadlines/amendments and later LLM work remain Phase 4/5. Record all deviations, agreements, and target phases in the report. Shared requirement reductions still require instructor sign-off under the assignment.

Run your tester against the other team's system and their tester against yours. Save reports, run dates, release SHA/tag, and issues/owners. Phase 3's cross-team check permits mismatches but requires working interfaces and well-formed reports.

## Verification included in this package

37 local tests passed; 13/13 black-box cases passed over real local HTTP. Local aggregate source statement coverage: 95.5%. `verification/` contains the live report, local coverage data, and summary. These are local results, not a deployed or cross-team submission run.
