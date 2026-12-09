"""Generate the Phase 6 API descriptions from the archived base schemas."""
import copy
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tracer import RELEASE_VERSION  # noqa: E402 (requires the repo root on sys.path)

original = json.loads((ROOT / 'contracts/phase2-original.json').read_text())


def ref(name):
    return {'$ref': '#/components/schemas/' + name}


def obj(properties, required=None):
    return {'type': 'object', 'required': required if required is not None else list(properties), 'properties': properties}


string = {'type': 'string', 'minLength': 1}
nullable_count = {'type': ['integer', 'null'], 'minimum': 0}
shared = {
    'SessionId': obj({'session_id': string}),
    'TestControlError': obj({'message': string, 'source': {'type': 'string', 'enum': ['tester', 'system', 'communication', 'unknown']}}),
    'CoverageMeasure': obj({'covered': nullable_count, 'total': nullable_count, 'basis': string}),
    'SystemCoverageReport': obj({'session_id': string, 'coverage': obj({'code': ref('CoverageMeasure')})}),
    'SystemSetupRequest': obj({'session_id': string, 'setup': ref('SetupSettings')}),
    'SetupSettings': obj({
        'test_now': {'type': 'string', 'format': 'date-time', 'default': '2026-10-05T15:00:00Z'},
        'registrant_type': {'type': 'string', 'enum': ['Domestic', 'FPI'], 'default': 'Domestic'},
        'at_risk_threshold_days': {'type': 'integer', 'minimum': 1, 'default': 7},
        'llm_base_url': {'type': 'string', 'format': 'uri'},
    }, []),
    'SettingsUpdate': {'type': 'object', 'additionalProperties': False, 'properties': {
        'test_now': {'type': 'string', 'format': 'date-time'},
        'at_risk_threshold_days': {'type': 'integer', 'minimum': 1},
        'llm_base_url': {'type': 'string', 'format': 'uri'},
    }},
    'TesterSetupRequest': obj({'target_url': {'type': 'string', 'format': 'uri'}}),
    'TestResult': {**obj({'test_id': string, 'outcome': {'type': 'string', 'enum': ['pass', 'fail', 'error', 'skip']},
        'message': string, 'source': {'type': 'string', 'enum': ['tester', 'system', 'communication', 'unknown']}},
        ['test_id', 'outcome', 'message']),
        'allOf': [{'if': {'properties': {'outcome': {'const': 'error'}}}, 'then': {'required': ['source']}}]},
    'SuiteReport': obj({'session_id': string, 'target_url': {'type': 'string', 'format': 'uri'},
        'results': {'type': 'array', 'items': ref('TestResult')},
        'coverage': obj({name: ref('CoverageMeasure') for name in ['code', 'component', 'system', 'model']},
                        ['code', 'component', 'system'])}),
}


def response(name, description):
    return {'description': description, 'content': {'application/json': {'schema': ref(name)}}}


def operation(method, request, success, statuses, summary, parameters=None):
    op = {'summary': summary, 'responses': {str(status): response(success, 'Successful response') for status in statuses}}
    if request:
        op['requestBody'] = {'required': True, 'content': {'application/json': {'schema': ref(request)}}}
    if parameters:
        op['parameters'] = parameters
    for status, desc in [(400, 'Invalid request'), (404, 'Unknown session'), (409, 'Conflict or not ready'), (500, 'Service failure')]:
        op['responses'][str(status)] = response('TestControlError', desc)
    return {method: op}


