import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator, FormatChecker

from conftest import create, headers, prepared, setup
from tracer.app import create_app
from tracer.validation import ROOT, validate


def snap(c, sid='test-session'):
    return c.get('/system/test/report/' + sid).json()


def test_landing_page_links_both_apis(client):
    response = client.get('/')
    assert response.status_code == 200
    assert response.headers['content-type'].startswith('text/html')
    for link in ('href="system/docs"', 'href="tester/docs"', 'href="health"'):
        assert link in response.text


@pytest.mark.parametrize('service', ['system', 'tester'])
def test_service_base_metadata_without_redirect_or_session(client, app, service):
    response = client.get('/' + service, follow_redirects=False)
    assert response.status_code == 200
    assert response.headers['content-type'].startswith('application/json')
    assert response.json() == {
        'service': getattr(app.state, service).title,
        'version': '1.3.0-phase5', 'status': 'ok',
        'documentation_url': f'http://testserver/{service}/docs',
    }
    assert client.get(response.json()['documentation_url']).status_code == 200
    assert client.get(f'/{service}/openapi.json').status_code == 200
    with app.state.store.transaction() as db:
        assert db.execute('SELECT COUNT(*) FROM runs').fetchone()[0] == 0
        assert db.execute('SELECT COUNT(*) FROM tester_sessions').fetchone()[0] == 0


def test_setup_coverage_and_duplicate_no_change(client):
    setup(client)
    before = snap(client)
    response = client.post('/system/test/setup', json={'session_id': 'test-session', 'setup': {}})
    assert response.status_code == 409 and response.json()['source'] == 'system'
    assert snap(client) == before
    response = client.get('/system/test/report?session_id=test-session')
    assert response.status_code == 200
    code = response.json()['coverage']['code']
    assert code['covered'] == 0 < code['total']
    assert client.get('/system/test/report').status_code == 400
    assert client.get('/system/test/report?session_id=unknown').status_code == 404


def test_coverage_persists_and_deduplicates_across_system_instances(client, app):
    def code(c, sid):
        return c.get('/system/test/report', params={'session_id': sid}).json()['coverage']['code']

    setup(client, 'a')
    setup(client, 'b')
    incident = create(client, 'a')
    path = '/system/incidents/' + incident['incident_id']
    with TestClient(create_app(app.state.store.path)) as other:
        before = code(other, 'a')
        assert before['covered'] > 0
        with ThreadPoolExecutor(max_workers=2) as pool:
            detail = pool.submit(client.get, path, headers=headers('a'))
            audit = pool.submit(other.get, path + '/audit', headers=headers('a'))
            assert detail.result().status_code == audit.result().status_code == 200
        expected = code(other, 'a')
        assert expected['covered'] > before['covered']
        assert client.get(path, headers=headers('a')).status_code == 200
        assert other.get(path + '/audit', headers=headers('a')).status_code == 200
        with ThreadPoolExecutor(max_workers=4) as pool:
            responses = pool.map(lambda c: c.get(path, headers=headers('a')), [client, other] * 4)
            assert all(response.status_code == 200 for response in responses)
        settings = other.patch('/system/test/sessions/a/settings', json={'at_risk_threshold_days': 10})
        assert settings.status_code == 200
        assert '_source_line_hits' not in settings.json()
        assert '_source_line_hits' not in snap(client, 'a')['run']
        app.state.store.merge_coverage('b', 'other-revision', {'system.py:1'})
        assert code(other, 'a') == expected
        assert code(other, 'b')['covered'] == 0


@pytest.mark.parametrize('payload', [{}, {'session_id': ''}, {'session_id': 's', 'setup': None},
    {'session_id': 's', 'setup': {'test_now': 'invalid'}},
    {'session_id': 's', 'setup': {'test_now': '2026-10-05T10:00:00'}},
    {'session_id': 's', 'setup': {'registrant_type': 'invalid'}}])
def test_invalid_setup_is_not_ready(client, payload):
    response = client.post('/system/test/setup', json=payload)
    assert response.status_code == 400 and response.json()['source'] == 'system'
    assert client.get('/system/test/report?session_id=s').status_code == 404


def test_cross_session_incident_and_evidence_isolation(client):
    setup(client, 'a')
    setup(client, 'b')
    a, e, data = prepared(client, 'a')
    b, _, bdata = prepared(client, 'b')
    response = client.get('/system/incidents/' + a['incident_id'], headers=headers('b'))
    assert response.status_code == 404
    before = snap(client, 'b')
    response = client.post('/system/incidents/' + b['incident_id'] + '/determination', headers=headers('b'),
                           json={**bdata, 'evidence_refs': [e['evidence_id']]})
    assert response.status_code == 400 and response.json()['field'] == 'evidence_refs'
    assert snap(client, 'b') == before


@pytest.mark.parametrize('registrant,decision,form,due', [('Domestic','Material','8-K Item 1.05','2026-10-09'),
    ('FPI','Material','6-K',None), ('Domestic','NotMaterial',None,None), ('FPI','NotMaterial',None,None)])
def test_human_determination_forms_and_version(client, registrant, decision, form, due):
    setup(client, registrant=registrant)
    i, e, data = prepared(client)
    assert client.get('/system/incidents/' + i['incident_id'], headers=headers()).json()['version'] == 1
    response = client.post('/system/incidents/' + i['incident_id'] + '/determination',
                           headers=headers(), json={**data, 'decision': decision})
    assert response.status_code == 200
    result = response.json()
    validate('Incident', result)
    assert result['required_form'] == form and result['due_date'] == due and result['flags'] == []
    assert result['version'] == 2 and result['determination']['recorded_by'] == 'human-approver'


