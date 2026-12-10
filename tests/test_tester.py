import asyncio
import json
import re
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
from conftest import in_app
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator, FormatChecker

from tracer.app import create_app
from tracer.suite import COMPONENTS, DESIGN_REQUIREMENTS, SYSTEM_ACS, Suite, cases
from tracer.validation import ROOT


def validate_report(body):
    spec = json.loads((ROOT / 'contracts/tester-openapi.json').read_text())
    Draft202012Validator({**spec, '$ref':'#/components/schemas/SuiteReport'}, format_checker=FormatChecker()).validate(body)
    ids = [r['test_id'] for r in body['results']]
    assert len(ids) == len(set(ids)) == len(cases())
    for c in body['coverage'].values():
        assert c['basis']
        assert (c['covered'] is None and c['total'] is None) or 0 <= c['covered'] <= c['total']


def test_full_black_box_suite_and_report_lifecycle(client):
    response = client.post('/tester/test/setup', json={'target_url':'http://testserver/system'})
    assert response.status_code == 201
    sid = response.json()['session_id']
    assert client.get('/tester/test/report', params={'session_id':sid}).status_code == 409
    response = client.post('/tester/test/run', json={'session_id':sid})
    assert response.status_code == 200, response.text
    report = response.json()
    validate_report(report)
    system_code = client.get('/system/test/report', params={'session_id':sid}).json()['coverage']['code']
    assert 0 < system_code['covered'] <= system_code['total']
    assert report['coverage']['code'] == system_code
    # Our system builds every nice-to-have, so the "answers 501 when not built" checks skip.
    assert all(r['outcome'] == ('skip' if r['test_id'].startswith('T-OPTIONAL-') else 'pass')
               for r in report['results']), [r for r in report['results'] if r['outcome'] != 'pass']
    assert report['coverage']['component']['covered'] == len(COMPONENTS)
    # Same host for tester and target: an own-system run, so model coverage is reported in full.
    assert report['coverage']['model']['covered'] == report['coverage']['model']['total'] == len(DESIGN_REQUIREMENTS)
    assert 'docs/model-coverage.md' in report['coverage']['model']['basis']
    assert report['coverage']['system']['covered'] == len(SYSTEM_ACS)
    assert client.get('/tester/test/report', params={'session_id':sid}).json() == report
    assert client.post('/tester/test/run', json={'session_id':sid}).status_code == 409
    assert client.get('/tester/test/report', params={'session_id':sid}).json() == report


@pytest.mark.parametrize('payload', [{}, {'target_url':'not-a-url'}, {'target_url':'https://user:pass@example.edu/system'},
    {'target_url':'https://example.edu/system?key=value'}, {'target_url':'ftp://example.edu/system'},
    {'target_url':'https://example.edu/system/test'}])
def test_invalid_target_no_tester_session(client, payload):
    response = client.post('/tester/test/setup', json=payload)
    assert response.status_code == 400 and response.json()['source'] == 'tester'


def test_unknown_session_and_invalid_run_do_not_consume_session(client):
    assert client.post('/tester/test/run', json={'session_id':'unknown'}).status_code == 404
    assert client.get('/tester/test/report?session_id=unknown').status_code == 404
    assert client.post('/tester/test/run', json={}).status_code == 400
    assert client.get('/tester/test/report').status_code == 400


class OffsetUtcWithoutSettings(httpx.AsyncBaseTransport):
    """A conforming target that writes UTC as +00:00 and does not build the optional settings PATCH."""
    def __init__(self, app):
        self.inner = httpx.ASGITransport(app=app)

    async def handle_async_request(self, request):
        if request.method == 'PATCH' and '/test/sessions/' in request.url.path:
            return httpx.Response(501, json={'message': 'Settings are not implemented', 'source': 'system'})
        response = await self.inner.handle_async_request(request)
        text = re.sub(r'(T\d{2}:\d{2}:\d{2}(?:\.\d+)?)Z"', r'\1+00:00"', (await response.aread()).decode())
        return httpx.Response(response.status_code, headers={'content-type': response.headers['content-type']},
                              content=text.encode())


