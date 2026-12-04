"""SQLite development storage and PostgreSQL deployment storage."""
import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path


_COVERAGE_KEY = '_source_line_hits'


class Store:
    def __init__(self, path):
        self.path = str(path)
        self.postgres = self.path.startswith(('postgresql://', 'postgres://'))
        if self.postgres:
            # Schema changes belong to the owner-only setup command, never runtime.
            return
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.executescript('''
              PRAGMA journal_mode=WAL;
              CREATE TABLE IF NOT EXISTS runs (id TEXT PRIMARY KEY, data TEXT NOT NULL);
              CREATE TABLE IF NOT EXISTS incidents (
                run_id TEXT NOT NULL, id TEXT NOT NULL, data TEXT NOT NULL,
                PRIMARY KEY(run_id,id));
              CREATE TABLE IF NOT EXISTS audit (
                seq INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL,
                incident_id TEXT NOT NULL, data TEXT NOT NULL);
              CREATE TRIGGER IF NOT EXISTS audit_no_update BEFORE UPDATE ON audit
                BEGIN SELECT RAISE(ABORT,'Audit entries are append-only'); END;
              CREATE TRIGGER IF NOT EXISTS audit_no_delete BEFORE DELETE ON audit
                BEGIN SELECT RAISE(ABORT,'Audit entries are append-only'); END;
              CREATE TABLE IF NOT EXISTS tester_sessions (
                id TEXT PRIMARY KEY, target TEXT NOT NULL, status TEXT NOT NULL,
                report TEXT);
            ''')

    def connect(self):
        if self.postgres:
            import psycopg
            from psycopg.rows import dict_row
            return psycopg.connect(self.path, row_factory=dict_row, connect_timeout=10,
                                   options='-c search_path=tracer,pg_catalog -c statement_timeout=10000')
        db = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        db.row_factory = sqlite3.Row
        return db

    @contextmanager
    def transaction(self):
        db = self.connect()
        try:
            if self.postgres:
                # Same serialization guarantee as SQLite BEGIN IMMEDIATE, across
                # processes/instances. Held only for short DB operations, never HTTP.
                db.execute('SELECT pg_advisory_xact_lock(3086110)')
                yield PostgresTransaction(db)
            else:
                db.execute('BEGIN IMMEDIATE')
                yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def check(self):
        with self.transaction() as db:
            db.execute('SELECT id FROM runs LIMIT 1').fetchone()

    @staticmethod
    def _run_data(db, sid):
        row = db.execute('SELECT data FROM runs WHERE id=?', (sid,)).fetchone()
        return json.loads(row['data']) if row else None

    @staticmethod
    def run(db, sid):
        run = Store._run_data(db, sid)
        if run is not None:
            run.pop(_COVERAGE_KEY, None)
        return run

    @staticmethod
    def update_run_settings(db, sid, settings):
        run = Store._run_data(db, sid)
        run.update(settings)
        db.execute('UPDATE runs SET data=? WHERE id=?', (json.dumps(run), sid))
        run.pop(_COVERAGE_KEY, None)
        return run

    @staticmethod
    def coverage_lines(db, sid, revision):
        run = Store._run_data(db, sid)
        if run is None:
            return None
        return run.get(_COVERAGE_KEY, {}).get(revision, [])

    def merge_coverage(self, sid, revision, hits):
        # The transaction lock serializes this read/union/write across instances.
        with self.transaction() as db:
            run = self._run_data(db, sid)
            if run is None:
                return
            revisions = run.setdefault(_COVERAGE_KEY, {})
            previous = set(revisions.get(revision, []))
            if not hits.issubset(previous):
                revisions[revision] = sorted(previous | hits)
                db.execute('UPDATE runs SET data=? WHERE id=?', (json.dumps(run), sid))

    @staticmethod
    def incident(db, sid, iid):
        row = db.execute('SELECT data FROM incidents WHERE run_id=? AND id=?', (sid, iid)).fetchone()
        return json.loads(row['data']) if row else None

    @staticmethod
    def save_incident(db, sid, incident):
        db.execute('INSERT INTO incidents VALUES(?,?,?) ON CONFLICT(run_id,id) DO UPDATE SET data=excluded.data',
                   (sid, incident['incident_id'], json.dumps(incident)))

    @staticmethod
    def snapshot(db, sid):
        incidents = [json.loads(r['data']) for r in db.execute(
            'SELECT data FROM incidents WHERE run_id=? ORDER BY id', (sid,))]
        # Groups are derived from members' group_id, so they never drift from the incidents.
        groups = {}
        for incident in incidents:
            if incident.get('group_id'):
                groups.setdefault(incident['group_id'], []).append(incident['incident_id'])
        return {
            'run': Store.run(db, sid),
            'incidents': incidents,
            'groups': [{'group_id': g, 'incident_ids': ids} for g, ids in sorted(groups.items())],
            'audit': [json.loads(r['data']) for r in db.execute(
                'SELECT data FROM audit WHERE run_id=? ORDER BY seq', (sid,))],
        }


class PostgresTransaction:
    """Translate this adapter's fixed SQL placeholders; values remain parameterized."""

    def __init__(self, connection):
        self.connection = connection

    def execute(self, statement, params=()):
        return self.connection.execute(statement.replace('?', '%s'), params)
