"""Phase 3 project behavior. Test controls follow the class session interface."""
import copy
import json
import re
import uuid

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException

from .store import Store
from .validation import APIError, ORIGINAL, day, decode, fail, timestamp, utcnow, validate

ALL = {'Responder', 'DisclosureApprover', 'Board'}
WRITERS = {'Responder', 'DisclosureApprover'}
APPROVER = {'DisclosureApprover'}
COVERAGE = {'covered': None, 'total': None,
            'basis': 'Source lines for this session; per-session target instrumentation unavailable'}
ALLOWED = {('DeterminedMaterial', 'DisclosureDelayed'),
           ('DisclosureDelayed', 'DeterminedMaterial'), ('DeterminedNotMaterial', 'Closed')}


def local_path(request):
    return request.url.path[len(request.scope.get('root_path', '')):]


def new_id(prefix):
    return prefix + '-' + uuid.uuid4().hex


def audit(db, sid, user, action, target, before, after):
    entry = {'entry_id': new_id('audit'), 'user_id': user, 'timestamp': utcnow(),
             'action': action, 'target_id': target, 'before': before, 'after': after}
    db.execute('INSERT INTO audit(run_id,incident_id,data) VALUES(?,?,?)',
               (sid, target, json.dumps(entry)))


def identity(request, db, roles, iid=None):
    for header in ('X-User-Id', 'X-User-Role', 'X-Test-Run'):
        if not request.headers.get(header, '').strip():
            fail(header, 'Required identity header is missing or empty')
    if request.headers['X-User-Role'] not in ALL:
        # The contract's Role enum makes an unknown role invalid input, not a forbidden role.
        fail('X-User-Role', 'X-User-Role must be Responder, DisclosureApprover or Board')
    sid = request.headers['X-Test-Run']
    run = Store.run(db, sid)
    if run is None:
        raise APIError(404, 'NOT_FOUND', 'Unknown test session')
    if request.headers['X-User-Role'] not in roles:
        raise APIError(403, 'FORBIDDEN_ROLE', 'Role cannot perform this operation')
    incident = Store.incident(db, sid, iid) if iid else None
    if iid and incident is None:
        raise APIError(404, 'NOT_FOUND', 'Incident not found in this test session')
    return sid, run, incident, request.headers['X-User-Id']


