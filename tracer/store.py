"""SQLite adapter. Mutations and their audit entries share a transaction."""
import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path


class Store:
    def __init__(self, path):
        self.path = str(path)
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
        db = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        db.row_factory = sqlite3.Row
        return db

    @contextmanager
    def transaction(self):
        db = self.connect()
        try:
            db.execute('BEGIN IMMEDIATE')
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    @staticmethod
    def run(db, sid):
        row = db.execute('SELECT data FROM runs WHERE id=?', (sid,)).fetchone()
        return json.loads(row['data']) if row else None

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
        return {
            'run': Store.run(db, sid),
            'incidents': [json.loads(r['data']) for r in db.execute(
                'SELECT data FROM incidents WHERE run_id=? ORDER BY id', (sid,))],
            'groups': [],
            'audit': [json.loads(r['data']) for r in db.execute(
                'SELECT data FROM audit WHERE run_id=? ORDER BY seq', (sid,))],
        }