def test_suite_passes_target_with_offset_utc_and_no_settings_patch(tmp_path):
    box = {}
    def factory(target):
        return httpx.AsyncClient(transport=OffsetUtcWithoutSettings(box['app']),
                                 base_url=target.rstrip('/') + '/', timeout=10)
    box['app'] = create_app(tmp_path / 'offset.sqlite3', client_factory=factory, llm_client_factory=in_app(box))
    with TestClient(box['app']) as c:
        sid = c.post('/tester/test/setup', json={'target_url':'http://testserver/system'}).json()['session_id']
        report = c.post('/tester/test/run', json={'session_id':sid}).json()
    validate_report(report)
    # Without the settings extension, clock-dependent cases and AC-21's LLM redirection skip whole.
    clocked = ('T-AC10-', 'T-AC11-', 'T-AC12-', 'T-AC13-', 'T-AC15-')
    skipped = clocked + ('T-AC21-', 'T-OPTIONAL-')
    assert all(r['outcome'] == ('skip' if r['test_id'].startswith(skipped) else 'pass') for r in report['results']),         [r for r in report['results'] if r['outcome'] != 'pass']
    assert all('clock control' in r['message'] for r in report['results'] if r['test_id'].startswith(clocked))
    assert all('llm_base_url' in r['message'] for r in report['results'] if r['test_id'].startswith('T-AC21-'))
    assert report['coverage']['system']['covered'] == len(SYSTEM_ACS) - len(clocked) - 1
    # Design requirements whose every check skipped (clock and AC-21) are not covered.
    assert report['coverage']['model']['covered'] == len(DESIGN_REQUIREMENTS) - 6


def mock_app(tmp_path, handler, suite_factory=Suite):
    def factory(target):
        return httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url=target.rstrip('/') + '/')
    return create_app(tmp_path / 'mock.sqlite3', client_factory=factory, suite_factory=suite_factory)


@pytest.mark.parametrize('status,body', [(500,{'message':'Database unavailable','source':'system'}),
    (409,{'message':'Already exists','source':'system'}), (400,{'message':'Bad setup','source':'system'})])
def test_setup_forwards_system_errors_and_never_creates_ready_session(tmp_path, status, body):
    app = mock_app(tmp_path, lambda r: httpx.Response(status, json=body))
    with TestClient(app) as client:
        response = client.post('/tester/test/setup', json={'target_url':'https://team-b.example.edu/system'})
        assert response.status_code == status and response.json() == body
    with app.state.store.transaction() as db:
        assert db.execute('SELECT COUNT(*) FROM tester_sessions').fetchone()[0] == 0


def test_setup_communication_error(tmp_path):
    def handler(r):
        raise httpx.ConnectError('Offline', request=r)
    app = mock_app(tmp_path, handler)
    with TestClient(app) as c:
        response = c.post('/tester/test/setup', json={'target_url':'https://team-b.example.edu/system'})
        assert response.status_code == 500 and response.json()['source'] == 'communication'


def test_setup_wrong_returned_id(tmp_path):
    app = mock_app(tmp_path, lambda r: httpx.Response(201, json={'session_id':'wrong'}))
    with TestClient(app) as c:
        response = c.post('/tester/test/setup', json={'target_url':'https://team-b.example.edu/system'})
        assert response.status_code == 500 and response.json()['source'] == 'system'


class FastSuite(Suite):
    async def ac01(self):
        raise AssertionError('Expected a unique ID; received a duplicate')
    async def ac02(self):
        raise httpx.ReadTimeout('Offline')
    async def ac03(self):
        from tracer.suite import TargetError
        raise TargetError('Target failed internally')
    async def noop(self):
        pass
    ac06 = ac07 = ac08 = ac09 = ac20 = ac23 = controls = roles_and_headers = transitions_validation = optional = noop
    ac10 = ac11 = ac12 = ac13 = ac14 = ac15 = ac22 = drafting = ac21 = ac19 = ac05 = ac04 = noop


def happy_setup(r):
    if r.url.path.endswith('/test/setup'):
        return httpx.Response(201, json={'session_id':json.loads(r.content)['session_id']})
    return httpx.Response(200, json={'session_id':r.url.params['session_id'], 'coverage':{
        'code':{'covered':2,'total':5,'basis':'Measured target source lines'}}})