def build_system(store):
    app = FastAPI(title='Tracer Phase 3 System')
    app.state.store = store

    @app.exception_handler(APIError)
    async def api_error(request, exc):
        body = exc.body
        if local_path(request).startswith('/test/') and 'source' not in body:
            body = {'message': body['message'], 'source': 'system'}
        return JSONResponse(body, status_code=exc.status)

    @app.exception_handler(HTTPException)
    async def http_error(request, exc):
        if local_path(request).startswith('/test/'):
            body = {'message': str(exc.detail), 'source': 'system'}
        else:
            body = {'error': 'METHOD_NOT_ALLOWED' if exc.status_code == 405 else 'NOT_FOUND',
                    'message': str(exc.detail)}
        return JSONResponse(body, status_code=exc.status_code, headers=exc.headers)

    @app.exception_handler(Exception)
    async def internal_error(request, exc):
        return JSONResponse({'message': 'System operation failed', 'source': 'system'}, status_code=500)

    @app.post('/test/setup', status_code=201)
    async def setup(request: Request):
        data = decode(await request.body())
        sid = data.get('session_id')
        if not isinstance(sid, str) or not sid.strip():
            fail('session_id', 'A nonempty tester-supplied session_id is required')
        settings = data.get('setup')
        if not isinstance(settings, dict):
            fail('setup', 'setup must be an object')
        # Empty setup is supported for staff calls; this pod uses deterministic defaults.
        settings = {'test_now': '2026-10-05T15:00:00Z', 'registrant_type': 'Domestic', **settings}
        if 'run_id' in settings:
            fail('setup.run_id', 'Use the supplied session_id; setup cannot update runs')
        validate('TestRunRequest', settings)
        timestamp(settings['test_now'], 'setup.test_now')
        with store.transaction() as db:
            if Store.run(db, sid):
                raise APIError(409, 'CONFLICT', 'Session ID already exists')
            run = {'run_id': sid, 'test_now': settings['test_now'],
                   'registrant_type': settings['registrant_type'],
                   'at_risk_threshold_days': settings.get('at_risk_threshold_days', 7),
                   'llm_base_url': settings.get('llm_base_url', 'https://llm-stub.example/v1'),
                   'implemented_optional': []}
            db.execute('INSERT INTO runs VALUES(?,?)', (sid, json.dumps(run)))
        return {'session_id': sid}

    @app.get('/test/report')
    async def report(request: Request):
        sid = request.query_params.get('session_id', '')
        if not sid.strip():
            fail('session_id', 'session_id query parameter is required')
        with store.transaction() as db:
            if not Store.run(db, sid):
                raise APIError(404, 'NOT_FOUND', 'Unknown test session')
        return {'session_id': sid, 'coverage': {'code': COVERAGE}}

    @app.get('/test/report/{run_id}')
    async def snapshot(run_id: str):
        with store.transaction() as db:
            if not Store.run(db, run_id):
                raise APIError(404, 'NOT_FOUND', 'Unknown test session')
            return Store.snapshot(db, run_id)

    @app.patch('/test/sessions/{session_id}/settings')
    async def settings_update(session_id: str, request: Request):
        raw = await request.body()
        with store.transaction() as db:
            run = Store.run(db, session_id)
            if run is None:
                raise APIError(404, 'NOT_FOUND', 'Unknown test session')
            data = decode(raw)
            if 'registrant_type' in data:
                fail('registrant_type', 'Registrant type is fixed at session setup')
            if set(data) - {'test_now', 'at_risk_threshold_days', 'llm_base_url'}:
                fail('body', 'Unsupported settings field')
            validate('TestRunRequest', data)
            if 'test_now' in data:
                timestamp(data['test_now'], 'test_now')
            run.update(data)
            db.execute('UPDATE runs SET data=? WHERE id=?', (json.dumps(run), session_id))
            return run

    async def project(request: Request):
        raw = await request.body()
        path = local_path(request).rstrip('/')
        method = request.method
        iid = request.path_params.get('incident_id')
        forbidden = method in {'PUT', 'DELETE'} and (path.endswith('/audit') or
                     bool(re.fullmatch(r'/incidents/[^/]+', path)) or '/evidence/' in path)
        forbidden |= method == 'PATCH' and path.endswith('/audit')
        deferred = path.endswith(('/filings', '/drafts', '/accept'))
        roles = ALL if method == 'GET' or forbidden else APPROVER if (
            path.endswith(('/determination', '/transitions')) or deferred) else WRITERS
        with store.transaction() as db:
            sid, run, incident, user = identity(request, db, roles, iid)
            if forbidden:
                raise APIError(405, 'METHOD_NOT_ALLOWED', 'Records cannot be replaced or hard-deleted')
            if deferred:
                raise APIError(501, 'NOT_IMPLEMENTED', 'Required capability deferred to Phase 4/5')
            if method == 'GET':
                if path.endswith('/audit'):
                    entries = [json.loads(r['data']) for r in db.execute(
                        'SELECT data FROM audit WHERE run_id=? AND incident_id=? ORDER BY seq', (sid, iid))]
                    return {'entries': entries}
                return incident
            if path == '/groups' or method == 'PATCH':
                raise APIError(501, 'NOT_IMPLEMENTED', 'Optional capability not implemented')
            data = decode(raw)
            if path == '/incidents':
                validate('CreateIncidentRequest', data)
                if day(data['discovery_date']) > timestamp(run['test_now'], 'test_now').date():
                    fail('discovery_date', 'Discovery date cannot be after test today')
                incident = {'incident_id': new_id('incident'), 'title': data['title'],
                            'discovery_date': data['discovery_date'], 'state': 'UnderAssessment',
                            'determination': None, 'required_form': None, 'due_date': None,
                            'flags': [], 'filings': [], 'evidence': [], 'group_id': None, 'version': 1}
                Store.save_incident(db, sid, incident)
                audit(db, sid, user, 'create_incident', incident['incident_id'], None, incident)
                return JSONResponse(incident, status_code=201)
            if path.endswith('/evidence/import'):
                # Validate source and items separately to provide precise indexed field errors.
                if data.get('source') not in {'ticketing', 'siem'}:
                    fail('source', 'source must be ticketing or siem')
                if not isinstance(data.get('items'), list) or not data['items']:
                    fail('items', 'items must contain at least one source item')
                source = data['source']
                normalized = []
                for n, item in enumerate(data['items']):
                    try:
                        validate('TicketingItem' if source == 'ticketing' else 'SiemItem', item)
                    except APIError as exc:
                        field = exc.body.get('field', 'body')
                        fail(f'items[{n}]' + ('' if field == 'body' else '.' + field), exc.body['message'])
                    is_ticket = source == 'ticketing'
                    observed = item['created_at' if is_ticket else 'detected_at']
                    timestamp(observed, f'items[{n}].' + ('created_at' if is_ticket else 'detected_at'))
                    normalized.append({'evidence_id': new_id('evidence'), 'incident_id': iid,
                        'source': source, 'source_ref': item['ticket_id' if is_ticket else 'alert_id'],
                        'summary': item['summary' if is_ticket else 'rule_name'], 'observed_at': observed,
                        'imported_by': user, 'imported_at': utcnow(), 'impact_categories': []})
                incident['evidence'].extend(normalized)
                Store.save_incident(db, sid, incident)
                audit(db, sid, user, 'import_evidence', iid, None,
                      {'source': source, 'evidence_ids': [e['evidence_id'] for e in normalized]})
                return JSONResponse({'evidence': normalized}, status_code=201)
            if path.endswith('/determination'):
                validate('DeterminationRequest', data)
                if 'voluntary_disclosure' in data:
                    raise APIError(501, 'NOT_IMPLEMENTED', 'REQ-18 is not implemented')
                if not (day(incident['discovery_date']) <= day(data['determination_date']) <=
                        timestamp(run['test_now'], 'test_now').date()):
                    fail('determination_date', 'Determination date must be between discovery and test today')
                evidence_ids = {e['evidence_id'] for e in incident['evidence']}
                if not set(data['evidence_refs']) <= evidence_ids:
                    fail('evidence_refs', 'Every evidence reference must belong to this incident')
                if incident['state'] != 'UnderAssessment':
                    raise APIError(409, 'INVALID_TRANSITION', 'Determinations require UnderAssessment')
                before = {k: copy.deepcopy(incident[k]) for k in (
                    'state', 'determination', 'required_form', 'due_date', 'flags', 'version')}
                incident['determination'] = {k: data[k] for k in (
                    'decision', 'determination_date', 'rationale', 'evidence_refs')}
                incident['determination'].update(recorded_by=user, recorded_at=utcnow())
                material = data['decision'] == 'Material'
                incident['state'] = 'DeterminedMaterial' if material else 'DeterminedNotMaterial'
                incident['required_form'] = ('8-K Item 1.05' if run['registrant_type'] == 'Domestic'
                                             else '6-K') if material else None
                incident['version'] += 1
                Store.save_incident(db, sid, incident)
                audit(db, sid, user, 'record_determination', iid, before,
                      {k: incident[k] for k in before})
                return incident
            if path.endswith('/transitions'):
                validate('TransitionRequest', data)
                if (incident['state'], data['to']) not in ALLOWED:
                    raise APIError(409, 'INVALID_TRANSITION', 'State pair is not allowed through transitions')
                before = {'state': incident['state'], 'version': incident['version']}
                incident['state'] = data['to']
                incident['version'] += 1
                Store.save_incident(db, sid, incident)
                audit(db, sid, user, 'transition', iid, before,
                      {'state': incident['state'], 'version': incident['version']})
                return incident
            raise APIError(404, 'NOT_FOUND', 'Unknown operation')

    for path, entry in ORIGINAL['paths'].items():
        if path.startswith('/test/'):
            continue
        methods = [m.upper() for m in entry if m in {'get', 'post', 'put', 'patch', 'delete'}]
        app.add_api_route(path, project, methods=methods, name=path)
    spec_path = __import__('pathlib').Path(__file__).resolve().parents[1] / 'contracts/system-openapi.json'
    app.openapi = lambda: json.loads(spec_path.read_text())
    return app
