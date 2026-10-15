"""Owner-only, versioned PostgreSQL setup and application privilege verification.

Run: python scripts/setup_db.py [--check-only]
Reads ADMIN_DATABASE_URL and DATABASE_URL from the environment. Does not load .env.
Use a dedicated database. Existing app-role memberships/ownership cause failure;
the script never silently changes unrelated roles or deletes project data.
"""
import argparse
import os
import sys

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict

GRANTS = {'runs': {'SELECT', 'INSERT', 'UPDATE'},
          'incidents': {'SELECT', 'INSERT', 'UPDATE'},
          'audit': {'SELECT', 'INSERT'},
          'tester_sessions': {'SELECT', 'INSERT', 'UPDATE'}}
PRIVILEGES = ('SELECT', 'INSERT', 'UPDATE', 'DELETE', 'TRUNCATE', 'REFERENCES', 'TRIGGER')

SCHEMA_V1 = '''
CREATE TABLE tracer.runs (id TEXT PRIMARY KEY, data TEXT NOT NULL);
CREATE TABLE tracer.incidents (
    run_id TEXT NOT NULL REFERENCES tracer.runs(id), id TEXT NOT NULL,
    data TEXT NOT NULL, PRIMARY KEY(run_id,id));
CREATE TABLE tracer.audit (
    seq BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    run_id TEXT NOT NULL, incident_id TEXT NOT NULL, data TEXT NOT NULL,
    FOREIGN KEY(run_id,incident_id) REFERENCES tracer.incidents(run_id,id));
CREATE TABLE tracer.tester_sessions (
    id TEXT PRIMARY KEY, target TEXT NOT NULL, status TEXT NOT NULL
    CHECK(status IN ('ready','running','complete','aborted')), report TEXT);
CREATE FUNCTION tracer.protect_audit() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN RAISE EXCEPTION 'Audit entries are append-only'; END $$;
CREATE TRIGGER audit_append_only BEFORE UPDATE OR DELETE OR TRUNCATE ON tracer.audit
    FOR EACH STATEMENT EXECUTE FUNCTION tracer.protect_audit();
CREATE FUNCTION tracer.protect_final_report() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF OLD.status IN ('complete','aborted') THEN
        RAISE EXCEPTION 'Finalized tester sessions are immutable';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER tester_final_immutable BEFORE UPDATE ON tracer.tester_sessions
    FOR EACH ROW EXECUTE FUNCTION tracer.protect_final_report();
'''


def verify(conn, role):
    attrs = conn.execute('SELECT rolsuper, rolcreatedb, rolcreaterole, rolreplication, '
                         'rolbypassrls FROM pg_roles WHERE rolname=%s', (role,)).fetchone()
    if attrs is None or any(attrs):
        raise ValueError('App role is missing or has privileged role attributes')
    if conn.execute('SELECT 1 FROM pg_auth_members m JOIN pg_roles r ON r.oid=m.member '
                    'WHERE r.rolname=%s', (role,)).fetchone():
        raise ValueError('App role must have no inherited role memberships')
    if conn.execute('SELECT 1 FROM pg_database WHERE datname=current_database() '
                    'AND datdba=(SELECT oid FROM pg_roles WHERE rolname=%s)', (role,)).fetchone():
        raise ValueError('App role must not own the database')
    for schema in ('tracer', 'public'):
        if conn.execute('SELECT has_schema_privilege(%s,%s,\'CREATE\')', (role, schema)).fetchone()[0]:
            raise ValueError(f'App role must not CREATE in {schema}')
    for table, allowed in GRANTS.items():
        for privilege in PRIVILEGES:
            actual = conn.execute('SELECT has_table_privilege(%s,%s,%s)',
                                  (role, 'tracer.' + table, privilege)).fetchone()[0]
            if actual != (privilege in allowed):
                raise ValueError(f'Unexpected privilege: {table} {privilege}')
        if conn.execute('SELECT 1 FROM pg_tables WHERE schemaname=\'tracer\' '
                        'AND tablename=%s AND tableowner=%s', (table, role)).fetchone():
            raise ValueError('App role must not own application tables')
    if conn.execute('SELECT has_table_privilege(%s,\'tracer.schema_migrations\',\'UPDATE\')',
                    (role,)).fetchone()[0]:
        raise ValueError('App role must not modify schema versions')


