"""Time each test-suite case against a system, to find where a tester run spends its time.

Runs the same black-box Suite that /tester/test/run uses, in this process, against --target-url
after its own /test/setup. It never calls the tester API, so no tester session is used up; it
does create one fresh session on the target system.

Example (deployed system, its own tester's LLM stub for AC-21):
    python scripts/time_suite.py --target-url https://tracer-team10.vercel.app/system
"""
import argparse
import asyncio
import json
import os
import sys
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit

import httpx

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tracer.suite import Suite, outcome, plan  # noqa: E402
from tracer.tester import DEFAULT_SETUP, unreported  # noqa: E402

OUTCOMES = ('pass', 'fail', 'error', 'skip')


def default_stub_url(target):
    """The tester deployed next to the target serves the AC-21 LLM stub at /tester/llm-stub."""
    parts = urlsplit(target)
    return f'{parts.scheme}://{parts.netloc}/tester/llm-stub'


async def time_cases(target, stub_base, client_factory=None, timeout=10.0):
    """Run every planned case once; return the target session ID and one timing row per case."""
    requests = {'count': 0}

    async def count_request(request):
        requests['count'] += 1

    if client_factory is None:
        def client_factory(base_url, hooks):
            return httpx.AsyncClient(base_url=base_url, timeout=timeout, trust_env=False,
                                     follow_redirects=False, event_hooks=hooks)

    sid = 'timing-' + uuid.uuid4().hex[:12]
    rows = []
    async with client_factory(target.rstrip('/') + '/', {'request': [count_request]}) as client:
        setup = await client.post('test/setup', json={'session_id': sid, 'setup': DEFAULT_SETUP})
        if setup.status_code != 201:
            raise RuntimeError(f'Target setup returned HTTP {setup.status_code}: {setup.text[:200]}')
        suite = Suite(client, sid)
        suite.stub_base = stub_base
        for method, acs, ids in plan():
            first_result, first_request = len(suite.results), requests['count']
            start = time.monotonic()
            try:
                await getattr(suite, method)()
            except Exception as exc:
                # Same rule as the tester: a mapped outcome (a whole-case skip, say) ends this case
                # only; anything else is a defect in the suite and stops the timing run.
                result = outcome(exc)
                if result is None:
                    raise
                for test_id in unreported(suite, ids):
                    suite.record(test_id, result)
            seconds = time.monotonic() - start
            for test_id in unreported(suite, ids):
                suite.record(test_id, {'outcome': 'error', 'source': 'tester',
                                       'message': 'Planned check was not executed by the suite.'})
            results = suite.results[first_result:]
            rows.append({
                'case': method,
                'acceptance_criteria': acs,
                'planned_checks': len(ids),
                'http_requests': requests['count'] - first_request,
                'seconds': round(seconds, 2),
                'outcomes': {o: n for o in OUTCOMES if (n := sum(r['outcome'] == o for r in results))},
            })
    return sid, rows


def summary(rows):
    total = sum(r['seconds'] for r in rows)
    requests = sum(r['http_requests'] for r in rows)
    lines = [f"{'case':<24}{'seconds':>9}{'share':>8}{'requests':>10}{'s/request':>11}"]
    for r in sorted(rows, key=lambda r: r['seconds'], reverse=True):
        per = r['seconds'] / r['http_requests'] if r['http_requests'] else 0.0
        share = r['seconds'] / total if total else 0.0
        lines.append(f"{r['case']:<24}{r['seconds']:>9.2f}{share:>8.0%}{r['http_requests']:>10}{per:>11.3f}")
    lines.append(f"{'total':<24}{total:>9.2f}{'':>8}{requests:>10}")
    return '\n'.join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--target-url', default='http://127.0.0.1:8000/system')
    parser.add_argument('--stub-url', help='LLM stub base for AC-21; defaults to /tester/llm-stub on the target host')
    parser.add_argument('--timeout', type=float, default=float(os.environ.get('TRACER_PROJECT_TIMEOUT_SECONDS', '10')),
                        help='Per-request timeout in seconds, as the tester uses')
    parser.add_argument('--output', default='test-results/case-timings.json')
    args = parser.parse_args()
    stub = args.stub_url or default_stub_url(args.target_url)
    started = time.monotonic()
    sid, rows = asyncio.run(time_cases(args.target_url, stub, timeout=args.timeout))
    wall = time.monotonic() - started
    path = Path(args.output)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({'target_url': args.target_url, 'session_id': sid, 'wall_seconds': round(wall, 2),
                                'cases': rows}, indent=2) + '\n')
    print(summary(rows))
    print(f'\nWall time {wall:.1f} s (includes setup). Saved {path}.')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
