import json

import httpx
import pytest

from scripts import run_suite


def test_runner_recovers_report_after_lost_run_response(tmp_path, monkeypatch):
    calls = []
    report = {'session_id': 'session', 'results': [{'outcome': 'pass'}], 'coverage': {}}

    def respond(request):
        calls.append((request.method, request.url.path))
        if request.url.path.endswith('/setup'):
            return httpx.Response(201, json={'session_id': 'session'})
        if request.url.path.endswith('/run'):
            raise httpx.ReadTimeout('response lost', request=request)
        assert request.url.params['session_id'] == 'session'
        if len(calls) == 3:
            return httpx.Response(409)
        return httpx.Response(200, json=report)

    output = tmp_path / 'report.json'
    client = httpx.Client(transport=httpx.MockTransport(respond))
    monkeypatch.setattr(run_suite.httpx, 'Client', lambda **_: client)
    monkeypatch.setattr(run_suite, 'sleep', lambda _: None)
    monkeypatch.setattr(run_suite.sys, 'argv', ['run_suite.py', '--output', str(output)])

    assert run_suite.main() == 0
    assert json.loads(output.read_text()) == report
    assert calls == [
        ('POST', '/tester/test/setup'),
        ('POST', '/tester/test/run'),
        ('GET', '/tester/test/report'),
        ('GET', '/tester/test/report'),
    ]


@pytest.mark.parametrize(('test_id', 'outcome', 'message', 'expected'), [
    ('T-OPTIONAL-tag-evidence', 'skip', 'REQ-05 is built; AC-05 checks it', 0),
    ('T-OPTIONAL-groups', 'skip', 'REQ-04 is built; AC-04 checks it', 0),
    ('T-OPTIONAL-voluntary-disclosure', 'skip', 'REQ-18 is built; AC-19 checks it', 0),
    ('T-OPTIONAL-groups', 'skip', 'Not executed after tester abort.', 1),
    ('T-AC16-draft-structure', 'skip', 'Drafting unavailable', 1),
    ('T-OPTIONAL-groups', 'fail', 'Unexpected HTTP status', 1),
    ('T-OPTIONAL-groups', 'error', 'Request timed out', 1),
])
def test_suite_exit_code(test_id, outcome, message, expected):
    assert run_suite.suite_exit_code([{'test_id': test_id, 'outcome': outcome, 'message': message}]) == expected
