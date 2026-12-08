"""Phase 5 project behavior. Test controls follow the class session interface."""
import copy
import json
import logging
import os
import re
import uuid
from datetime import datetime, time, timedelta, timezone

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException

from .businessdays import add_business_days, business_days_left
from .line_coverage import coverage, request_hits
from .llm import GEMINI_BASE_URL, UNAVAILABLE, DraftingUnavailable, draft_elements
from .store import Store
from .validation import ORIGINAL, APIError, day, decode, fail, timestamp, utcnow, validate

ALL = {'Responder', 'DisclosureApprover', 'Board'}
WRITERS = {'Responder', 'DisclosureApprover'}
APPROVER = {'DisclosureApprover'}
logger = logging.getLogger(__name__)
ALLOWED = {('DeterminedMaterial', 'DisclosureDelayed'), ('DisclosureDelayed', 'DeterminedMaterial'),
           ('DeterminedNotMaterial', 'Closed'), ('DisclosureRecorded', 'AmendmentPending'),
           ('DisclosureRecorded', 'Closed')}
# Filing moves these states to DisclosureRecorded; in them the required filing is still missing.
FILING_FROM = {'DeterminedMaterial', 'DisclosureDelayed', 'AmendmentPending'}
# A disclosure is still being prepared in these states, so drafting is allowed (REQ-15).
DRAFTABLE = FILING_FROM
OPTIONAL = ['REQ-04', 'REQ-05', 'REQ-09', 'REQ-17', 'REQ-18', 'REQ-20', 'REQ-21']


def flags(incident, run):
    """Contract Section 3.2.3: computed from the session clock on every read, never stored."""
    now = timestamp(run['test_now'], 'test_now')
    out = []
    if incident['state'] == 'UnderAssessment':
        start = datetime.combine(day(incident['discovery_date']), time(0), tzinfo=timezone.utc)
        if now > start + timedelta(days=run.get('at_risk_threshold_days', 7)):
            out.append('at_risk')
    if incident.get('due_date') and incident['state'] in FILING_FROM:
        today, due = now.date(), day(incident['due_date'])
        if today > due:
            out.append('overdue')
        elif business_days_left(today, due) <= 1:
            out.append('warning')
    return out


def present(incident, run):
    return {**incident, 'flags': flags(incident, run)}


def check_version(data, incident):
    # REQ-21: checked after body validation and before state rules, so a stale save
    # is reported as stale even when the newer version also changed the state.
    if data['version'] != incident['version']:
        raise APIError(409, 'STALE_VERSION', f"Incident is at version {incident['version']}, "
                       f"not {data['version']}; reload the incident and retry")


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


def find_draft(db, sid, draft_id):
    for row in db.execute('SELECT data FROM incidents WHERE run_id=?', (sid,)):
        incident = json.loads(row['data'])
        for draft in incident.get('drafts', []):
            if draft['draft_id'] == draft_id:
                return incident, draft
    raise APIError(404, 'NOT_FOUND', 'Draft not found in this test session')


