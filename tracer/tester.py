"""Standardized tester: prepare, execute once, and retrieve immutable reports."""
import asyncio
import json
import logging
import os
import uuid
from urllib.parse import urlsplit

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException

from .suite import COMPONENTS, SYSTEM_ACS, SkipTest, Suite, TargetError, cases
from .system import COVERAGE
from .validation import APIError, decode, fail

logger = logging.getLogger(__name__)
DEFAULT_SETUP = {'test_now': '2026-10-05T15:00:00Z', 'registrant_type': 'Domestic'}


def target_url(value):
    if not isinstance(value, str):
        fail('target_url', 'target_url must be an HTTP(S) system base URL')
    try:
        u = urlsplit(value)
        if u.scheme not in {'http', 'https'} or not u.hostname or u.username or u.password or u.query or u.fragment:
            raise ValueError
        if u.path.rstrip('/').endswith('/test'):
            raise ValueError
        if u.port is not None and not 1 <= u.port <= 65535:
            raise ValueError
    except ValueError:
        fail('target_url', 'Use an HTTP(S) system base URL without credentials, query, fragment, or /test suffix')
    value = value.rstrip('/')
    approved = [v.rstrip('/') for v in os.environ.get('TRACER_APPROVED_TARGETS', '').split(',') if v.strip()]
    if approved and value not in approved:
        fail('target_url', 'Target URL is not in TRACER_APPROVED_TARGETS')
    return value


def get_session(db, sid):
    row = db.execute('SELECT * FROM tester_sessions WHERE id=?', (sid,)).fetchone()
    if row is None:
        raise APIError(404, 'NOT_FOUND', 'Unknown tester session', source='tester')
    return row


def validate_sid(data):
    sid = data.get('session_id')
    if not isinstance(sid, str) or not sid.strip():
        fail('session_id', 'A nonempty session_id is required')
    return sid


def empty_report(sid, target):
    return {'session_id': sid, 'target_url': target, 'results': [], 'coverage': {
        'code': dict(COVERAGE),
        'component': {'covered': 0, 'total': len(COMPONENTS), 'basis': 'Phase 4 pod components: ' + ', '.join(COMPONENTS)},
        'system': {'covered': 0, 'total': len(SYSTEM_ACS),
                   'basis': 'Phase 3-4 API acceptance criteria; at least one planned check attempted per AC; skipped '
                            'optional ACs not counted; AC-09/23 API portions only; AC-12 dashboard is a demonstration'},
    }}


def validate_code_coverage(value):
    if not isinstance(value, dict) or not {'covered', 'total', 'basis'} <= value.keys() or not isinstance(value.get('basis'), str) or not value['basis'].strip():
        raise TargetError('System coverage requires a nonempty basis')
    covered, total = value.get('covered'), value.get('total')
    if covered is None and total is None:
        return value
    if type(covered) is not int or type(total) is not int or not 0 <= covered <= total:
        raise TargetError('System coverage counts must be null/null or nonnegative integers with covered <= total')
    return value


