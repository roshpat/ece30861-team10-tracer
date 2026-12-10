"""Standardized tester: prepare, execute once, and retrieve immutable reports."""
import asyncio
import json
import logging
import os
import re
import time
import uuid
from urllib.parse import urlsplit

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException

from .suite import COMPONENTS, SYSTEM_ACS, Suite, TargetError, cases, model_coverage, outcome, plan
from .validation import APIError, decode, fail

logger = logging.getLogger(__name__)
DEFAULT_SETUP = {'test_now': '2026-10-05T15:00:00Z', 'registrant_type': 'Domestic'}
# While a run is in progress its stored report carries this key, so a later lookup can tell a run
# that the platform killed (Vercel ends a function at maxDuration, 300 s) from one still running.
STARTED_KEY = '_started_at'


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
        'code': {'covered': None, 'total': None, 'basis': 'Source lines; target measurement not yet retrieved'},
        'component': {'covered': 0, 'total': len(COMPONENTS), 'basis': 'Pod components: ' + ', '.join(COMPONENTS)},
        'system': {'covered': 0, 'total': len(SYSTEM_ACS),
                   'basis': 'Pod acceptance criteria AC-01 to AC-23; at least one planned check executed per AC; '
                            'fully skipped ACs not counted; AC-09/23 API portions only; AC-12 dashboard and '
                            'AC-16/17 reviewer judgment are outside the automated suite'},
    }}


def public_netloc(request):
    return request.headers.get('x-forwarded-host') or request.headers.get('host') or urlsplit(str(request.url)).netloc


def same_team(target, request):
    """True when the target is this team's own system (coverage.model is own-system only).

    TRACER_OWN_SYSTEM_URLS lists the team's system base URLs explicitly; otherwise a target on
    the host serving this tester is ours, since both services deploy together.
    """
    own = [u.strip().rstrip('/') for u in os.environ.get('TRACER_OWN_SYSTEM_URLS', '').split(',') if u.strip()]
    if own:
        return target.rstrip('/') in own
    return urlsplit(target).netloc.lower() == public_netloc(request).lower()


def stub_url(request):
    """Public base URL of this tester's LLM stub, derived from the /test/run request itself.

    request.base_url drops the mount prefix (/tester), so use the full request path; behind a
    proxy such as Vercel, the forwarded scheme is the one other teams' systems must call.
    """
    url = str(request.url).split('?', 1)[0]
    base = url[:url.rindex('/test/run')]
    scheme = request.headers.get('x-forwarded-proto')
    if scheme in {'http', 'https'}:
        base = scheme + base[base.index('://'):]
    return base + '/llm-stub'


def unreported(suite, ids):
    done = {r['test_id'] for r in suite.results}
    return [test_id for test_id in ids if test_id not in done]


def in_progress(report, started):
    return json.dumps({**report, STARTED_KEY: started})


