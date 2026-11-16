import httpx
import pytest
from fastapi.testclient import TestClient

import tracer.llm
import tracer.suite
from tracer.app import create_app

STUB = 'http://testserver/tester/llm-stub'


@pytest.fixture(autouse=True)
def offline_llm(monkeypatch):
    """Draft through the tester's own stub, never Gemini, with AC-21 limits scaled to seconds."""
    monkeypatch.setenv('TRACER_LLM_BASE_URL', STUB + '/cite')
    monkeypatch.setenv('TRACER_STUB_SILENCE_SECONDS', '3')
    monkeypatch.setattr(tracer.llm, 'LLM_TIMEOUT_SECONDS', 1)
    monkeypatch.setattr(tracer.suite, 'SILENT_WINDOW', (0.8, 2.5))


def in_app(box):
    """LLM calls go to the app under test in-process, so no request leaves the machine."""
    return lambda: httpx.AsyncClient(transport=httpx.ASGITransport(app=box['app']), timeout=10)


@pytest.fixture
def app(tmp_path):
    box = {}
    def factory(target):
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=box['app']),
                                 base_url=target.rstrip('/') + '/', timeout=10)
    box['app'] = create_app(tmp_path / 'tracer.sqlite3', client_factory=factory, llm_client_factory=in_app(box))
    return box['app']


@pytest.fixture
def client(app):
    with TestClient(app) as c:
        yield c


def setup(c, sid='test-session', registrant='Domestic'):
    response = c.post('/system/test/setup', json={'session_id': sid, 'setup': {
        'test_now': '2026-10-05T15:00:00Z', 'registrant_type': registrant}})
    assert response.status_code == 201, response.text
    return sid


def headers(sid='test-session', role='DisclosureApprover'):
    return {'X-Test-Run': sid, 'X-User-Id': 'human-approver', 'X-User-Role': role}


def create(c, sid='test-session'):
    response = c.post('/system/incidents', headers=headers(sid), json={
        'title': 'Synthetic incident', 'discovery_date': '2026-10-01'})
    assert response.status_code == 201
    return response.json()


def prepared(c, sid='test-session'):
    i = create(c, sid)
    response = c.post(f"/system/incidents/{i['incident_id']}/evidence/import", headers=headers(sid), json={
        'source': 'ticketing', 'items': [{'ticket_id': 'T1', 'summary': 'Synthetic ticket', 'created_at': '2026-10-01T12:00:00Z'}]})
    assert response.status_code == 201
    e = response.json()['evidence'][0]
    data = {'decision': 'Material', 'determination_date': '2026-10-05', 'rationale': 'Human decision',
            'evidence_refs': [e['evidence_id']], 'version': i['version']}
    return i, e, data
