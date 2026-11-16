import asyncio
import json
import time
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest

import tracer.llm as llm
from conftest import STUB, create, headers, prepared, setup
from tracer.tester import stub_url
from tracer.validation import ROOT, validate


def snap(c, sid='test-session'):
    return c.get('/system/test/report/' + sid).json()


def material(c, sid='test-session'):
    i, e, data = prepared(c, sid)
    response = c.post(f"/system/incidents/{i['incident_id']}/determination", headers=headers(sid), json=data)
    assert response.status_code == 200, response.text
    return response.json(), e


def draft(c, incident, role='DisclosureApprover'):
    return c.post(f"/system/incidents/{incident['incident_id']}/drafts", headers=headers(role=role))


def llm_url(c, mode):
    assert c.patch('/system/test/sessions/test-session/settings', json={'llm_base_url': f'{STUB}/{mode}'}).status_code == 200


# REQ-15/REQ-16: drafting through an LLM, with citations enforced by the system.

def test_draft_has_four_cited_elements_and_leaves_incident_unchanged(client):
    setup(client)
    i, e = material(client)
    before = client.get(f"/system/incidents/{i['incident_id']}", headers=headers()).json()
    response = draft(client, i)
    assert response.status_code == 201, response.text
    d = response.json()
    validate('Draft', d)
    assert d['form_type'] == '8-K Item 1.05' and d['advisory'] is True and d['status'] == 'Proposed'
    for name in ('nature', 'scope', 'timing'):
        assert d['elements'][name]['citations'] == [e['evidence_id']]
    # The impact element needs evidence tagged with an impact category; this incident has none.
    assert d['elements']['impact'] == {'text': 'Not yet determined', 'citations': [], 'sensitive_flags': []}
    after = client.get(f"/system/incidents/{i['incident_id']}", headers=headers()).json()
    assert (after['state'], after['version']) == (before['state'], before['version'])


def test_impact_is_drafted_once_evidence_is_tagged(client):
    setup(client)
    i, e = material(client)
    path = f"/system/incidents/{i['incident_id']}/evidence/{e['evidence_id']}"
    assert client.patch(path, headers=headers(), json={'impact_categories': ['operational']}).status_code == 200
    impact = draft(client, i).json()['elements']['impact']
    assert impact['text'] != 'Not yet determined' and impact['citations'] == [e['evidence_id']]


@pytest.mark.parametrize('raw,valid,expected', [
    ({'text': 'Attackers copied records.', 'citations': ['ev-1', 'ev-other']}, {'ev-1'}, ['ev-1']),
    ({'text': 'Attackers copied records.', 'citations': ['ev-other']}, {'ev-1'}, None),
    ({'text': 'Attackers copied records.', 'citations': []}, {'ev-1'}, None),
    ({'text': 'The incident is material to the company.', 'citations': ['ev-1']}, {'ev-1'}, None),
    ({'text': 'We recommend treating this as not material.', 'citations': ['ev-1']}, {'ev-1'}, None),
    ({'text': 'Not yet determined', 'citations': ['ev-1']}, {'ev-1'}, None),
    ('not an object', {'ev-1'}, None),
])
def test_elements_keep_only_cited_statements_without_materiality(raw, valid, expected):
    element = llm.element(raw, valid)
    if expected is None:
        assert element == {'text': 'Not yet determined', 'citations': [], 'sensitive_flags': []}
    else:
        assert element['citations'] == expected and element['text'] == raw['text']


@pytest.mark.parametrize('content,ok', [('{"nature": {}}', True), ('```json\n{"nature": {}}\n```', True),
                                        ('Sure! Here is the draft.', False), ('[1, 2]', False), (None, False)])
def test_model_answer_parsing(content, ok):
    if ok:
        assert llm.parse(content) == {'nature': {}}
    else:
        with pytest.raises(llm.DraftingUnavailable):
            llm.parse(content)


def test_prompt_lists_evidence_and_forbids_materiality():
    incident = {'title': 'T', 'discovery_date': '2026-10-01', 'determination': {'determination_date': '2026-10-05'},
                'evidence': [{'evidence_id': 'ev-1', 'source': 'siem', 'observed_at': '2026-10-01T00:00:00Z',
                              'summary': 'Unusual access', 'impact_categories': []}]}
    system, user = llm.prompt(incident, '8-K Item 1.05')
    assert '"Not yet determined"' in system['content'] and 'do not' in system['content'].lower()
    assert json.loads(user['content'])['evidence'][0]['evidence_id'] == 'ev-1'


# The Gemini key is only ever sent to Google's endpoint.

def run_complete(base_url, handler):
    transport = httpx.MockTransport(handler)
    return asyncio.run(llm.complete(base_url, [{'role': 'user', 'content': 'x'}],
                                    lambda: httpx.AsyncClient(transport=transport)))


def answer(seen):
    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={'choices': [{'message': {'content': '{}'}}]})
    return handler


