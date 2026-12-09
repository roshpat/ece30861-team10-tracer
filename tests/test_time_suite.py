import asyncio
import importlib.util
from pathlib import Path

import httpx

from tracer.suite import SkipTest, cases, plan

SCRIPT = Path(__file__).resolve().parents[1] / 'scripts/time_suite.py'
spec = importlib.util.spec_from_file_location('time_suite', SCRIPT)
time_suite = importlib.util.module_from_spec(spec)
spec.loader.exec_module(time_suite)


def test_default_stub_url_is_the_tester_on_the_target_host():
    assert time_suite.default_stub_url('https://tracer-team10.vercel.app/system') == \
        'https://tracer-team10.vercel.app/tester/llm-stub'


def test_time_cases_reports_every_case_with_requests_and_outcomes(app, client):
    def factory(base_url, hooks):
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=base_url,
                                 timeout=10, event_hooks=hooks)

    sid, rows = asyncio.run(time_suite.time_cases('http://testserver/system', 'http://testserver/tester/llm-stub',
                                                  client_factory=factory))
    assert sid.startswith('timing-')
    assert [r['case'] for r in rows] == [method for method, _, _ in plan()]
    assert all(r['seconds'] >= 0 and r['http_requests'] > 0 for r in rows)
    # Every planned check reported exactly once, and our own system passes all but the optional skips.
    assert sum(sum(r['outcomes'].values()) for r in rows) == len(cases())
    assert {o for r in rows for o in r['outcomes']} <= {'pass', 'skip'}
    assert 'total' in time_suite.summary(rows)


def test_time_cases_counts_checks_when_a_whole_case_is_skipped(monkeypatch):
    first, second = next(ids[:2] for _, _, ids in plan() if len(ids) >= 2)

    class SkippingSuite(time_suite.Suite):
        async def skip_case(self):
            self.record(first, {'outcome': 'pass', 'message': 'Completed'})
            raise SkipTest('Target lacks optional settings')

    monkeypatch.setattr(time_suite, 'Suite', SkippingSuite)
    monkeypatch.setattr(time_suite, 'plan', lambda: [('skip_case', [], [first, second])])

    def respond(request):
        return httpx.Response(201, json={'session_id': 'test'})

    def factory(base_url, hooks):
        return httpx.AsyncClient(base_url=base_url, event_hooks=hooks, transport=httpx.MockTransport(respond))

    _, rows = asyncio.run(time_suite.time_cases('http://testserver/system', None, client_factory=factory))
    assert rows[0]['outcomes'] == {'pass': 1, 'skip': 1}


def test_summary_accepts_timings_that_round_to_zero():
    assert '0%' in time_suite.summary([{'case': 'fast', 'seconds': 0.0, 'http_requests': 1}])
