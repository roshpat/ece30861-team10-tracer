import json

import httpx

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