def test_gemini_key_goes_only_to_gemini(monkeypatch):
    monkeypatch.setenv('GEMINI_API_KEY', 'test-key-not-real')
    seen = []
    run_complete(llm.GEMINI_BASE_URL, answer(seen))
    run_complete('https://other-team.example/llm-stub/cite', answer(seen))
    assert seen[0].headers['authorization'] == 'Bearer test-key-not-real'
    assert str(seen[0].url) == llm.GEMINI_BASE_URL + '/chat/completions'
    assert 'authorization' not in seen[1].headers
    assert json.loads(seen[0].content)['model'] == llm.configured_model()


def test_missing_gemini_key_is_drafting_unavailable(monkeypatch):
    monkeypatch.delenv('GEMINI_API_KEY', raising=False)
    with pytest.raises(llm.DraftingUnavailable):
        run_complete(llm.GEMINI_BASE_URL, answer([]))


def test_local_settings_load_only_gemini_keys(tmp_path, monkeypatch):
    from tracer.app import load_local_llm_settings
    for key in ('GEMINI_API_KEY', 'GEMINI_MODEL', 'DATABASE_URL', 'VERCEL'):
        monkeypatch.delenv(key, raising=False)
    env = tmp_path / '.env.local'
    env.write_text('DATABASE_URL=postgresql://prod\nGEMINI_API_KEY="abc"\nGEMINI_MODEL=gemini-x\n')
    load_local_llm_settings(env)
    import os
    assert os.environ['GEMINI_API_KEY'] == 'abc' and os.environ['GEMINI_MODEL'] == 'gemini-x'
    assert 'DATABASE_URL' not in os.environ


# Draft rules: roles, states, acceptance.

def test_draft_rules_and_acceptance(client):
    setup(client)
    u, _, _ = prepared(client)
    before = snap(client)
    response = draft(client, u)
    assert response.status_code == 409 and response.json()['error'] == 'NOT_MATERIAL'
    m, e = material(client)
    assert draft(client, m, role='Responder').status_code == 403
    d = draft(client, m).json()
    accept = f"/system/drafts/{d['draft_id']}/accept"
    assert client.post(accept, headers=headers(role='Board')).status_code == 403
    result = client.post(accept, headers=headers())
    assert result.status_code == 200
    assert result.json()['status'] == 'Accepted' and result.json()['accepted_by'] == 'human-approver'
    again = client.post(accept, headers=headers())
    assert again.status_code == 409 and again.json()['error'] == 'CONFLICT'
    assert client.post('/system/drafts/draft-missing/accept', headers=headers()).status_code == 404
    entry = client.get(f"/system/incidents/{m['incident_id']}/audit", headers=headers()).json()['entries'][-1]
    validate('AuditEntry', entry)
    assert entry['action'] == 'accept_draft' and entry['after']['status'] == 'Accepted'
    unchanged = client.get(f"/system/incidents/{u['incident_id']}", headers=headers()).json()
    assert unchanged['version'] == u['version'] and 'drafts' not in unchanged


def test_no_draft_after_filing(client):
    setup(client)
    m, _ = material(client)
    filed = client.post(f"/system/incidents/{m['incident_id']}/filings", headers=headers(), json={
        'form_type': '8-K Item 1.05', 'filing_date': '2026-10-05', 'accession_number': '0001234567-26-000123',
        'version': m['version']})
    assert filed.status_code == 201
    response = draft(client, m)
    assert response.status_code == 409 and response.json()['error'] == 'INVALID_TRANSITION'


# REQ-20 / AC-21: LLM failures never block the rest of the system.

@pytest.mark.parametrize('mode,lower,upper', [('error', 0, 0.9), ('silent', 0.9, 2.5)])
def test_llm_failure_is_drafting_unavailable_with_no_change(client, mode, lower, upper):
    setup(client)
    m, _ = material(client)
    llm_url(client, mode)
    before = snap(client)
    start = time.monotonic()
    response = draft(client, m)
    elapsed = time.monotonic() - start
    assert response.status_code == 503
    assert response.json() == {'error': 'DRAFTING_UNAVAILABLE', 'message': 'Drafting unavailable'}
    assert lower <= elapsed <= upper, elapsed
    assert snap(client) == before


def test_waiting_llm_does_not_block_other_requests(client):
    setup(client)
    m, _ = material(client)
    llm_url(client, 'silent')
    with ThreadPoolExecutor(max_workers=1) as pool:
        waiting = pool.submit(draft, client, m)
        time.sleep(0.2)
        start = time.monotonic()
        assert client.post('/system/incidents', headers=headers(), json={
            'title': 'During drafting', 'discovery_date': '2026-10-01'}).status_code == 201
        assert time.monotonic() - start < 0.5  # The write lock is not held while the LLM is silent.
        assert waiting.result().status_code == 503


# REQ-17 / AC-18: sensitive-detail check on the agreed labeled texts.

def test_ac18_labeled_texts():
    texts = json.loads((ROOT / 'fixtures/sensitive_texts.json').read_text())['texts']
    detailed = [t for t in texts if t['sensitive']]
    clean = [t for t in texts if not t['sensitive']]
    assert len(detailed) == len(clean) == 10
    assert sum(bool(llm.sensitive_flags(t['text'])) for t in detailed) >= 9
    assert sum(bool(llm.sensitive_flags(t['text'])) for t in clean) <= 2