query = [{'name': 'session_id', 'in': 'query', 'required': True, 'schema': string}]
system = copy.deepcopy(original)
system['info']['version'] = RELEASE_VERSION
system['info']['title'] = 'Tracer Phase 6 System'
system['info']['description'] = '''Phase 6 API implementation. Test controls use tester-supplied session_id; project identity uses X-Test-Run=session_id. Empty setup uses the fixed 2026-10-05 UTC clock and Domestic registrant; registrant type is fixed per session and the settings PATCH moves the clock or at-risk threshold. Sessions are isolated and persistent. Domestic Material sets 8-K Item 1.05 with due_date = determination_date + 4 business days (weekends and observed U.S. federal holidays excluded; start day not counted); FPI Material sets 6-K with no due_date. Flags are computed from the session clock on every read: at_risk while UnderAssessment longer than at_risk_threshold_days after 00:00 UTC on discovery_date (REQ-09); overdue after due_date and warning at 1 business day or less, only while a filing is outstanding (DeterminedMaterial, DisclosureDelayed, AmendmentPending). Filings move DeterminedMaterial, DisclosureDelayed and AmendmentPending to DisclosureRecorded; form_type must equal required_form and 6-K requires home_disclosure_date. DisclosureRecorded -> AmendmentPending requires info_available_date and elements from the latest filing's unavailable_elements and sets 8-K/A due info_available_date + 4 business days (FPI: 6-K, no due date). Determinations, transitions and filings increment version; imports do not. Stale versions return 409 STALE_VERSION (REQ-21). Only determination from UnderAssessment writes materiality. Drafts (REQ-15/16) are prepared for material incidents in DeterminedMaterial, DisclosureDelayed or AmendmentPending (else 409 NOT_MATERIAL, or INVALID_TRANSITION once filed) by an OpenAI-compatible chat endpoint at the session's llm_base_url (default: Gemini). Every citation is evidence of the incident; an element with no valid citation is exactly "Not yet determined"; impact may cite any incident evidence and impact-category tags provide optional context (REQ-05); statements that state or recommend materiality are removed (REQ-08). Sensitive technical detail is flagged per element (REQ-17). An LLM error answers 503 DRAFTING_UNAVAILABLE "Drafting unavailable" at once and silence after 60 s (REQ-20); drafting never changes incident state or version. The tester hosts an LLM stub at /tester/llm-stub/{error|silent|cite}/chat/completions for AC-21. Groups (REQ-04) need at least two ungrouped UnderAssessment incidents (else 409 CONFLICT) and one determination covers every member. Evidence tags (REQ-05) replace an item's impact_categories without changing the version. NotMaterial with voluntary_disclosure sets 8-K Item 8.01 (REQ-18). Error order: identity headers, session lookup, role, incident lookup, body, version, state, state-dependent fields. Replace/delete is a DisclosureApprover-only operation: Responder and Board receive 403 FORBIDDEN_ROLE, the approver receives 405 after the incident lookup; unavailable optional routes return 501 before body validation. Control errors use message/source; project errors use error/message/field. Record timestamps use real UTC. Code coverage reports distinct executable source lines exercised by the session on the current source revision. Reading coverage does not change the measurement. Snapshot and settings endpoints are contract extensions. A read-only HTML dashboard is served at /dashboard?session_id= outside this API. Identity headers are testing conventions, not production authentication. Incident, evidence, and audit records cannot be hard-deleted through the API.'''
system['servers'] = [{'url': '/system', 'description': 'System base path'}]
system['components']['schemas'].update(copy.deepcopy(shared))
system['paths']['/test/setup'] = operation('post', 'SystemSetupRequest', 'SessionId', [201], 'Prepare a new supplied session; duplicate ID returns 409')
system['paths']['/test/setup']['post']['responses'].pop('404')
system['paths']['/test/report'] = operation('get', None, 'SystemCoverageReport', [200], 'Read session code coverage without running project operations', query)
system['paths']['/test/report/{run_id}'] = operation('get', None, 'TestReport', [200], 'Read run data snapshot',
    [{'name': 'run_id', 'in': 'path', 'required': True, 'schema': string}])
system['paths']['/test/sessions/{session_id}/settings'] = operation('patch', 'SettingsUpdate', 'TestRun', [200], 'Update test clock/settings; registrant type is fixed',
    [{'name': 'session_id', 'in': 'path', 'required': True, 'schema': string}])