def setup(admin_url, app_url, check_only=False):
    app = conninfo_to_dict(app_url)
    role, password = app.get('user'), app.get('password')
    if not role or not password:
        raise ValueError('DATABASE_URL must specify an app user and password')
    with psycopg.connect(admin_url, connect_timeout=10) as conn:
        owner = conn.execute('SELECT current_user').fetchone()[0]
        if role == owner:
            raise ValueError('Admin and app must use distinct roles')
        conn.execute('SELECT pg_advisory_xact_lock(3086110)')
        if not check_only:
            exists = conn.execute('SELECT 1 FROM pg_roles WHERE rolname=%s', (role,)).fetchone()
            if not exists:
                conn.execute(sql.SQL('CREATE ROLE {} LOGIN PASSWORD {}').format(
                    sql.Identifier(role), sql.Literal(password)))
            conn.execute('CREATE SCHEMA IF NOT EXISTS tracer')
            conn.execute('CREATE TABLE IF NOT EXISTS tracer.schema_migrations '
                         '(version INTEGER PRIMARY KEY)')
            versions = [r[0] for r in conn.execute('SELECT version FROM tracer.schema_migrations')]
            if not versions:
                conn.execute(SCHEMA_V1)
                conn.execute('INSERT INTO tracer.schema_migrations VALUES (1)')
            elif versions != [1]:
                raise ValueError('Unsupported schema version; use a reviewed migration')
            conn.execute('REVOKE CREATE ON SCHEMA public FROM PUBLIC')
            for schema in ('public', 'tracer'):
                conn.execute(sql.SQL('REVOKE CREATE ON SCHEMA {} FROM {}').format(
                    sql.Identifier(schema), sql.Identifier(role)))
            conn.execute('REVOKE ALL ON SCHEMA tracer FROM PUBLIC')
            conn.execute(sql.SQL('GRANT USAGE ON SCHEMA tracer TO {}').format(sql.Identifier(role)))
            conn.execute(sql.SQL('REVOKE ALL ON ALL TABLES IN SCHEMA tracer FROM PUBLIC, {}').format(
                sql.Identifier(role)))
            conn.execute(sql.SQL('REVOKE ALL ON ALL SEQUENCES IN SCHEMA tracer FROM PUBLIC, {}').format(
                sql.Identifier(role)))
            for table, grants in GRANTS.items():
                conn.execute(sql.SQL('GRANT {} ON tracer.{} TO {}').format(
                    sql.SQL(', '.join(sorted(grants))), sql.Identifier(table), sql.Identifier(role)))
            conn.execute(sql.SQL('GRANT USAGE ON SEQUENCE tracer.audit_seq_seq TO {}').format(
                sql.Identifier(role)))
            conn.execute('REVOKE EXECUTE ON ALL FUNCTIONS IN SCHEMA tracer FROM PUBLIC')
        verify(conn, role)
        fingerprint = conn.execute('SELECT current_database(), '
                                   '(SELECT oid FROM pg_namespace WHERE nspname=\'tracer\')').fetchone()
    # Verify app credentials reach the schema just configured, after DDL commits.
    with psycopg.connect(app_url, connect_timeout=10) as conn:
        actual = conn.execute('SELECT current_database(), '
                              '(SELECT oid FROM pg_namespace WHERE nspname=\'tracer\')').fetchone()
        if actual != fingerprint:
            raise ValueError('App connection reaches a different database/schema')
        verify(conn, role)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check-only', action='store_true')
    args = parser.parse_args()
    try:
        setup(os.environ['ADMIN_DATABASE_URL'], os.environ['DATABASE_URL'], args.check_only)
    except (KeyError, ValueError, psycopg.Error) as exc:
        # Never print DSNs, passwords, or server exception messages containing SQL.
        print(f'Database setup/check failed ({type(exc).__name__}); verify configuration and role privileges.',
              file=sys.stderr)
        return 1
    print('PostgreSQL schema v1 and restricted application permissions verified.')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
