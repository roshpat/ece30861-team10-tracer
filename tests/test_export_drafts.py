import asyncio
import csv
import importlib.util
from pathlib import Path

import httpx

SCRIPT = Path(__file__).resolve().parents[1] / 'scripts/export_drafts.py'
spec = importlib.util.spec_from_file_location('export_drafts', SCRIPT)
export_drafts = importlib.util.module_from_spec(spec)
spec.loader.exec_module(export_drafts)


def test_ten_scenarios_each_with_evidence():
    scenarios = export_drafts.load_scenarios()
    assert len(scenarios) == 10
    assert all(s['ticketing'] or s['siem'] for s in scenarios)


def test_export_writes_drafts_and_a_scoring_sheet(app, client, tmp_path):
    def factory(base_url):
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=base_url, timeout=10)

    count = 11  # One more than the scenario list, so the scenarios cycle.
    sid, records = asyncio.run(export_drafts.export('http://testserver/system', count, client_factory=factory))
    assert sid.startswith('draft-review-')
    assert [r['draft_no'] for r in records] == list(range(1, count + 1))
    assert records[10]['scenario'] == records[0]['scenario']
    assert all(r['draft']['status'] == 'Proposed' for r in records)  # Offline stub drafts, never Gemini.
    out, rows = export_drafts.write_outputs(tmp_path / 'review', 'http://testserver/system', sid, records)
    assert len(rows) == count * len(export_drafts.ELEMENTS)
    with (out / 'scoring-sheet.csv').open(newline='', encoding='utf-8') as f:
        sheet = list(csv.DictReader(f))
    assert len(sheet) == len(rows)
    assert all(row[c] == '' for row in sheet for c in export_drafts.REVIEW_COLUMNS)  # Left for reviewers.
    cited = [row for row in sheet if row['citations']]
    assert cited and all(row['cited_evidence'] for row in cited)  # Citations resolve to evidence summaries.
    assert (out / 'drafts.json').is_file()


def test_unavailable_draft_still_gets_a_row():
    record = {'draft_no': 1, 'scenario': 'x', 'evidence': [],
              'draft': {'error': 'DRAFTING_UNAVAILABLE', 'message': 'Drafting unavailable'}}
    rows = export_drafts.sheet_rows([record])
    assert len(rows) == 1 and rows[0]['text'] == 'Drafting unavailable'
