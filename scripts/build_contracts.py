"""Generate the agreed Phase 3 API descriptions from the archived base schemas."""
import copy
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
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
        'coverage': obj({name: ref('CoverageMeasure') for name in ['code', 'component', 'system']})}),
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
system['info']['version'] = '1.1.0-phase3'
system['info']['title'] = 'Tracer Phase 3 System'
system['info']['description'] = '''Agreed Phase 3 API contract. Test controls use tester-supplied session_id; project identity uses X-Test-Run=session_id. Empty setup uses the fixed 2026-10-05 UTC clock and Domestic registrant. Sessions are isolated and persistent. Phase 3 returns due_date:null and flags:[]; domestic Material uses 8-K Item 1.05, FPI Material uses 6-K. Determinations/transitions increment version; imports do not. Optional stale-version rejection is not enabled. Only determination from UnderAssessment writes materiality. The Phase 3 suite exercises 33/49 final workflow pairs. Deferred operations return 501. Error order: identity headers, session lookup, role, incident lookup, body, state. Forbidden methods return 405 after identity/role/incident checks; unavailable optional routes return 501 before body validation. Control errors use message/source; project errors use error/message/field. Record timestamps use real UTC. Per-session code coverage is unavailable and returned as null/null with a reason. Snapshot and settings endpoints are contract extensions. Identity headers are testing conventions, not production authentication. Incident, evidence, and audit records cannot be hard-deleted through the API.'''
system['servers'] = [{'url': '/system', 'description': 'System base path'}]
system['components']['schemas'].update(copy.deepcopy(shared))
system['paths']['/test/setup'] = operation('post', 'SystemSetupRequest', 'SessionId', [201], 'Prepare a new supplied session; duplicate ID returns 409')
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
        if path.endswith(('/filings', '/drafts', '/accept')):
            op['x-phase3-status'] = 'deferred'
            op['responses']['501'] = {'$ref': '#/components/responses/NotImplemented'}
            op['description'] = 'Not implemented in Phase 3; returns 501 after identity and role checks.'
        elif path == '/groups' or (method == 'patch' and '/evidence/' in path):
            op['x-phase3-status'] = 'optional-unimplemented'
        else:
            op['x-phase3-status'] = 'implemented'
        if path.endswith('/determination'):
            op['description'] = 'Approver only, from UnderAssessment; increments version; required_form follows registrant; due_date null and flags empty in Phase 3. Evidence refs must belong to the same incident.'
        if path.endswith('/transitions'):
            op['description'] = 'Only DM->DisclosureDelayed, DisclosureDelayed->DM, and DNM->Closed succeed in Phase 3. All other well-formed state targets return 409; determination edges use /determination.'
system['components']['responses']['NotImplemented']['description'] = 'NOT_IMPLEMENTED: absent optional feature or explicitly deferred Phase 4/5 operation.'
tester = {'openapi': '3.1.1', 'info': {'title': 'Tracer Phase 3 Tester', 'version': '1.1.0-phase3',
    'description': 'Class tester interface. One ordered suite per session. Store reports before returning; report lookup never reruns. Setup forwards system errors with original source/status/message. Completed suites return 200 even with failed tests. Aborts return 500 source tester with retrievable partial report. Coverage count relationships and result ID uniqueness are enforced by implementation/tests.'},
    'servers': [{'url': '/tester', 'description': 'Tester base path'}], 'paths': {}, 'components': {'schemas': copy.deepcopy(shared)}}
tester['info']['description'] = tester['info']['description'].replace('Class tester interface.', 'Agreed tester interface.')
tester['paths']['/test/setup'] = operation('post', 'TesterSetupRequest', 'SessionId', [201], 'Create session and wait for target preparation')
tester['paths']['/test/run'] = operation('post', 'SessionId', 'SuiteReport', [200], 'Execute once, store and return the complete suite report')
tester['paths']['/test/report'] = operation('get', None, 'SuiteReport', [200], 'Retrieve stored suite report; 409 before end', query)
for name, spec in [('system-openapi', system), ('tester-openapi', tester)]:
    (ROOT / f'contracts/{name}.json').write_text(json.dumps(spec, indent=2)+'\n')
(ROOT / 'contracts/operation-status.json').write_text(json.dumps([
    {'method': method.upper(), 'path': path, 'phase3_status': op.get('x-phase3-status','implemented')}
    for path, entry in system['paths'].items() for method, op in entry.items()
    if method in {'get','post','put','patch','delete'}], indent=2)+'\n')
print('Generated system/tester contracts and operation inventory')
