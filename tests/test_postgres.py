"""Real PostgreSQL checks. CI provides an isolated database, never production."""
import os
import uuid
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
from conftest import in_app
from fastapi.testclient import TestClient

from tracer.app import create_app
from tracer.store import Store

URL = os.environ.get('TRACER_TEST_DATABASE_URL')
pytestmark = pytest.mark.skipif(not URL, reason='Requires isolated TRACER_TEST_DATABASE_URL')


def test_postgres_suite_permissions_and_persistence():
    import psycopg
    box = {}
    def factory(target):
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=box['app']),
                                 base_url=target.rstrip('/') + '/', timeout=10)
    box['app'] = create_app(URL, client_factory=factory, llm_client_factory=in_app(box))
    with TestClient(box['app']) as client:
        sid = client.post('/tester/test/setup', json={'target_url': 'http://testserver/system'}).json()['session_id']
        result = client.post('/tester/test/run', json={'session_id': sid})
        assert result.status_code == 200, result.text
        # Every nice-to-have is built, so only the "answers 501 when not built" checks skip.
        assert all(r['outcome'] == ('skip' if r['test_id'].startswith('T-OPTIONAL-') else 'pass')
                   for r in result.json()['results']), result.text
        assert client.get('/tester/test/report', params={'session_id': sid}).json() == result.json()
    with TestClient(create_app(URL)) as other_client:
        code = other_client.get('/system/test/report', params={'session_id': sid}).json()['coverage']['code']
        assert 0 < code['covered'] <= code['total']
        assert code == result.json()['coverage']['code']
    other = Store(URL)
    with other.transaction() as db:
        original = db.execute('SELECT report FROM tester_sessions WHERE id=?', (sid,)).fetchone()['report']
        assert original
    for statement in ["UPDATE audit SET data='{}'", 'DELETE FROM audit', 'TRUNCATE audit',
                      'DELETE FROM incidents', 'TRUNCATE incidents',
                      'CREATE TABLE tracer.forbidden (id INTEGER)',
                      'CREATE TABLE public.forbidden (id INTEGER)',
                      'UPDATE schema_migrations SET version=2',
                      "UPDATE tester_sessions SET report='{}' WHERE id=%s"]:
        with pytest.raises(psycopg.Error):
            with other.connect() as conn:
                conn.execute(statement, (sid,) if '%s' in statement else None)
    with other.transaction() as db:
        assert db.execute('SELECT report FROM tester_sessions WHERE id=?', (sid,)).fetchone()['report'] == original


def test_postgres_rollback():
    store = Store(URL)
    sid = uuid.uuid4().hex
    with pytest.raises(RuntimeError):
        with store.transaction() as db:
            db.execute('INSERT INTO runs VALUES(?,?)', (sid, '{}'))
            raise RuntimeError('simulated failure')
    with store.transaction() as db:
        assert Store.run(db, sid) is None


def test_postgres_duplicate_setup_across_instances():
    sid = uuid.uuid4().hex
    def setup_instance(_):
        with TestClient(create_app(URL)) as client:
            return client.post('/system/test/setup', json={'session_id': sid, 'setup': {}}).status_code
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(setup_instance, range(2))) == [201, 409]