def test_failed_and_errored_cases_return_200_and_measured_code_coverage(tmp_path):
    app = mock_app(tmp_path, happy_setup, FastSuite)
    with TestClient(app) as c:
        sid = c.post('/tester/test/setup', json={'target_url':'https://team-b.example.edu/system'}).json()['session_id']
        response = c.post('/tester/test/run', json={'session_id':sid})
        assert response.status_code == 200
        report = response.json()
        validate_report(report)
        assert [r['outcome'] for r in report['results'][:3]] == ['fail','error','error']
        assert report['results'][1]['source'] == 'communication'
        assert report['results'][2]['source'] == 'system'
        assert report['coverage']['code']['covered'] == 2
        assert 'model' not in report['coverage']  # Cross-team report: model coverage is omitted.
        assert report['coverage']['system']['covered'] == len(SYSTEM_ACS)  # Coverage is independent of pass/fail.


class AbortSuite(FastSuite):
    async def ac01(self):
        raise RuntimeError('Injected tester failure')


def test_abort_preserves_report_and_consumes_session(tmp_path):
    app = mock_app(tmp_path, happy_setup, AbortSuite)
    with TestClient(app) as c:
        sid = c.post('/tester/test/setup', json={'target_url':'https://team-b.example.edu/system'}).json()['session_id']
        response = c.post('/tester/test/run', json={'session_id':sid})
        assert response.status_code == 500 and response.json()['source'] == 'tester'
        report = c.get('/tester/test/report?session_id=' + sid).json()
        validate_report(report)
        assert report['results'][0]['outcome'] == 'error' and report['results'][0]['source'] == 'tester'
        assert all(r['outcome'] == 'skip' for r in report['results'][1:])
        assert c.post('/tester/test/run', json={'session_id':sid}).status_code == 409


class SlowSuite(FastSuite):
    async def ac01(self):
        await asyncio.sleep(0.1)


def test_registered_suite_timeout_preserves_report(tmp_path, monkeypatch):
    monkeypatch.setenv('TRACER_SUITE_TIMEOUT_SECONDS','0.02')
    app = mock_app(tmp_path, happy_setup, SlowSuite)
    with TestClient(app) as c:
        sid = c.post('/tester/test/setup', json={'target_url':'https://team-b.example.edu/system'}).json()['session_id']
        response = c.post('/tester/test/run', json={'session_id':sid})
        assert response.status_code == 500
        report = c.get('/tester/test/report?session_id=' + sid).json()
        validate_report(report)
        assert report['results'][0]['outcome'] == 'error'
        assert report['results'][0]['source'] == 'tester'


def test_simultaneous_tester_run_only_executes_once(tmp_path):
    app = mock_app(tmp_path, happy_setup, SlowSuite)
    with TestClient(app) as c:
        sid = c.post('/tester/test/setup', json={'target_url':'https://team-b.example.edu/system'}).json()['session_id']
        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(pool.map(lambda _: c.post('/tester/test/run', json={'session_id':sid}), range(2)))
        assert sorted(r.status_code for r in responses) == [200,409]
        assert c.get('/tester/test/report?session_id=' + sid).status_code == 200


class PartialSuite(FastSuite):
    async def ac03(self):
        async with self.check('T-AC03-ticketing'):
            raise AssertionError('First check fails')
        async with self.check('T-AC03-siem'):
            pass
        async with self.check('T-AC03-distinct-ids'):
            pass


def test_failed_check_does_not_hide_later_checks(tmp_path):
    app = mock_app(tmp_path, happy_setup, PartialSuite)
    with TestClient(app) as c:
        sid = c.post('/tester/test/setup', json={'target_url':'https://team-b.example.edu/system'}).json()['session_id']
        report = c.post('/tester/test/run', json={'session_id':sid}).json()
    validate_report(report)
    outcomes = {r['test_id']: r for r in report['results']}
    assert [outcomes[t]['outcome'] for t in ('T-AC03-ticketing', 'T-AC03-siem', 'T-AC03-distinct-ids')] == ['fail', 'pass', 'pass']
    assert outcomes['T-AC03-ticketing']['message'] == 'First check fails'
    # A case that records nothing reports each planned check as a tester error, never a silent pass.
    assert all(r['outcome'] == 'error' and r['source'] == 'tester' for t, r in outcomes.items() if t.startswith('T-AC06-'))


@pytest.mark.parametrize('status,body,expected', [
    (503, {'message': 'Database warming up'}, {'message': 'Database warming up', 'source': 'system'}),
    (409, {'error': 'CONFLICT'}, {'message': 'System setup failed with HTTP 409', 'source': 'system'}),
    (500, None, {'message': 'System setup failed with HTTP 500', 'source': 'system'})])