for path, entry in system['paths'].items():
    if path.startswith('/test/'):
        continue
    for method, op in entry.items():
        if method not in {'get', 'post', 'put', 'patch', 'delete'}:
            continue
        for status, response_ref in [('400','BadRequest'), ('403','Forbidden'), ('404','NotFound')]:
            op['responses'].setdefault(status, {'$ref': '#/components/responses/' + response_ref})
        found = re.search(r'Requirements: ([^.]+)\.', op.get('description', ''))
        op['x-requirements'] = re.findall(r'REQ-\d+', found.group(1)) if found else (
            ['REQ-22'] if method in {'put', 'patch', 'delete'} else [])  # Replace/delete refusals.
        op['x-implementation-status'] = 'implemented'
        if path.endswith('/determination'):
            op['description'] = 'Approver only, from UnderAssessment; checks version; increments version; required_form follows registrant; domestic Material sets due_date to determination_date + 4 business days, FPI has none. Evidence refs must belong to the same incident.'
        if path.endswith('/transitions'):
            op['description'] = 'Performs DM->DisclosureDelayed, DisclosureDelayed->DM, DNM->Closed, DisclosureRecorded->Closed and DisclosureRecorded->AmendmentPending. AmendmentPending requires info_available_date (latest filing date..today) and elements from the latest filing\'s unavailable_elements; sets 8-K/A due in 4 business days (FPI: 6-K, none). All other well-formed targets return 409 INVALID_TRANSITION; determination and filing edges use their own operations.'
        if path.endswith('/filings'):
            op['description'] = 'Approver only. Records an EDGAR filing made outside Tracer from DeterminedMaterial, DisclosureDelayed or AmendmentPending (else 409) and moves the incident to DisclosureRecorded, clearing warning/overdue. form_type must equal required_form; filing_date between determination_date and today; 6-K requires home_disclosure_date (REQ-12).'
system['components']['responses']['NotImplemented']['description'] = 'NOT_IMPLEMENTED: absent optional feature (this deployment builds all of them).'
tester = {'openapi': '3.1.1', 'info': {'title': 'Tracer Phase 6 Tester', 'version': RELEASE_VERSION,
    'description': 'Class tester interface. One ordered suite per session. Store reports before returning; report lookup never reruns. Setup forwards system errors with original source/status/message. Completed suites return 200 even with failed tests. Aborts return 500 source tester with retrievable partial report. Coverage count relationships and result ID uniqueness are enforced by implementation/tests.'},
    'servers': [{'url': '/tester', 'description': 'Tester base path'}], 'paths': {}, 'components': {'schemas': copy.deepcopy(shared)}}
tester['info']['description'] = tester['info']['description'].replace('Class tester interface.', 'Agreed tester interface.')
tester['paths']['/test/setup'] = operation('post', 'TesterSetupRequest', 'SessionId', [201], 'Create session and wait for target preparation')
tester['paths']['/test/run'] = operation('post', 'SessionId', 'SuiteReport', [200], 'Execute once, store and return the complete suite report')
tester['paths']['/test/report'] = operation('get', None, 'SuiteReport', [200], 'Retrieve stored suite report; 409 before end', query)
for name, spec in [('system-openapi', system), ('tester-openapi', tester)]:
    (ROOT / f'contracts/{name}.json').write_text(json.dumps(spec, indent=2)+'\n')
(ROOT / 'contracts/operation-status.json').write_text(json.dumps([
    {'method': method.upper(), 'path': path, 'requirements': op.get('x-requirements', []),
     'implementation_status': op.get('x-implementation-status', 'implemented')}
    for path, entry in system['paths'].items() for method, op in entry.items()
    if method in {'get','post','put','patch','delete'}], indent=2)+'\n')


def model_doc():
    """docs/model-coverage.md: the design-requirement to test mapping cited by coverage.model."""
    from tracer.suite import DESIGN_REQUIREMENTS, MODEL_VERSION, cases
    ids = [test_id for test_id, _, _ in cases()]
    lines = ['# Model coverage mapping', '',
             f'Design version: **{MODEL_VERSION}**. Generated by `scripts/build_contracts.py` from',
             '`tracer/suite.py`; do not edit by hand.', '',
             'When our tester runs against our own system, its suite report includes `coverage.model`:',
             'the number of design requirements below with at least one mapped check executed (not',
             'skipped), out of all of them. Cross-team reports omit it. A check maps to a requirement',
             'when its test ID starts with one of the listed prefixes.', '',
             '| ID | Design model | Design requirement | Checks (test ID prefixes) | Planned checks |',
             '|---|---|---|---|---|']
    for rid, model, text, prefixes in DESIGN_REQUIREMENTS:
        count = sum(t.startswith(tuple(prefixes)) for t in ids)
        lines.append(f"| {rid} | {model} | {text} | {', '.join('`' + x + '`' for x in prefixes)} | {count} |")
    lines += ['', f'Total design requirements: {len(DESIGN_REQUIREMENTS)}.', '']
    (ROOT / 'docs/model-coverage.md').write_text('\n'.join(lines))


model_doc()
print('Generated system/tester contracts, operation inventory and model coverage mapping')