def build_tester(store, client_factory=None, suite_factory=Suite):
    app = FastAPI(title='Tracer Phase 4 Tester')
    app.state.tasks = {}
    timeout = float(os.environ.get('TRACER_PROJECT_TIMEOUT_SECONDS', '10'))
    suite_limit = float(os.environ.get('TRACER_SUITE_TIMEOUT_SECONDS', '120'))

    def client(target):
        if client_factory:
            return client_factory(target)
        return httpx.AsyncClient(base_url=target.rstrip('/') + '/', timeout=timeout, follow_redirects=False, trust_env=False)

    @app.exception_handler(APIError)
    async def api_error(request, exc):
        return JSONResponse({'message': exc.body['message'], 'source': exc.body.get('source', 'tester')},
                            status_code=exc.status)

    @app.exception_handler(HTTPException)
    async def http_error(request, exc):
        return JSONResponse({'message': str(exc.detail), 'source': 'tester'}, status_code=exc.status_code)

    @app.exception_handler(Exception)
    async def internal_error(request, exc):
        logger.error('Tester service failure', exc_info=exc)
        return JSONResponse({'message': 'Tester operation failed', 'source': 'tester'}, status_code=500)

    @app.post('/test/setup', status_code=201)
    async def setup(request: Request):
        data = decode(await request.body())
        target = target_url(data.get('target_url'))
        sid = uuid.uuid4().hex
        try:
            async with client(target) as c:
                response = await c.post('test/setup', json={'session_id': sid, 'setup': DEFAULT_SETUP})
        except httpx.RequestError:
            raise APIError(500, 'COMMUNICATION', 'Could not communicate with system setup', source='communication')
        try:
            body = response.json()
        except ValueError:
            raise APIError(500, 'SETUP_FAILED', 'System setup returned invalid JSON', source='system')
        if response.status_code != 201:
            if isinstance(body, dict) and body.get('message') and body.get('source') in {
                    'system', 'tester', 'communication', 'unknown'} and response.status_code >= 400:
                return JSONResponse(body, status_code=response.status_code)
            raise APIError(500, 'SETUP_FAILED', 'System setup returned an unexpected response', source='system')
        if not isinstance(body, dict) or body.get('session_id') != sid:
            raise APIError(500, 'SETUP_FAILED', 'System setup did not return the supplied session ID', source='system')
        with store.transaction() as db:
            db.execute('INSERT INTO tester_sessions VALUES(?,?,?,NULL)', (sid, target, 'ready'))
        return {'session_id': sid}

    async def execute(sid, target):
        report = empty_report(sid, target)
        aborted = False
        suite = None
        current_test = None
        try:
            async with client(target) as c:
                suite = suite_factory(c, sid)
                suite.components.add('session_control')  # Target preparation already succeeded.
                for test_id, method, acs in cases():
                    current_test = test_id
                    suite.acs.update(acs)
                    try:
                        await getattr(suite, method)()
                        result = {'test_id': test_id, 'outcome': 'pass', 'message': 'All expected checks passed.'}
                    except SkipTest as exc:
                        suite.acs.difference_update(acs)
                        result = {'test_id': test_id, 'outcome': 'skip', 'message': str(exc)}
                    except AssertionError as exc:
                        result = {'test_id': test_id, 'outcome': 'fail', 'message': str(exc) or 'Assertion did not match.'}
                    except APIError as exc:
                        result = {'test_id': test_id, 'outcome': 'fail',
                                  'message': 'Response schema mismatch: ' + exc.body['message']}
                    except TargetError as exc:
                        result = {'test_id': test_id, 'outcome': 'error', 'source': exc.source, 'message': str(exc)}
                    except httpx.RequestError as exc:
                        result = {'test_id': test_id, 'outcome': 'error', 'source': 'communication',
                                  'message': type(exc).__name__ + ': no target response was available.'}
                    except Exception as exc:
                        report['results'].append({'test_id': test_id, 'outcome': 'error', 'source': 'tester',
                                                  'message': 'Tester aborted: ' + type(exc).__name__})
                        raise
                    report['results'].append(result)
                    report['coverage']['component']['covered'] = len(suite.components)
                    report['coverage']['system']['covered'] = len(suite.acs)
                    with store.transaction() as db:
                        db.execute('UPDATE tester_sessions SET report=? WHERE id=?', (json.dumps(report), sid))
                try:
                    response = await c.get('test/report', params={'session_id': sid})
                    if response.status_code != 200:
                        raise TargetError('Coverage report returned HTTP ' + str(response.status_code))
                    body = response.json()
                    if body.get('session_id') != sid:
                        raise TargetError('Coverage report returned a different session ID')
                    report['coverage']['code'] = validate_code_coverage(body['coverage']['code'])
                except (httpx.RequestError, TargetError, ValueError, KeyError, TypeError, AttributeError) as exc:
                    report['coverage']['code'] = {'covered': None, 'total': None,
                        'basis': 'Source lines; system coverage retrieval unavailable: ' + type(exc).__name__}
        except (Exception, asyncio.CancelledError):
            aborted = True
            if current_test and not any(r['test_id'] == current_test for r in report['results']):
                report['results'].append({'test_id': current_test, 'outcome': 'error', 'source': 'tester',
                                          'message': 'Tester aborted while evaluating this test.'})
            logger.exception('Suite aborted for session %s', sid)
        finally:
            if suite is not None:
                report['coverage']['component']['covered'] = len(suite.components)
                report['coverage']['system']['covered'] = len(suite.acs)
            completed = {r['test_id'] for r in report['results']}
            for test_id, _, _ in cases():
                if test_id not in completed:
                    report['results'].append({'test_id': test_id, 'outcome': 'skip', 'message': 'Not executed after tester abort.'})
            with store.transaction() as db:
                db.execute('UPDATE tester_sessions SET status=?,report=? WHERE id=?',
                           ('aborted' if aborted else 'complete', json.dumps(report), sid))
        return aborted, report

    async def bounded_execute(sid, target):
        # wait_for cancels the execution task; execute catches cancellation and persists its report.
        return await asyncio.wait_for(execute(sid, target), timeout=suite_limit)

    @app.post('/test/run')
    async def run(request: Request):
        sid = validate_sid(decode(await request.body()))
        with store.transaction() as db:
            session = get_session(db, sid)
            if session['status'] != 'ready':
                raise APIError(409, 'CONFLICT', 'This session has already started its one suite', source='tester')
            db.execute("UPDATE tester_sessions SET status='running' WHERE id=?", (sid,))
            target = session['target']
        task = asyncio.create_task(bounded_execute(sid, target))
        app.state.tasks[sid] = task
        task.add_done_callback(lambda _: app.state.tasks.pop(sid, None))
        aborted, report = await asyncio.shield(task)
        if aborted:
            return JSONResponse({'message': 'Tester aborted; retrieve the stored report', 'source': 'tester'}, status_code=500)
        return report

    @app.get('/test/report')
    async def report(request: Request):
        sid = validate_sid({'session_id': request.query_params.get('session_id')})
        with store.transaction() as db:
            session = get_session(db, sid)
            if session['status'] not in {'complete', 'aborted'}:
                raise APIError(409, 'CONFLICT', 'Suite has not ended; retry report lookup later', source='tester')
            return json.loads(session['report'])

    spec_path = __import__('pathlib').Path(__file__).resolve().parents[1] / 'contracts/tester-openapi.json'
    app.openapi = lambda: json.loads(spec_path.read_text())
    return app