def test_setup_keeps_system_status_when_error_body_is_incomplete(tmp_path, status, body, expected):
    def handler(request):
        return httpx.Response(status, json=body) if body is not None else httpx.Response(status, text='oops')
    app = mock_app(tmp_path, handler)
    with TestClient(app) as client:
        response = client.post('/tester/test/setup', json={'target_url': 'https://team-b.example.edu/system'})
        assert response.status_code == status and response.json() == expected
    with app.state.store.transaction() as db:
        assert db.execute('SELECT COUNT(*) FROM tester_sessions').fetchone()[0] == 0


class Req:
    def __init__(self, host):
        self.headers = {'host': host}
        self.url = f'http://{host}/tester/test/run'


def test_same_team_detection(monkeypatch):
    from tracer.tester import same_team
    monkeypatch.delenv('TRACER_OWN_SYSTEM_URLS', raising=False)
    assert same_team('https://tracer-team10.vercel.app/system', Req('tracer-team10.vercel.app'))
    assert not same_team('https://ece30861-f26-team7-tracer.vercel.app/system', Req('tracer-team10.vercel.app'))
    monkeypatch.setenv('TRACER_OWN_SYSTEM_URLS', 'https://tracer-team10.vercel.app/system')
    assert same_team('https://tracer-team10.vercel.app/system/', Req('localhost:8000'))
    assert not same_team('http://localhost:8000/system', Req('localhost:8000'))


def test_model_mapping_document_matches_suite():
    from tracer.suite import model_coverage
    doc = (ROOT / 'docs/model-coverage.md').read_text()
    ids = [test_id for test_id, _, _ in cases()]
    for rid, model, text, prefixes in DESIGN_REQUIREMENTS:
        assert f'| {rid} | {model} | {text} |' in doc, f'{rid} missing or stale; run scripts/build_contracts.py'
        assert any(t.startswith(tuple(prefixes)) for t in ids), f'{rid} maps to no planned check'
    assert f'Total design requirements: {len(DESIGN_REQUIREMENTS)}.' in doc
    none_run = model_coverage([{'test_id': t, 'outcome': 'skip'} for t in ids])
    assert none_run['covered'] == 0 and none_run['total'] == len(DESIGN_REQUIREMENTS)


class NoLlmSuite(FastSuite):
    async def drafting(self):
        async with self.check('T-DRAFT-wrong-role'):
            pass
        raise __import__('tracer.suite', fromlist=['SkipTest']).SkipTest('LLM unavailable')


def test_ac_counts_only_when_its_own_checks_ran(tmp_path):
    app = mock_app(tmp_path, happy_setup, NoLlmSuite)
    with TestClient(app) as c:
        sid = c.post('/tester/test/setup', json={'target_url':'https://team-b.example.edu/system'}).json()['session_id']
        report = c.post('/tester/test/run', json={'session_id':sid}).json()
    outcomes = {r['test_id']: r['outcome'] for r in report['results']}
    assert outcomes['T-DRAFT-wrong-role'] == 'pass' and outcomes['T-AC16-draft-structure'] == 'skip'
    # AC-16/17/18 were not evaluated, even though another check of the same case ran.
    assert report['coverage']['system']['covered'] == len(SYSTEM_ACS) - 3


# Static analysis (bandit B101) flags the suite's asserts: they are its pass/fail checks, so the
# suite must never run with them stripped by `python -O`.

def test_optimized_python_disables_the_suite_assertion_flag():
    import subprocess
    import sys
    from pathlib import Path
    code = 'import tracer.suite as s; print(s.ASSERTIONS_ENABLED)'
    root = Path(__file__).resolve().parents[1]
    for flags, expected in (([], 'True'), (['-O'], 'False')):
        out = subprocess.run([sys.executable, *flags, '-c', code], cwd=root, capture_output=True, text=True, check=True)
        assert out.stdout.strip() == expected, (flags, out.stdout, out.stderr)


