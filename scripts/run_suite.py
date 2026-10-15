"""Call a deployed tester against a configurable system URL; never rerun a session."""
import argparse
import json
import sys
from pathlib import Path

import httpx


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--tester-url', default='http://127.0.0.1:8000/tester')
    parser.add_argument('--target-url', default='http://127.0.0.1:8000/system')
    parser.add_argument('--output', default='test-results/report.json')
    args = parser.parse_args()
    with httpx.Client(timeout=150, trust_env=False) as client:
        try:
            setup = client.post(args.tester_url.rstrip('/') + '/test/setup', json={'target_url':args.target_url})
        except httpx.RequestError as exc:
            print('Tester setup could not be reached: ' + type(exc).__name__, file=sys.stderr)
            return 2
        if setup.status_code != 201:
            print(setup.text, file=sys.stderr)
            return 2
        sid = setup.json()['session_id']
        try:
            run = client.post(args.tester_url.rstrip('/') + '/test/run', json={'session_id':sid})
        except httpx.RequestError:
            run = None
        if run is not None and run.status_code == 200:
            report = run.json()
        else:
            lookup = client.get(args.tester_url.rstrip('/') + '/test/report', params={'session_id':sid})
            if lookup.status_code != 200:
                print(f'Session {sid}: report not ready/available. Retrieve it later; do not repeat /test/run. {lookup.text}', file=sys.stderr)
                return 2
            report = lookup.json()
        path = Path(args.output)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(report, indent=2)+'\n')
        counts = {name:sum(r['outcome'] == name for r in report['results']) for name in ['pass','fail','error','skip']}
        print(json.dumps({'session_id':sid,'results':counts,'coverage':report['coverage']}, indent=2))
        return int(bool(counts['fail'] or counts['error'] or counts['skip']))


if __name__ == '__main__':
    raise SystemExit(main())
