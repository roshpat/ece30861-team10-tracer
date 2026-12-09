"""Call a deployed tester against a configurable system URL; never rerun a session."""
import argparse
import json
import sys
from pathlib import Path
from time import monotonic, sleep

import httpx

EXPECTED_SKIPS = {
    'T-OPTIONAL-tag-evidence': 'REQ-05 is built; AC-05 checks it',
    'T-OPTIONAL-groups': 'REQ-04 is built; AC-04 checks it',
    'T-OPTIONAL-voluntary-disclosure': 'REQ-18 is built; AC-19 checks it',
}


def suite_exit_code(results):
    return int(any(
        result['outcome'] in {'fail', 'error'}
        or (result['outcome'] == 'skip' and EXPECTED_SKIPS.get(result['test_id']) != result['message'])
        for result in results
    ))


def wait_for_report(client, url, sid, deadline):
    while (remaining := deadline - monotonic()) > 0:
        try:
            response = client.get(url, params={'session_id': sid}, timeout=min(10, remaining))
        except httpx.RequestError:
            pass
        else:
            if response.status_code == 200:
                return response.json()
            if response.status_code != 409 and response.status_code < 500:
                print(response.text, file=sys.stderr)
                break
        sleep(max(0, min(2, deadline - monotonic())))
    return None


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--tester-url', default='http://127.0.0.1:8000/tester')
    parser.add_argument('--target-url', default='http://127.0.0.1:8000/system')
    parser.add_argument('--output', default='test-results/report.json')
    parser.add_argument('--wait-seconds', type=float, default=300,
                        help='Total wait for the run response and report recovery (default: 300)')
    args = parser.parse_args()
    if not 0 < args.wait_seconds < float('inf'):
        parser.error('--wait-seconds must be a finite positive number')
    base = args.tester_url.rstrip('/')
    with httpx.Client(timeout=20, trust_env=False) as client:
        try:
            setup = client.post(base + '/test/setup', json={'target_url':args.target_url})
        except httpx.RequestError as exc:
            print('Tester setup could not be reached: ' + type(exc).__name__, file=sys.stderr)
            return 2
        if setup.status_code != 201:
            print(setup.text, file=sys.stderr)
            return 2
        sid = setup.json()['session_id']
        deadline = monotonic() + args.wait_seconds
        try:
            run = client.post(base + '/test/run', json={'session_id':sid},
                              timeout=min(args.wait_seconds, 245))
        except httpx.RequestError:
            run = None
        if run is not None and run.status_code == 200:
            report = run.json()
        else:
            report = wait_for_report(client, base + '/test/report', sid, deadline)
            if report is None:
                print(f'Session {sid}: report unavailable within the wait budget. Retrieve it later using /test/report.', file=sys.stderr)
                return 2
        path = Path(args.output)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(report, indent=2)+'\n')
        counts = {name:sum(r['outcome'] == name for r in report['results']) for name in ['pass','fail','error','skip']}
        print(json.dumps({'session_id':sid,'results':counts,'coverage':report['coverage']}, indent=2))
        return suite_exit_code(report['results'])


if __name__ == '__main__':
    raise SystemExit(main())