def test_suite_refuses_to_run_without_assertions(tmp_path, monkeypatch):
    import tracer.suite
    monkeypatch.setattr(tracer.suite, 'ASSERTIONS_ENABLED', False)
    with pytest.raises(RuntimeError, match='without -O'):
        Suite(None, 'session')
    app = mock_app(tmp_path, happy_setup)
    with TestClient(app) as c:
        sid = c.post('/tester/test/setup', json={'target_url':'https://team-b.example.edu/system'}).json()['session_id']
        response = c.post('/tester/test/run', json={'session_id':sid})
        assert response.status_code == 500 and response.json()['source'] == 'tester'
        report = c.get('/tester/test/report', params={'session_id':sid}).json()
        validate_report(report)
        # Nothing ran, so nothing may be reported as a pass.
        assert report['results'] and all(r['outcome'] == 'skip' for r in report['results'])


def test_silent_llm_check_runs_in_its_own_target_session(client):
    # AC-21's silent-LLM check waits ~60 s by design, so the tester overlaps it with the other cases
    # in a dedicated target session instead of adding that minute to every run.
    sid = client.post('/tester/test/setup', json={'target_url':'http://testserver/system'}).json()['session_id']
    report = client.post('/tester/test/run', json={'session_id':sid}).json()
    ids = [r['test_id'] for r in report['results']]
    assert ids == [test_id for test_id, _, _ in cases()]  # Merged back in plan order, each once.
    by_id = {r['test_id']: r for r in report['results']}
    assert all(by_id[t]['outcome'] == 'pass' for t in ('T-AC21-error-stub', 'T-AC21-core-works-without-llm',
                                                       'T-AC21-silent-stub'))
    side = client.get('/system/test/report', params={'session_id': sid + '-ac21'})
    assert side.status_code == 200  # The dedicated session exists on the target...
    main = client.get(f'/system/test/report/{sid}', headers={'X-Test-Run': sid, 'X-User-Id': 'u',
                                                             'X-User-Role': 'DisclosureApprover'}).json()
    # ...and the main session's LLM setting was never pointed at the silent stub (it is restored to the default).
    assert not main['run']['llm_base_url'].endswith('/silent')


def _mark_running(db_path, sid, started, results=()):
    import sqlite3
    report = {'session_id': sid, 'target_url': 'https://team-b.example.edu/system', 'results': list(results),
              'coverage': {'code': {'covered': None, 'total': None, 'basis': 'x'},
                           'component': {'covered': 0, 'total': len(COMPONENTS), 'basis': 'x'},
                           'system': {'covered': 0, 'total': len(SYSTEM_ACS), 'basis': 'x'}},
              '_started_at': started}
    with sqlite3.connect(db_path) as db:
        db.execute("UPDATE tester_sessions SET status='running', report=? WHERE id=?", (json.dumps(report), sid))


def test_lookup_closes_a_run_the_platform_killed(tmp_path, monkeypatch):
    # LIM-03: a run killed mid-suite (Vercel maxDuration) used to stay "running", so every lookup
    # answered 409 forever. Past the stale limit, the lookup now finalizes it as aborted.
    import time
    monkeypatch.setenv('TRACER_STALE_RUN_SECONDS', '330')
    app = mock_app(tmp_path, happy_setup)
    with TestClient(app) as c:
        sid = c.post('/tester/test/setup', json={'target_url':'https://team-b.example.edu/system'}).json()['session_id']
        kept = {'test_id': 'T-AC01', 'outcome': 'pass', 'message': 'All expected checks passed.'}
        _mark_running(tmp_path / 'mock.sqlite3', sid, time.time() - 600, [kept])
        report = c.get('/tester/test/report', params={'session_id': sid})
        assert report.status_code == 200
        body = report.json()
        validate_report(body)
        assert '_started_at' not in body
        assert body['results'][0] == kept  # Checks recorded before the kill are kept...
        assert [r['test_id'] for r in body['results']] == [t for t, _, _ in cases()]
        assert all(r['outcome'] == 'skip' for r in body['results'][1:])  # ...the rest are not executed.
        assert c.get('/tester/test/report', params={'session_id': sid}).json() == body  # Final and stable.
        assert c.post('/tester/test/run', json={'session_id': sid}).status_code == 409


def test_lookup_leaves_a_recent_run_running(tmp_path):
    import time
    app = mock_app(tmp_path, happy_setup)
    with TestClient(app) as c:
        sid = c.post('/tester/test/setup', json={'target_url':'https://team-b.example.edu/system'}).json()['session_id']
        _mark_running(tmp_path / 'mock.sqlite3', sid, time.time() - 30)
        assert c.get('/tester/test/report', params={'session_id': sid}).status_code == 409