def close_stale_run(report, sid, target, own):
    """Finish the stored report of a run whose process was killed: keep the checks it recorded and
    mark every other planned check as not executed. Returns the final report."""
    report = {k: v for k, v in report.items() if k != STARTED_KEY} if 'results' in report else empty_report(sid, target)
    done = {r['test_id'] for r in report['results']}
    report['results'] += [{'test_id': test_id, 'outcome': 'skip',
                           'message': 'Not executed: the tester run ended without finishing (platform time limit).'}
                          for test_id, _, _ in cases() if test_id not in done]
    if own:
        report['coverage']['model'] = model_coverage(report['results'])
    return report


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
    app = FastAPI(title='Tracer Phase 6 Tester')
    app.state.tasks = {}
    timeout = float(os.environ.get('TRACER_PROJECT_TIMEOUT_SECONDS', '10'))
    suite_limit = float(os.environ.get('TRACER_SUITE_TIMEOUT_SECONDS', '240'))
    # A run still marked running after this long cannot be alive: the suite stops at suite_limit and
    # the platform kills a function at its maxDuration (300 s on Vercel). LIM-03.
    stale_after = float(os.environ.get('TRACER_STALE_RUN_SECONDS', str(max(suite_limit, 300) + 30)))

    def client(target):
        if client_factory:
            return client_factory(target)
        return httpx.AsyncClient(base_url=target.rstrip('/') + '/', timeout=timeout, follow_redirects=False, trust_env=False)

    @app.post('/llm-stub/{mode}/chat/completions', include_in_schema=False)
    async def llm_stub(mode: str, request: Request):
        """OpenAI-compatible LLM stub for any team's system (AC-21 fault injection).

        error: answers HTTP 500 at once. silent: never answers within the 60 s drafting limit.
        cite: a well-formed draft citing the first evidence ID in the prompt, for offline checks.
        """
        if mode == 'error':
            return JSONResponse({'error': {'message': 'Injected LLM failure'}}, status_code=500)
        if mode == 'silent':
            await asyncio.sleep(float(os.environ.get('TRACER_STUB_SILENCE_SECONDS', '75')))
            return JSONResponse({'error': {'message': 'Stub stayed silent'}}, status_code=504)
        if mode == 'cite':
            body = await request.json()
            prompt = ' '.join(str(m.get('content', '')) for m in body.get('messages', []) if isinstance(m, dict))
            found = re.search(r'"evidence_id"\s*:\s*"([^"]+)"', prompt)
            ref = found.group(1) if found else 'unknown'
            text = {name: {'text': f'Synthetic {name} statement supported by the cited evidence.', 'citations': [ref]}
                    for name in ('nature', 'scope', 'timing', 'impact')}
            return {'choices': [{'message': {'role': 'assistant', 'content': json.dumps(text)}}]}
        return JSONResponse({'error': {'message': 'Unknown stub mode'}}, status_code=404)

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
        except httpx.RequestError as exc:
            raise APIError(500, 'COMMUNICATION', 'Could not communicate with system setup',
                           source='communication') from exc
        try:
            body = response.json()
        except ValueError:
            body = None
        if response.status_code >= 400:
            # Forward the system's own status, message and source; fill in only what it left out.
            body = body if isinstance(body, dict) else {}
            message = body.get('message') if isinstance(body.get('message'), str) and body['message'].strip() else                 f'System setup failed with HTTP {response.status_code}'
            source = body.get('source') if body.get('source') in {'system', 'tester', 'communication', 'unknown'}                 else 'system'
            return JSONResponse({'message': message, 'source': source}, status_code=response.status_code)
        if body is None:
            raise APIError(500, 'SETUP_FAILED', 'System setup returned invalid JSON', source='system')
        if response.status_code != 201:
            raise APIError(500, 'SETUP_FAILED', 'System setup returned an unexpected response', source='system')
        if not isinstance(body, dict) or body.get('session_id') != sid:
            raise APIError(500, 'SETUP_FAILED', 'System setup did not return the supplied session ID', source='system')
        with store.transaction() as db:
            db.execute('INSERT INTO tester_sessions VALUES(?,?,?,NULL)', (sid, target, 'ready'))
        return {'session_id': sid}

    async def isolated_silent_check(c, sid, stub_base):
        """Run AC-21's silent-LLM check (a ~60 s wait by design) in its own target session.

        Started before the other cases, it overlaps them instead of adding a minute to every
        /test/run. A separate session keeps its LLM setting and snapshots apart from the main one.
        Returns the side suite and the exception, if any, that ended it outside a check.
        """
        side = suite_factory(c, f'{sid}-ac21')
        side.stub_base = stub_base
        try:
            response = await c.post('test/setup', json={'session_id': side.sid, 'setup': DEFAULT_SETUP})
            if response.status_code != 201:
                raise TargetError(f'AC-21 session setup returned HTTP {response.status_code}')
            await side.ac21_silent()
        except Exception as exc:  # Mapped (or re-raised) when the main run reaches AC-21.
            return side, exc
        return side, None

    async def run_case(suite, method, silent_task):
        if method != 'ac21' or silent_task is None:
            await getattr(suite, method)()
            return
        try:
            await suite.ac21(include_silent=False)
        finally:
            side, side_exc = await silent_task
            for result in side.results:
                if unreported(suite, [result['test_id']]):
                    suite.record(result['test_id'], {k: v for k, v in result.items() if k != 'test_id'})
            suite.components |= side.components
        if side_exc is not None:
            raise side_exc

    async def execute(sid, target, stub_base=None, own=False, started=None):
        report = empty_report(sid, target)
        started = time.time() if started is None else started
        aborted = False
        suite = None
        silent_task = None
        current_ids = []
        try:
            async with client(target) as c:
                suite = suite_factory(c, sid)
                suite.stub_base = stub_base
                report['results'] = suite.results  # Checks record into the report as they finish.
                suite.components.add('session_control')  # Target preparation already succeeded.
                if type(suite).ac21 is Suite.ac21:  # A suite that replaces AC-21 (in tests) runs it as written.
                    silent_task = asyncio.create_task(isolated_silent_check(c, sid, stub_base))
                for method, acs, ids in plan():
                    current_ids = ids
                    suite.acs.update(acs)
                    try:
                        await run_case(suite, method, silent_task)
                    except Exception as exc:
                        # Raised outside any check (shared setup, or a whole-case skip): it decides
                        # every check of this case that has not reported yet.
                        result = outcome(exc)
                        if result is None:
                            raise
                        for test_id in unreported(suite, ids):
                            suite.record(test_id, result)
                    for test_id in unreported(suite, ids):
                        suite.record(test_id, {'outcome': 'error', 'source': 'tester',
                                               'message': 'Planned check was not executed by the suite.'})
                    for ac in acs:
                        # An AC counts only if one of its own checks (T-AC16-..., say) executed; checks of
                        # the same case that test something else do not evaluate it.
                        tag = 'T-' + ac.replace('-', '')
                        evaluating = [r for r in suite.results if r['test_id'] in ids and r['test_id'].startswith(tag)]
                        if all(r['outcome'] == 'skip' for r in (evaluating or
                               [r for r in suite.results if r['test_id'] in ids])):
                            suite.acs.discard(ac)
                    report['coverage']['component']['covered'] = len(suite.components)
                    report['coverage']['system']['covered'] = len(suite.acs)
                    with store.transaction() as db:
                        db.execute('UPDATE tester_sessions SET report=? WHERE id=?', (in_progress(report, started), sid))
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
            pending = unreported(suite, current_ids) if suite else current_ids
            if pending:
                report['results'].append({'test_id': pending[0], 'outcome': 'error', 'source': 'tester',
                                          'message': 'Tester aborted while evaluating this check.'})
            logger.exception('Suite aborted for session %s', sid)
        finally:
            if silent_task is not None and not silent_task.done():
                silent_task.cancel()
            if suite is not None:
                report['coverage']['component']['covered'] = len(suite.components)
                report['coverage']['system']['covered'] = len(suite.acs)
            completed = {r['test_id'] for r in report['results']}
            for test_id, _, _ in cases():
                if test_id not in completed:
                    report['results'].append({'test_id': test_id, 'outcome': 'skip', 'message': 'Not executed after tester abort.'})
            if own:
                # Phase 5: model coverage appears only when the tester checks its own team's system.
                report['coverage']['model'] = model_coverage(report['results'])
            with store.transaction() as db:
                # Only a run still marked running is finalized here; a lookup may already have closed it.
                db.execute("UPDATE tester_sessions SET status=?,report=? WHERE id=? AND status='running'",
                           ('aborted' if aborted else 'complete', json.dumps(report), sid))
        return aborted, report

    async def bounded_execute(sid, target, stub_base=None, own=False, started=None):
        # wait_for cancels the execution task; execute catches cancellation and persists its report.
        return await asyncio.wait_for(execute(sid, target, stub_base, own, started), timeout=suite_limit)

    @app.post('/test/run')
    async def run(request: Request):
        sid = validate_sid(decode(await request.body()))
        with store.transaction() as db:
            session = get_session(db, sid)
            if session['status'] != 'ready':
                raise APIError(409, 'CONFLICT', 'This session has already started its one suite', source='tester')
            started = time.time()
            target = session['target']
            db.execute("UPDATE tester_sessions SET status='running',report=? WHERE id=?",
                       (in_progress(empty_report(sid, target), started), sid))
        # The target's failure tests call back into this tester's LLM stub (AC-21).
        task = asyncio.create_task(bounded_execute(sid, target, stub_url(request), same_team(target, request),
                                                   started))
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
            if session['status'] == 'running' and session['report']:
                stored = json.loads(session['report'])
                started = stored.get(STARTED_KEY)
                if isinstance(started, (int, float)) and time.time() - started > stale_after:
                    final = close_stale_run(stored, sid, session['target'], same_team(session['target'], request))
                    db.execute("UPDATE tester_sessions SET status='aborted',report=? WHERE id=? AND status='running'",
                               (json.dumps(final), sid))
                    logger.warning('Closed tester session %s left running for %.0f s', sid, time.time() - started)
                    return final
            if session['status'] not in {'complete', 'aborted'}:
                raise APIError(409, 'CONFLICT', 'Suite has not ended; retry report lookup later', source='tester')
            return json.loads(session['report'])

    spec_path = __import__('pathlib').Path(__file__).resolve().parents[1] / 'contracts/tester-openapi.json'
    app.openapi = lambda: json.loads(spec_path.read_text())
    return app