def build_system(store, llm_client_factory=None):
    app = FastAPI(title='Tracer Phase 5 System')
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
                   'llm_base_url': settings.get('llm_base_url',
                                                os.environ.get('TRACER_LLM_BASE_URL', GEMINI_BASE_URL)),
                   'implemented_optional': list(OPTIONAL)}
            db.execute('INSERT INTO runs VALUES(?,?)', (sid, json.dumps(run)))
        return {'session_id': sid}

    @app.get('/test/report')
    async def report(request: Request):
        sid = request.query_params.get('session_id', '')
        if not sid.strip():
            fail('session_id', 'session_id query parameter is required')
        with store.transaction() as db:
            hits = Store.coverage_lines(db, sid, coverage.revision)
            if hits is None:
                raise APIError(404, 'NOT_FOUND', 'Unknown test session')
        return {'session_id': sid, 'coverage': {'code': coverage.measure(hits)}}

    @app.get('/test/report/{run_id}')
    async def snapshot(run_id: str):
        with store.transaction() as db:
            if not Store.run(db, run_id):
                raise APIError(404, 'NOT_FOUND', 'Unknown test session')
            data = Store.snapshot(db, run_id)
            data['incidents'] = [present(i, data['run']) for i in data['incidents']]
            return data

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
            return Store.update_run_settings(db, session_id, data)

    async def create_draft(request, iid):
        # The LLM call runs between two short transactions: holding the global write lock for
        # up to 60 s would stall every other session (REQ-20 keeps the rest of the system usable).
        with store.transaction() as db:
            sid, run, incident, user = identity(request, db, APPROVER, iid)
            if not incident['determination'] or incident['determination']['decision'] != 'Material':
                raise APIError(409, 'NOT_MATERIAL', 'Drafts are only prepared for material incidents')
            if incident['state'] not in DRAFTABLE:
                raise APIError(409, 'INVALID_TRANSITION', 'No disclosure is being prepared in this state')
        try:
            elements = await draft_elements(incident, incident['required_form'], run['llm_base_url'],
                                            llm_client_factory)
        except DraftingUnavailable as exc:
            raise APIError(503, 'DRAFTING_UNAVAILABLE', UNAVAILABLE) from exc
        draft = {'draft_id': new_id('draft'), 'incident_id': iid, 'form_type': incident['required_form'],
                 'elements': elements, 'advisory': True, 'status': 'Proposed',
                 'accepted_by': None, 'accepted_at': None}
        with store.transaction() as db:
            current = Store.incident(db, sid, iid)
            # Drafts are kept with their incident; they change neither its state nor its version.
            current.setdefault('drafts', []).append(draft)
            Store.save_incident(db, sid, current)
        return JSONResponse(draft, status_code=201)

    async def project(request: Request):
        raw = await request.body()
        path = local_path(request).rstrip('/')
        method = request.method
        iid = request.path_params.get('incident_id')
        forbidden = method in {'PUT', 'DELETE'} and (path.endswith('/audit') or
                     bool(re.fullmatch(r'/incidents/[^/]+', path)) or '/evidence/' in path)
        forbidden |= method == 'PATCH' and path.endswith('/audit')
        # Replace/delete is not a Responder or Board operation, so those roles get 403 before the
        # approver's 405 (contract role rule and error order; agreed with Team 7 after cross-testing).
        roles = ALL if method == 'GET' else APPROVER if (forbidden or path.endswith(
            ('/determination', '/transitions', '/filings', '/drafts', '/accept'))) else WRITERS
        if method == 'POST' and path.endswith('/drafts'):
            return await create_draft(request, iid)
        with store.transaction() as db:
            sid, run, incident, user = identity(request, db, roles, iid)
            if forbidden:
                raise APIError(405, 'METHOD_NOT_ALLOWED', 'Records cannot be replaced or hard-deleted')
            if method == 'GET':
                if path.endswith('/audit'):
                    entries = [json.loads(r['data']) for r in db.execute(
                        'SELECT data FROM audit WHERE run_id=? AND incident_id=? ORDER BY seq', (sid, iid))]
                    return {'entries': entries}
                return present(incident, run)
            if path.endswith('/accept'):
                owner, draft = find_draft(db, sid, request.path_params['draft_id'])
                if draft['status'] == 'Accepted':
                    raise APIError(409, 'CONFLICT', 'Draft was already accepted')
                before = {'draft_id': draft['draft_id'], 'status': draft['status']}
                draft.update(status='Accepted', accepted_by=user, accepted_at=utcnow())
                Store.save_incident(db, sid, owner)
                audit(db, sid, user, 'accept_draft', owner['incident_id'], before,
                      {k: draft[k] for k in ('draft_id', 'status', 'accepted_by', 'accepted_at')})
                return draft
            data = decode(raw)
            if method == 'PATCH':
                # REQ-05: impact-category tags; like imports, tagging does not bump the version.
                validate('TagRequest', data)
                eid = request.path_params['evidence_id']
                item = next((e for e in incident['evidence'] if e['evidence_id'] == eid), None)
                if item is None:
                    raise APIError(404, 'NOT_FOUND', 'Evidence not found on this incident')
                before = {'evidence_id': eid, 'impact_categories': item['impact_categories']}
                item['impact_categories'] = data['impact_categories']
                Store.save_incident(db, sid, incident)
                audit(db, sid, user, 'tag_evidence', iid, before,
                      {'evidence_id': eid, 'impact_categories': item['impact_categories']})
                return item
            if path == '/groups':
                # REQ-04: related UnderAssessment incidents share one materiality assessment.
                validate('GroupRequest', data)
                members = []
                for n, member_id in enumerate(data['incident_ids']):
                    member = Store.incident(db, sid, member_id)
                    if member is None:
                        raise APIError(404, 'NOT_FOUND', f'Incident incident_ids[{n}] not found in this session')
                    if member['state'] != 'UnderAssessment' or member['group_id']:
                        raise APIError(409, 'CONFLICT', 'Group members must be UnderAssessment and ungrouped')
                    members.append(member)
                group_id = new_id('group')
                for member in members:
                    before = {'group_id': None, 'version': member['version']}
                    member['group_id'] = group_id
                    member['version'] += 1
                    Store.save_incident(db, sid, member)
                    audit(db, sid, user, 'create_group', member['incident_id'], before,
                          {'group_id': group_id, 'version': member['version']})
                return JSONResponse({'group_id': group_id, 'incident_ids': data['incident_ids']}, status_code=201)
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
                return JSONResponse(present(incident, run), status_code=201)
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
                voluntary = data.get('voluntary_disclosure', False)
                if voluntary and data['decision'] != 'NotMaterial':
                    fail('voluntary_disclosure', 'Voluntary Item 8.01 disclosure applies only to NotMaterial')
                if not (day(incident['discovery_date']) <= day(data['determination_date']) <=
                        timestamp(run['test_now'], 'test_now').date()):
                    fail('determination_date', 'Determination date must be between discovery and test today')
                evidence_ids = {e['evidence_id'] for e in incident['evidence']}
                if not set(data['evidence_refs']) <= evidence_ids:
                    fail('evidence_refs', 'Every evidence reference must belong to this incident')
                check_version(data, incident)
                if incident['state'] != 'UnderAssessment':
                    raise APIError(409, 'INVALID_TRANSITION', 'Determinations require UnderAssessment')
                determination = {k: data[k] for k in (
                    'decision', 'determination_date', 'rationale', 'evidence_refs')}
                if 'voluntary_disclosure' in data:
                    determination['voluntary_disclosure'] = voluntary
                determination.update(recorded_by=user, recorded_at=utcnow())
                material = data['decision'] == 'Material'
                domestic = run['registrant_type'] == 'Domestic'
                # REQ-04: one determination covers every incident in the group.
                members = [incident] + ([m for m in (json.loads(r['data']) for r in db.execute(
                    'SELECT data FROM incidents WHERE run_id=?', (sid,)))
                    if m['group_id'] == incident['group_id'] and m['incident_id'] != iid]
                    if incident['group_id'] else [])
                for member in members:
                    before = {k: copy.deepcopy(member[k]) for k in (
                        'state', 'determination', 'required_form', 'due_date', 'flags', 'version')}
                    member['determination'] = dict(determination)
                    member['state'] = 'DeterminedMaterial' if material else 'DeterminedNotMaterial'
                    member['required_form'] = (('8-K Item 1.05' if domestic else '6-K') if material
                                               else '8-K Item 8.01' if voluntary else None)
                    # REQ-10/REQ-12: only domestic material incidents run the four-business-day clock.
                    member['due_date'] = (add_business_days(day(data['determination_date']), 4).isoformat()
                                          if material and domestic else None)
                    member['version'] += 1
                    Store.save_incident(db, sid, member)
                    audit(db, sid, user, 'record_determination', member['incident_id'], before,
                          {k: member[k] for k in before})
                return present(incident, run)
            if path.endswith('/transitions'):
                validate('TransitionRequest', data)
                check_version(data, incident)
                if (incident['state'], data['to']) not in ALLOWED:
                    raise APIError(409, 'INVALID_TRANSITION', 'State pair is not allowed through transitions')
                fields = ('state', 'required_form', 'due_date', 'version')
                before = {k: incident[k] for k in fields}
                extra = {}
                if data['to'] == 'AmendmentPending':
                    # REQ-14: previously unavailable Item 1.05(a) information is now available.
                    latest = incident['filings'][-1]
                    for field in ('info_available_date', 'elements'):
                        if field not in data:
                            fail(field, f'{field} is required when to is AmendmentPending')
                    if not (day(latest['filing_date']) <= day(data['info_available_date']) <=
                            timestamp(run['test_now'], 'test_now').date()):
                        fail('info_available_date', 'Date must be between the latest filing and test today')
                    if not set(data['elements']) <= set(latest['unavailable_elements']):
                        fail('elements', "Elements must be marked unavailable in the latest filing")
                    domestic = run['registrant_type'] == 'Domestic'
                    incident['required_form'] = '8-K/A' if domestic else '6-K'
                    incident['due_date'] = (add_business_days(day(data['info_available_date']), 4).isoformat()
                                            if domestic else None)
                    extra = {k: data[k] for k in ('info_available_date', 'elements')}
                incident['state'] = data['to']
                incident['version'] += 1
                Store.save_incident(db, sid, incident)
                # Audit before/after hold only the fields this action changed.
                changed = [k for k in fields if before[k] != incident[k]]
                audit(db, sid, user, 'transition', iid, {k: before[k] for k in changed},
                      {**{k: incident[k] for k in changed}, **extra})
                return present(incident, run)
            if path.endswith('/filings'):
                validate('FilingRequest', data)
                today = timestamp(run['test_now'], 'test_now').date()
                if day(data['filing_date']) > today:
                    fail('filing_date', 'Filing date cannot be after test today')
                check_version(data, incident)
                if incident['state'] not in FILING_FROM:
                    raise APIError(409, 'INVALID_TRANSITION', 'No filing is outstanding in this state')
                if data['form_type'] != incident['required_form']:
                    fail('form_type', f"form_type must be the required form {incident['required_form']}")
                if day(data['filing_date']) < day(incident['determination']['determination_date']):
                    fail('filing_date', 'Filing date cannot be before the determination date')
                home = data.get('home_disclosure_date')
                if data['form_type'] == '6-K':
                    # REQ-12: the FPI's home-country disclosure date replaces the 8-K clock.
                    if home is None:
                        fail('home_disclosure_date', 'home_disclosure_date is required for Form 6-K')
                    if day(home) > today:
                        fail('home_disclosure_date', 'Home disclosure date cannot be after test today')
                filing = {k: data[k] for k in ('form_type', 'filing_date', 'accession_number')}
                filing.update(unavailable_elements=data.get('unavailable_elements', []),
                              home_disclosure_date=home, recorded_by=user, recorded_at=utcnow())
                before = {'state': incident['state'], 'version': incident['version']}
                incident['filings'].append(filing)
                incident['state'] = 'DisclosureRecorded'
                incident['version'] += 1
                Store.save_incident(db, sid, incident)
                audit(db, sid, user, 'record_filing', iid, before,
                      {'state': incident['state'], 'version': incident['version'], 'filing': filing})
                return JSONResponse(present(incident, run), status_code=201)
            raise APIError(404, 'NOT_FOUND', 'Unknown operation')

    async def measured_project(request: Request):
        sid = request.headers.get('X-Test-Run')
        if not sid or not sid.strip():
            return await project(request)
        hits = set()
        token = request_hits.set(hits)
        try:
            return await project(request)
        finally:
            request_hits.reset(token)
            if hits:
                try:
                    store.merge_coverage(sid, coverage.revision, hits)
                except Exception:
                    # Measurement failures must not change a committed project response.
                    logger.exception('Could not persist System source-line coverage')

    for path, entry in ORIGINAL['paths'].items():
        if path.startswith('/test/'):
            continue
        methods = [m.upper() for m in entry if m in {'get', 'post', 'put', 'patch', 'delete'}]
        app.add_api_route(path, measured_project, methods=methods, name=path)
    spec_path = __import__('pathlib').Path(__file__).resolve().parents[1] / 'contracts/system-openapi.json'
    app.openapi = lambda: json.loads(spec_path.read_text())
    return app