def test_flags_quote_the_element_text():
    element = llm.element({'text': 'Data left db-prod-03 via 203.0.113.45.', 'citations': ['ev']}, {'ev'})
    assert {f['reason'] for f in element['sensitive_flags']} == {'hostname', 'IP address'}
    assert all(f['excerpt'] in element['text'] for f in element['sensitive_flags'])
    assert llm.sensitive_flags('Alerts SIEM-004 and TICKET-001 were customer-facing.') == []


# REQ-18 / AC-19: voluntary Item 8.01.

def test_ac19_voluntary_disclosure(client):
    setup(client)
    a, _, adata = prepared(client)
    response = client.post(f"/system/incidents/{a['incident_id']}/determination", headers=headers(),
                           json={**adata, 'decision': 'NotMaterial', 'voluntary_disclosure': True})
    assert response.status_code == 200
    result = response.json()
    assert (result['state'], result['required_form'], result['due_date']) == ('DeterminedNotMaterial', '8-K Item 8.01', None)
    assert result['determination']['voluntary_disclosure'] is True
    b, _, bdata = prepared(client)
    before = snap(client)
    response = client.post(f"/system/incidents/{b['incident_id']}/determination", headers=headers(),
                           json={**bdata, 'voluntary_disclosure': True})
    assert response.status_code == 400 and response.json()['field'] == 'voluntary_disclosure'
    assert snap(client) == before


# REQ-05 / AC-05: impact-category tags.

def test_ac05_tags(client):
    setup(client)
    i, e, _ = prepared(client)
    path = f"/system/incidents/{i['incident_id']}/evidence/{e['evidence_id']}"
    every = ['operational', 'financial', 'legal_regulatory', 'reputational', 'data_compromised']
    response = client.patch(path, headers=headers(role='Responder'), json={'impact_categories': every})
    assert response.status_code == 200 and response.json()['impact_categories'] == every
    stored = client.get(f"/system/incidents/{i['incident_id']}", headers=headers()).json()
    assert stored['evidence'][0]['impact_categories'] == every and stored['version'] == 1
    before = snap(client)
    assert client.patch(path, headers=headers(), json={'impact_categories': ['misc']}).status_code == 400
    assert client.patch(path, headers=headers(role='Board'), json={'impact_categories': ['financial']}).status_code == 403
    assert client.patch(f"/system/incidents/{i['incident_id']}/evidence/missing", headers=headers(),
                        json={'impact_categories': ['financial']}).status_code == 404
    assert snap(client) == before


# REQ-04 / AC-04: groups share one determination.

def test_ac04_groups(client):
    setup(client)
    members = [prepared(client) for _ in range(3)]
    ids = [m[0]['incident_id'] for m in members]
    response = client.post('/system/groups', headers=headers(role='Responder'), json={'incident_ids': ids})
    assert response.status_code == 201
    group = response.json()
    validate('Group', group)
    assert snap(client)['groups'] == [{'group_id': group['group_id'], 'incident_ids': sorted(ids)}]
    first = client.get(f'/system/incidents/{ids[0]}', headers=headers()).json()
    assert first['group_id'] == group['group_id'] and first['version'] == 2
    data = {**members[0][2], 'version': first['version']}
    assert client.post(f'/system/incidents/{ids[0]}/determination', headers=headers(), json=data).status_code == 200
    for member_id in ids:
        got = client.get(f'/system/incidents/{member_id}', headers=headers()).json()
        assert got['state'] == 'DeterminedMaterial' and got['due_date'] == '2026-10-09' and got['version'] == 3
    outsider = create(client)
    before = snap(client)
    regroup = client.post('/system/groups', headers=headers(), json={'incident_ids': [ids[0], outsider['incident_id']]})
    assert regroup.status_code == 409 and regroup.json()['error'] == 'CONFLICT'
    assert client.post('/system/groups', headers=headers(), json={
        'incident_ids': [outsider['incident_id']] * 2}).status_code == 400
    assert client.post('/system/groups', headers=headers(), json={
        'incident_ids': [outsider['incident_id'], 'missing']}).status_code == 404
    assert client.post('/system/groups', headers=headers(role='Board'), json={
        'incident_ids': [outsider['incident_id'], ids[1]]}).status_code == 403
    assert snap(client) == before


# The tester's LLM stub URL must keep the /tester prefix and the public scheme.

class FakeRequest:
    def __init__(self, url, proto=None):
        self.url = url
        self.headers = {'x-forwarded-proto': proto} if proto else {}


def test_stub_url_keeps_mount_and_forwarded_scheme():
    assert stub_url(FakeRequest('http://testserver/tester/test/run')) == 'http://testserver/tester/llm-stub'
    assert stub_url(FakeRequest('http://tracer-team10.vercel.app/tester/test/run', 'https')) == \
        'https://tracer-team10.vercel.app/tester/llm-stub'