def test_validation_precedence(client):
    setup(client)
    path = '/system/incidents/missing/determination'
    response = client.post(path, content='{', headers={})
    assert response.status_code == 400 and response.json()['field'] == 'X-User-Id'
    response = client.post(path, content='{', headers=headers('unknown', 'Board'))
    assert response.status_code == 404
    response = client.post(path, content='{', headers=headers(role='Board'))
    assert response.status_code == 403
    response = client.post(path, content='{', headers=headers())
    assert response.status_code == 404
    i = create(client)
    response = client.post('/system/incidents/' + i['incident_id'] + '/determination', content='{', headers=headers())
    assert response.status_code == 400 and response.json()['field'] == 'body'


def test_unknown_role_is_validation_error_before_session_lookup(client):
    setup(client)
    i = create(client)
    before = snap(client)
    for sid in ('test-session', 'unknown-session'):
        response = client.post('/system/incidents', headers=headers(sid, 'Auditor'),
                               json={'title': 'Synthetic incident', 'discovery_date': '2026-10-01'})
        assert response.status_code == 400
        assert response.json()['error'] == 'VALIDATION_ERROR' and response.json()['field'] == 'X-User-Role'
    response = client.get('/system/incidents/' + i['incident_id'], headers=headers(role='auditor'))
    assert response.status_code == 400
    assert snap(client) == before


def test_database_audit_is_append_only_and_persistent(client, app):
    setup(client)
    create(client)
    before = snap(client)
    for sql in ['UPDATE audit SET data=\'{}\'', 'DELETE FROM audit']:
        with pytest.raises(sqlite3.IntegrityError):
            with app.state.store.transaction() as db:
                db.execute(sql)
    assert snap(client) == before
    from tracer.store import Store
    other = Store(app.state.store.path)
    with other.transaction() as db:
        assert other.snapshot(db, 'test-session') == before


def test_clock_extension_fixed_registrant_and_atomic_errors(client):
    setup(client)
    before = snap(client)
    response = client.patch('/system/test/sessions/test-session/settings', json={'registrant_type': 'FPI', 'test_now': '2027-01-01T00:00:00Z'})
    assert response.status_code == 400 and snap(client) == before
    response = client.patch('/system/test/sessions/test-session/settings', json={'test_now': '2026-10-07T12:00:00Z'})
    assert response.status_code == 200
    assert response.json()['test_now'] == '2026-10-07T12:00:00Z'
    assert client.patch('/system/test/sessions/missing/settings', json={}).status_code == 404


def test_source_mismatch_and_empty_batch_no_partial_writes(client):
    setup(client)
    i = create(client)
    before = snap(client)
    for body in [{'source': 'siem', 'items': [{'ticket_id':'T','summary':'x','created_at':'2026-10-01T00:00:00Z'}]},
                 {'source': 'ticketing', 'items': []}]:
        response = client.post('/system/incidents/' + i['incident_id'] + '/evidence/import', headers=headers(), json=body)
        assert response.status_code == 400 and response.json()['field']
        assert snap(client) == before


def test_stale_version_rejected_then_reload_succeeds(client):
    setup(client)
    i, e, data = prepared(client)
    base = '/system/incidents/' + i['incident_id']
    assert client.post(base + '/determination', headers=headers(), json=data).status_code == 200
    assert client.post(base + '/transitions', headers=headers(), json={'to':'DisclosureDelayed','version':2}).status_code == 200
    before = snap(client)
    response = client.post(base + '/transitions', headers=headers(), json={'to':'DeterminedMaterial','version':2})
    assert response.status_code == 409 and response.json()['error'] == 'STALE_VERSION'
    assert 'reload' in response.json()['message']
    assert snap(client) == before
    response = client.post(base + '/transitions', headers=headers(), json={'to':'DeterminedMaterial','version':3})
    assert response.status_code == 200 and response.json()['version'] == 4
    assert 'REQ-21' in snap(client)['run']['implemented_optional']


def test_concurrent_determination_has_one_winner(client):
    setup(client)
    i, e, data = prepared(client)
    path = '/system/incidents/' + i['incident_id'] + '/determination'
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: client.post(path, headers=headers(), json=data), range(2)))
    assert sorted(r.status_code for r in results) == [200,409]
    entries = client.get('/system/incidents/' + i['incident_id'] + '/audit', headers=headers()).json()['entries']
    assert [e['action'] for e in entries].count('record_determination') == 1


@pytest.mark.parametrize('path', ['/system/openapi.json','/tester/openapi.json'])
def test_openapi_has_valid_json_schemas(client, path):
    spec = client.get(path).json()
    assert spec['openapi'] in {'3.1.0','3.1.1'}
    for schema in spec['components']['schemas'].values():
        Draft202012Validator.check_schema(schema)


@pytest.mark.parametrize('role,status', [('Responder', 403), ('Board', 403), ('DisclosureApprover', 405)])
def test_replace_and_delete_refusals_follow_role_rule(client, role, status):
    setup(client)
    i, e, data = prepared(client)
    base = '/system/incidents/' + i['incident_id']
    before = snap(client)
    for method, path in [('PUT', base), ('DELETE', base), ('DELETE', base + '/evidence/' + e['evidence_id']),
                         ('PUT', base + '/audit'), ('PATCH', base + '/audit'), ('DELETE', base + '/audit')]:
        response = client.request(method, path, headers=headers(role=role), json={})
        assert response.status_code == status, (method, path, response.text)
        assert response.json()['error'] == ('FORBIDDEN_ROLE' if status == 403 else 'METHOD_NOT_ALLOWED')
    assert snap(client) == before
