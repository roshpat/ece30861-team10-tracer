"""Generate disclosure drafts from a system and export a scoring sheet for the human reviews.

The Phase 2 acceptance criteria leave part of the drafting checks to people: AC-09 (drafts never
state or recommend a materiality conclusion), AC-16/AC-17 (each statement is supported by the
evidence it cites) and AC-18 (sensitive technical detail is flagged). This script creates one
material incident per synthetic scenario (fixtures/draft_scenarios.json), imports its evidence,
records a human Material determination, requests a draft, and writes:

  drafts.json        every draft with its scenario and evidence, for the record
  scoring-sheet.csv  one row per draft element with empty reviewer columns

Example (deployed system, its configured LLM):
    python scripts/export_drafts.py --target-url https://tracer-team10.vercel.app/system --count 20

It creates one test session on the target. Each draft calls the target's LLM once.
"""
import argparse
import asyncio
import csv
import json
import sys
import uuid
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
SCENARIOS = ROOT / 'fixtures/draft_scenarios.json'
ELEMENTS = ('nature', 'scope', 'timing', 'impact')
DRAFT_TIMEOUT = 75  # A target may take up to its 60 s LLM limit before answering.
REVIEW_COLUMNS = [
    'R1: supported by cited evidence (Y/N)', 'R2: supported by cited evidence (Y/N)',
    'States or recommends materiality (Y/N)', 'Unflagged sensitive detail (Y/N)',
    'Agreed result', 'Notes',
]


def load_scenarios(path=SCENARIOS):
    return json.loads(Path(path).read_text())['scenarios']


class Target:
    def __init__(self, client, session_id):
        self.client, self.sid = client, session_id

    def headers(self, role):
        return {'X-Test-Run': self.sid, 'X-User-Id': 'draft-review-export', 'X-User-Role': role}

    async def call(self, method, path, body=None, role='DisclosureApprover', status=(200, 201), timeout=None):
        kwargs = {'headers': self.headers(role)}
        if body is not None:
            kwargs['json'] = body
        if timeout is not None:
            kwargs['timeout'] = timeout
        response = await self.client.request(method, path.lstrip('/'), **kwargs)
        if response.status_code not in status:
            raise RuntimeError(f'{method} {path} returned HTTP {response.status_code}: {response.text[:300]}')
        return response.json()


async def draft_for(target, scenario):
    """Create the scenario's incident, import its evidence, determine it Material and draft it."""
    incident = await target.call('POST', '/incidents', {'title': scenario['title'],
                                                         'discovery_date': scenario['discovery_date']},
                                 role='Responder')
    base = f"/incidents/{incident['incident_id']}"
    evidence = []
    for source in ('ticketing', 'siem'):
        if scenario.get(source):
            imported = await target.call('POST', base + '/evidence/import',
                                         {'source': source, 'items': scenario[source]}, role='Responder')
            evidence += imported['evidence']
    incident = await target.call('GET', base)
    determination = {'decision': 'Material', 'determination_date': '2026-10-05',
                     'rationale': 'Recorded by the human approver for the draft review exercise.',
                     'evidence_refs': [e['evidence_id'] for e in evidence], 'version': incident['version']}
    await target.call('POST', base + '/determination', determination)
    draft = await target.call('POST', base + '/drafts', status=(201, 503), timeout=DRAFT_TIMEOUT)
    return {'scenario': scenario['title'], 'incident_id': incident['incident_id'], 'evidence': evidence,
            'draft': draft}


async def export(target_url, count, client_factory=None, timeout=10.0):
    if client_factory is None:
        def client_factory(base_url):
            return httpx.AsyncClient(base_url=base_url, timeout=timeout, trust_env=False)
    scenarios = load_scenarios()
    sid = 'draft-review-' + uuid.uuid4().hex[:12]
    async with client_factory(target_url.rstrip('/') + '/') as client:
        setup = await client.post('test/setup', json={'session_id': sid, 'setup': {}})
        if setup.status_code != 201:
            raise RuntimeError(f'Target setup returned HTTP {setup.status_code}: {setup.text[:200]}')
        target = Target(client, sid)
        records = []
        for n in range(count):
            # Drafts run one at a time: each may take up to the target's 60 s LLM limit.
            record = await draft_for(target, scenarios[n % len(scenarios)])
            record['draft_no'] = n + 1
            records.append(record)
    return sid, records


def sheet_rows(records):
    rows = []
    for record in records:
        draft = record['draft']
        summaries = {e['evidence_id']: e.get('summary', '') for e in record['evidence']}
        if 'elements' not in draft:  # 503 Drafting unavailable: one row so the gap is visible.
            rows.append({'draft_no': record['draft_no'], 'scenario': record['scenario'],
                         'draft_id': '', 'element': '', 'text': draft.get('message', 'No draft'),
                         'citations': '', 'cited_evidence': '', 'sensitive_flags': ''})
            continue
        for name in ELEMENTS:
            element = draft['elements'][name]
            rows.append({
                'draft_no': record['draft_no'], 'scenario': record['scenario'], 'draft_id': draft['draft_id'],
                'element': name, 'text': element['text'], 'citations': '; '.join(element['citations']),
                'cited_evidence': ' | '.join(summaries.get(c, c) for c in element['citations']),
                'sensitive_flags': '; '.join(f"{f['reason']}: {f['excerpt']}" for f in element['sensitive_flags']),
            })
    return rows


def write_outputs(output_dir, target_url, sid, records):
    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)
    (out / 'drafts.json').write_text(json.dumps({'target_url': target_url, 'session_id': sid,
                                                 'drafts': records}, indent=2) + '\n')
    rows = sheet_rows(records)
    with (out / 'scoring-sheet.csv').open('w', newline='', encoding='utf-8') as f:
        writer = csv.DictWriter(f, fieldnames=[*rows[0].keys(), *REVIEW_COLUMNS] if rows else REVIEW_COLUMNS)
        writer.writeheader()
        for row in rows:
            writer.writerow({**row, **{c: '' for c in REVIEW_COLUMNS}})
    return out, rows


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--target-url', default='http://127.0.0.1:8000/system')
    parser.add_argument('--count', type=int, default=10, help='Drafts to generate (10 for AC-16/17, 20 for AC-09)')
    parser.add_argument('--output-dir', default='test-results/draft-review')
    args = parser.parse_args()
    if args.count < 1:
        parser.error('--count must be at least 1')
    sid, records = asyncio.run(export(args.target_url, args.count))
    out, rows = write_outputs(args.output_dir, args.target_url, sid, records)
    unavailable = sum('elements' not in r['draft'] for r in records)
    print(f'{len(records)} drafts ({unavailable} unavailable), {len(rows)} sheet rows. Saved {out}/drafts.json '
          f'and {out}/scoring-sheet.csv (session {sid}).')
    return 1 if unavailable else 0


if __name__ == '__main__':
    sys.exit(main())
