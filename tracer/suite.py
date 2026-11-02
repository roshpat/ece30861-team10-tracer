"""Black-box Phase 4 suite; only the target URL changes across teams.

Each case method runs a group of named checks. Every check is reported as its own
result, so one failed check never hides the outcome of the checks after it.
"""
import json
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone

import httpx

from .validation import ORIGINAL, ROOT, APIError, validate

STATES = ORIGINAL['components']['schemas']['State']['enum']


def instant(value):
    # The contract only requires RFC 3339 date-time, so 'Z' and '+00:00' name the same instant.
    return datetime.fromisoformat(value.replace('Z', '+00:00'))
COMPONENTS = ['session_control', 'incident_storage', 'evidence_ingestion', 'workflow', 'deadlines',
              'filings', 'audit']
SYSTEM_ACS = ['AC-01', 'AC-02', 'AC-03', 'AC-06', 'AC-07', 'AC-08', 'AC-09', 'AC-10', 'AC-11', 'AC-12',
              'AC-13', 'AC-14', 'AC-15', 'AC-20', 'AC-22', 'AC-23']
DEFAULT_NOW = '2026-10-05T15:00:00Z'
ACCESSION = '0001234567-26-000123'
# Section 3.2.1 edges and the only operation allowed to perform each; every other pair is a 409.
EDGES = {('UnderAssessment', 'DeterminedMaterial'): 'determination',
         ('UnderAssessment', 'DeterminedNotMaterial'): 'determination',
         ('DeterminedMaterial', 'DisclosureRecorded'): 'filings',
         ('DisclosureDelayed', 'DisclosureRecorded'): 'filings',
         ('AmendmentPending', 'DisclosureRecorded'): 'filings',
         ('DeterminedMaterial', 'DisclosureDelayed'): 'transitions',
         ('DisclosureDelayed', 'DeterminedMaterial'): 'transitions',
         ('DeterminedNotMaterial', 'Closed'): 'transitions',
         ('DisclosureRecorded', 'AmendmentPending'): 'transitions',
         ('DisclosureRecorded', 'Closed'): 'transitions'}
# AC-11 fixed examples: determination date -> 8-K due date.
DUE_DATES = [('2026-10-05', '2026-10-09'), ('2026-10-03', '2026-10-08'), ('2026-10-08', '2026-10-15'),
             ('2026-11-09', '2026-11-16'), ('2026-11-24', '2026-12-01'), ('2026-12-23', '2026-12-30'),
             ('2027-06-17', '2027-06-24')]
ROLES = ['Responder', 'Board', 'DisclosureApprover']
HEADERS = ['X-User-Id', 'X-User-Role', 'X-Test-Run']
DETERMINATION_FIELDS = ['decision', 'determination_date', 'rationale', 'evidence_refs', 'version']
FILING_FIELDS = ['form_type', 'filing_date', 'accession_number', 'version']
AC09_TARGETS = ['DeterminedMaterial', 'DeterminedNotMaterial', 'UnderAssessment']
# Replace/delete refusals (REQ-22): method and record kind.
REFUSALS = [('PUT', 'incident'), ('DELETE', 'incident'), ('DELETE', 'evidence'),
            ('PUT', 'audit'), ('PATCH', 'audit'), ('DELETE', 'audit')]
AC20_CASES = ['missing-title', 'missing-discovery_date', 'future-discovery', 'determination-before-discovery',
              'determination-after-today', 'determination-on-discovery', 'determination-today',
              'import-no-partial-write']


class SkipTest(Exception):
    """The target reports that an optional requirement under test is not built."""


class TargetError(Exception):
    def __init__(self, message, source='system'):
        super().__init__(message)
        self.source = source


def outcome(exc):
    """Map a check's exception to its reported result; None means a tester defect (abort)."""
    if isinstance(exc, SkipTest):
        return {'outcome': 'skip', 'message': str(exc)}
    if isinstance(exc, AssertionError):
        return {'outcome': 'fail', 'message': str(exc) or 'Assertion did not match.'}
    if isinstance(exc, APIError):
        return {'outcome': 'fail', 'message': 'Response schema mismatch: ' + exc.body['message']}
    if isinstance(exc, TargetError):
        return {'outcome': 'error', 'source': exc.source, 'message': str(exc)}
    if isinstance(exc, httpx.RequestError):
        return {'outcome': 'error', 'source': 'communication',
                'message': type(exc).__name__ + ': no target response was available.'}
    return None


class Suite:
    def __init__(self, client, sid):
        self.client, self.sid = client, sid
        self.components, self.acs = set(), set()
        self.results = []

    def record(self, test_id, result):
        if test_id not in PLANNED or any(r['test_id'] == test_id for r in self.results):
            raise ValueError(f'Check {test_id} is not planned or was already recorded')
        self.results.append({'test_id': test_id, **result})

    @asynccontextmanager
    async def check(self, test_id):
        """Run one named check; its failure is recorded and the case continues."""
        try:
            yield
        except Exception as exc:
            result = outcome(exc)
            if result is None:
                raise
            self.record(test_id, result)
        else:
            self.record(test_id, {'outcome': 'pass', 'message': 'All expected checks passed.'})

    async def setup(self, ids, awaitable):
        """Prepare data shared by several checks; on failure report it on each of them."""
        try:
            return await awaitable
        except Exception as exc:
            result = outcome(exc)
            if result is None:
                raise
            for test_id in ids:
                self.record(test_id, {**result, 'message': 'Setup failed: ' + result['message']})
            return None

    async def call(self, method, path, payload=None, status=200, role='DisclosureApprover', code=None,
                   run=None, headers=None):
        h = {'X-Test-Run': run or self.sid, 'X-User-Id': 'tester-user', 'X-User-Role': role}
        if headers is not None:
            h = headers
        kwargs = {'headers': h}
        if payload is not None:
            kwargs['json'] = payload
        response = await self.client.request(method, path.lstrip('/'), **kwargs)
        allowed = status if isinstance(status, tuple) else (status,)
        if response.status_code == 501 and 501 not in allowed:
            # A deliberate NOT_IMPLEMENTED answer is a missing capability, not a target crash.
            raise AssertionError(f'{method} {path}: operation not implemented by target (501)')
        if '/evidence/' in path:
            self.components.add('evidence_ingestion')
        elif path.endswith(('/determination', '/transitions')):
            self.components.add('workflow')
        elif path.endswith('/filings'):
            self.components.add('filings')
        elif path.endswith('/audit'):
            self.components.add('audit')
        if response.status_code >= 500 and response.status_code not in allowed:
            raise TargetError(f'{method} {path}: target returned unexpected {response.status_code}')
        assert response.status_code in allowed, f'{method} {path}: expected {status}, got {response.status_code}: {response.text[:250]}'
        try:
            body = response.json()
        except ValueError:
            raise TargetError(f'{method} {path}: target did not return JSON')
        if code:
            assert body.get('error') == code, f'Expected {code}, received {body}'
        if response.status_code < 400 and path.startswith('/incidents'):
            self.components.add('incident_storage')
        return body

    async def create(self, run=None):
        return await self.call('POST', '/incidents', {'title': 'Synthetic classroom incident',
                              'discovery_date': '2026-10-01'}, status=201, role='Responder', run=run)

    async def imported(self, incident, run=None):
        payload = json.loads((ROOT / 'fixtures/ticketing.json').read_text())
        payload['items'] = payload['items'][:1]
        result = await self.call('POST', f"/incidents/{incident['incident_id']}/evidence/import",
                                 payload, status=201, role='Responder', run=run)
        self.components.add('evidence_ingestion')
        return result['evidence'][0]

    def determination(self, evidence, version=1, decision='Material'):
        return {'decision': decision, 'determination_date': '2026-10-05',
                'rationale': 'Decision recorded by the human approver for testing.',
                'evidence_refs': [evidence['evidence_id']], 'version': version}

    def filing(self, incident, **changes):
        return {'form_type': incident['required_form'], 'filing_date': '2026-10-05',
                'accession_number': ACCESSION, 'version': incident['version'], **changes}

    def amendment(self, incident, when='2026-10-05'):
        return {'to': 'AmendmentPending', 'info_available_date': when, 'elements': ['impact'],
                'version': incident['version']}

    async def prepared(self, state='UnderAssessment', run=None):
        i = await self.create(run)
        e = await self.imported(i, run)
        if state == 'UnderAssessment':
            return i, e
        base = f"/incidents/{i['incident_id']}"
        decision = 'NotMaterial' if state in {'DeterminedNotMaterial', 'Closed'} else 'Material'
        i = await self.call('POST', base + '/determination', self.determination(e, decision=decision), run=run)
        if state in {'DisclosureDelayed', 'Closed'}:
            i = await self.call('POST', base + '/transitions', {'to': state, 'version': i['version']}, run=run)
        if state in {'DisclosureRecorded', 'AmendmentPending'}:
            i = await self.call('POST', base + '/filings', self.filing(i, unavailable_elements=['impact']),
                                status=201, run=run)
        if state == 'AmendmentPending':
            i = await self.call('POST', base + '/transitions', self.amendment(i), run=run)
        return i, e

    async def clock(self, when=DEFAULT_NOW, run=None, **extra):
        """Move a session's test clock through the pod's settings extension."""
        response = await self.client.patch(f'test/sessions/{run or self.sid}/settings',
                                           json={'test_now': when, **extra})
        if response.status_code in {404, 405, 501}:
            raise SkipTest(f'Target has no test clock control (settings PATCH returned {response.status_code})')
        if response.status_code != 200:
            raise TargetError(f'Settings PATCH returned unexpected {response.status_code}')

    async def optional_built(self, req):
        if req not in (await self.snapshot())['run'].get('implemented_optional', []):
            raise SkipTest(f'Target does not list {req} in implemented_optional')

    async def snapshot(self):
        return await self.call('GET', f'/test/report/{self.sid}')

    async def unchanged(self, method, path, body, status=400, code='VALIDATION_ERROR', role='DisclosureApprover'):
        before = await self.snapshot()
        result = await self.call(method, path, body, status=status, code=code, role=role)
        assert await self.snapshot() == before, f'{method} {path}: rejected request changed stored data'
        return result

    async def ac01(self):
        async with self.check('T-AC01'):
            ids = set()
            for _ in range(100):
                i = await self.create()
                validate('Incident', i)
                assert i['incident_id'] not in ids, f"duplicate incident_id {i['incident_id']}"
                ids.add(i['incident_id'])
                assert i['discovery_date'] == '2026-10-01' and i['state'] == 'UnderAssessment' and i['version'] == 1, \
                    f"stored values differ: {i['discovery_date']}, {i['state']}, version {i['version']}"
            assert len(ids) == 100

    async def ac02(self):
        async with self.check('T-AC02'):
            i = await self.create()
            start = datetime.now(timezone.utc)
            e = await self.imported(i)
            end = datetime.now(timezone.utc)
            validate('EvidenceItem', e)
            actual = instant(e['imported_at'])
            assert start.timestamp() - 5 <= actual.timestamp() <= end.timestamp() + 5, f"imported_at {e['imported_at']}"
            assert e['source'] == 'ticketing' and e['imported_by'] == 'tester-user', f"source/imported_by {e}"
            got = await self.call('GET', f"/incidents/{i['incident_id']}")
            assert got['evidence'] == [e] and got['version'] == 1, 'evidence not retrievable unchanged'

    async def ac03(self):
        i = await self.create()
        imported = {}
        for source in ['ticketing', 'siem']:
            async with self.check(f'T-AC03-{source}'):
                fixture = json.loads((ROOT / f'fixtures/{source}.json').read_text())
                response = await self.call('POST', f"/incidents/{i['incident_id']}/evidence/import", fixture, status=201)
                imported[source] = response['evidence']
                assert len(response['evidence']) == 20, f"{len(response['evidence'])} of 20 items returned"
                for raw, e in zip(fixture['items'], response['evidence']):
                    validate('EvidenceItem', e)
                    assert e['source'] == source and e['incident_id'] == i['incident_id']
                    assert e['source_ref'] == raw['ticket_id' if source == 'ticketing' else 'alert_id']
                    assert e['summary'] == raw['summary' if source == 'ticketing' else 'rule_name']
                    assert instant(e['observed_at']) == instant(raw['created_at' if source == 'ticketing' else 'detected_at'])
        async with self.check('T-AC03-distinct-ids'):
            items = imported.get('ticketing', []) + imported.get('siem', [])
            assert len({e['evidence_id'] for e in items}) == 40, f"{len({e['evidence_id'] for e in items})} of 40 distinct"
        self.components.add('evidence_ingestion')

    async def ac06(self):
        for state in STATES:
            ids = [f'T-AC06-{state}-to-{to}' for to in STATES]
            # Rejections change nothing, so one probe incident per state serves every disallowed pair.
            prepared = await self.setup(ids, self.prepared(state))
            if prepared is None:
                continue
            probe, _ = prepared
            for to, test_id in zip(STATES, ids):
                async with self.check(test_id):
                    operation = EDGES.get((state, to))
                    if operation is None:
                        body = self.amendment(probe) if to == 'AmendmentPending' else {'to': to, 'version': probe['version']}
                        await self.unchanged('POST', f"/incidents/{probe['incident_id']}/transitions", body,
                                             status=409, code='INVALID_TRANSITION')
                        result = await self.call('GET', f"/incidents/{probe['incident_id']}")
                        assert result['state'] == state and result['version'] == probe['version']
                        continue
                    i, e = await self.prepared(state)
                    base = f"/incidents/{i['incident_id']}"
                    if operation == 'determination':
                        decision = 'Material' if to == 'DeterminedMaterial' else 'NotMaterial'
                        result = await self.call('POST', base + '/determination',
                                                 self.determination(e, version=i['version'], decision=decision))
                    elif operation == 'filings':
                        result = await self.call('POST', base + '/filings', self.filing(i), status=201)
                    else:
                        body = self.amendment(i) if to == 'AmendmentPending' else {'to': to, 'version': i['version']}
                        result = await self.call('POST', base + '/transitions', body)
                    assert result['state'] == to and result['version'] == i['version'] + 1, \
                        f"{state} -> {to}: got {result['state']} version {result['version']}"
        self.components.add('workflow')

    async def ac07(self):
        i, e = await self.prepared()
        other, other_e = await self.prepared()
        p = f"/incidents/{i['incident_id']}/determination"
        valid = self.determination(e)
        for field in DETERMINATION_FIELDS:
            async with self.check(f'T-AC07-missing-{field}'):
                error = await self.unchanged('POST', p, {k: v for k, v in valid.items() if k != field})
                assert error.get('field') == field, f'missing {field}: {error}'
        for test_id, refs in [('T-AC07-empty-evidence-refs', []), ('T-AC07-unknown-evidence-ref', ['missing-evidence']),
                              ('T-AC07-other-incident-evidence', [other_e['evidence_id']])]:
            async with self.check(test_id):
                error = await self.unchanged('POST', p, {**valid, 'evidence_refs': refs})
                assert error.get('field') == 'evidence_refs', f'evidence_refs {refs}: {error}'
        async with self.check('T-AC07-valid'):
            result = await self.call('POST', p, valid)
            # REQ-07 only; due dates and flags are checked by AC-11/AC-12.
            assert result['state'] == 'DeterminedMaterial', f"state {result['state']}"
            assert result['determination']['recorded_by'] == 'tester-user', f"recorded_by {result['determination']}"
            assert result['required_form'] == '8-K Item 1.05', f"required_form {result['required_form']}"
        async with self.check('T-AC07-second-determination'):
            current = await self.call('GET', f"/incidents/{i['incident_id']}")
            await self.unchanged('POST', p, {**valid, 'version': current['version']}, status=409, code='INVALID_TRANSITION')
        self.components.add('workflow')

    async def ac08(self):
        for role in ROLES:
            async with self.check(f'T-AC08-{role}'):
                i, e = await self.prepared()
                p = f"/incidents/{i['incident_id']}/determination"
                if role == 'DisclosureApprover':
                    await self.call('POST', p, self.determination(e), role=role)
                else:
                    await self.unchanged('POST', p, self.determination(e), status=403, code='FORBIDDEN_ROLE', role=role)
        self.components.add('workflow')

    async def ac09(self):
        incidents = [(await self.prepared())[0] for _ in range(10)]
        for to in AC09_TARGETS:
            async with self.check(f'T-AC09-API-to-{to}'):
                for i in incidents:
                    await self.unchanged('POST', f"/incidents/{i['incident_id']}/transitions", {'to': to, 'version': 1},
                                         status=409, code='INVALID_TRANSITION')
        async with self.check('T-AC09-API-determination-empty'):
            for i in incidents:
                result = await self.call('GET', f"/incidents/{i['incident_id']}")
                assert result['determination'] is None and result['state'] == 'UnderAssessment', \
                    f"{i['incident_id']}: {result['state']}, determination {result['determination']}"
        self.components.add('workflow')

    async def ac20(self):
        for name, bad, field in [('missing-title', {'discovery_date': '2026-10-01'}, 'title'),
                                 ('missing-discovery_date', {'title': 'test'}, 'discovery_date'),
                                 ('future-discovery', {'title': 'test', 'discovery_date': '2026-10-06'}, 'discovery_date')]:
            async with self.check(f'T-AC20-{name}'):
                result = await self.unchanged('POST', '/incidents', bad)
                assert result.get('field') == field, f'expected field {field}: {result}'
        for name, value in [('determination-before-discovery', '2026-09-30'), ('determination-after-today', '2026-10-06')]:
            async with self.check(f'T-AC20-{name}'):
                i, e = await self.prepared()
                result = await self.unchanged('POST', f"/incidents/{i['incident_id']}/determination",
                                              {**self.determination(e), 'determination_date': value})
                assert result.get('field') == 'determination_date', f'expected field determination_date: {result}'
        for name, value in [('determination-on-discovery', '2026-10-01'), ('determination-today', '2026-10-05')]:
            async with self.check(f'T-AC20-{name}'):
                i, e = await self.prepared()
                result = await self.call('POST', f"/incidents/{i['incident_id']}/determination",
                                         {**self.determination(e), 'determination_date': value})
                assert result['determination']['determination_date'] == value
        async with self.check('T-AC20-import-no-partial-write'):
            # A malformed final item must not store valid earlier items or audit entries.
            i = await self.create()
            fixture = json.loads((ROOT / 'fixtures/siem.json').read_text())
            del fixture['items'][-1]['severity']
            error = await self.unchanged('POST', f"/incidents/{i['incident_id']}/evidence/import", fixture)
            assert error.get('field') == 'items[19].severity', f'expected field items[19].severity: {error}'

    async def ac23(self):
        i = await self.create()
        for _ in range(7):
            e = await self.imported(i)
        i = await self.call('POST', f"/incidents/{i['incident_id']}/determination", self.determination(e))
        i = await self.call('POST', f"/incidents/{i['incident_id']}/transitions", {'to': 'DisclosureDelayed', 'version': i['version']})
        base = f"/incidents/{i['incident_id']}"
        async with self.check('T-AC23-API-audit-trail'):
            entries = (await self.call('GET', base + '/audit'))['entries']
            expected = ['create_incident'] + ['import_evidence'] * 7 + ['record_determination', 'transition']
            assert [e['action'] for e in entries] == expected, f"actions {[e['action'] for e in entries]}"
            assert len({e['entry_id'] for e in entries}) == 10
            for entry in entries:
                validate('AuditEntry', entry)
                assert entry['user_id'] == 'tester-user' and entry['target_id'] == i['incident_id']
            times = [instant(entry['timestamp']) for entry in entries]
            assert times == sorted(times), 'audit timestamps out of order'
            assert entries[-2]['before']['version'] == 1 and entries[-2]['after']['version'] == 2
            assert entries[-1]['before'] == {'state': 'DeterminedMaterial', 'version': 2}, f"before {entries[-1]['before']}"
            assert entries[-1]['after'] == {'state': 'DisclosureDelayed', 'version': 3}, f"after {entries[-1]['after']}"
        paths = {'incident': base, 'evidence': base + '/evidence/' + e['evidence_id'], 'audit': base + '/audit'}
        # Pod agreement: replace/delete is an approver-only operation, so other roles get 403 first.
        for role in ROLES:
            status, code = (405, 'METHOD_NOT_ALLOWED') if role == 'DisclosureApprover' else (403, 'FORBIDDEN_ROLE')
            for method, kind in REFUSALS:
                async with self.check(f'T-AC23-API-{method}-{kind}-as-{role}'):
                    await self.unchanged(method, paths[kind], {}, status=status, code=code, role=role)
        self.components.add('audit')

    async def ac10(self):
        await self.optional_built('REQ-09')
        await self.clock()  # Skips the whole case when the target has no clock control.
        try:
            i, e = await self.prepared()
            j = await self.create()
            base = f"/incidents/{i['incident_id']}"
            async with self.check('T-AC10-before-7-days'):
                await self.clock('2026-10-07T23:59:00Z')
                assert 'at_risk' not in (await self.call('GET', base))['flags'], 'at_risk before 7 days'
            async with self.check('T-AC10-after-7-days'):
                await self.clock('2026-10-08T00:01:00Z')
                assert 'at_risk' in (await self.call('GET', base))['flags'], 'no at_risk after 7 days'
            async with self.check('T-AC10-cleared-by-determination'):
                result = await self.call('POST', base + '/determination', self.determination(e))
                assert 'at_risk' not in result['flags'], 'at_risk kept after determination'
            async with self.check('T-AC10-before-3-days'):
                await self.clock('2026-10-03T23:59:00Z', at_risk_threshold_days=3)
                assert 'at_risk' not in (await self.call('GET', f"/incidents/{j['incident_id']}"))['flags'], \
                    'at_risk before 3-day threshold'
            async with self.check('T-AC10-after-3-days'):
                await self.clock('2026-10-04T00:01:00Z')
                assert 'at_risk' in (await self.call('GET', f"/incidents/{j['incident_id']}"))['flags'], \
                    'no at_risk after 3-day threshold'
            self.components.add('deadlines')
        finally:
            await self.clock(at_risk_threshold_days=7)

    async def ac11(self):
        await self.clock('2027-07-01T15:00:00Z')  # Skips the whole case when the target has no clock control.
        try:
            for start, due in DUE_DATES:
                async with self.check(f'T-AC11-{start}'):
                    i = await self.create()
                    e = await self.imported(i)
                    result = await self.call('POST', f"/incidents/{i['incident_id']}/determination",
                                             {**self.determination(e), 'determination_date': start})
                    assert result['due_date'] == due, f"{start}: expected {due}, got {result['due_date']}"
            self.components.add('deadlines')
        finally:
            await self.clock()

    async def ac12(self):
        await self.clock()  # Skips the whole case when the target has no clock control.
        try:
            i, e = await self.prepared('DeterminedMaterial')
            base = f"/incidents/{i['incident_id']}"
            async with self.check('T-AC12-due-date'):
                assert i['due_date'] == '2026-10-09' and i['flags'] == [], f"due {i['due_date']}, flags {i['flags']}"
            for day, expected, label in [('07', [], 'no-flag'), ('08', ['warning'], 'warning'),
                                         ('09', ['warning'], 'warning'), ('10', ['overdue'], 'overdue')]:
                async with self.check(f'T-AC12-2026-10-{day}-{label}'):
                    await self.clock(f'2026-10-{day}T15:00:00Z')
                    flags = (await self.call('GET', base))['flags']
                    assert flags == expected, f'2026-10-{day}: expected {expected}, got {flags}'
            async with self.check('T-AC12-filing-clears-flags'):
                current = await self.call('GET', base)
                result = await self.call('POST', base + '/filings', self.filing(current, filing_date='2026-10-09'), status=201)
                assert result['state'] == 'DisclosureRecorded' and result['flags'] == [], \
                    f"{result['state']}, flags {result['flags']}"
            self.components.add('deadlines')
        finally:
            await self.clock()

    async def ac13(self):
        # Registrant type is fixed per session, so FPI behavior needs a second session.
        fpi = self.sid + '-fpi'
        await self.call('POST', '/test/setup', {'session_id': fpi, 'setup': {
            'test_now': DEFAULT_NOW, 'registrant_type': 'FPI'}}, status=201)
        await self.clock(run=fpi)  # Skips the whole case when the target has no clock control.
        i, e = await self.prepared('DeterminedMaterial', run=fpi)
        base = f"/incidents/{i['incident_id']}"
        async with self.check('T-AC13-6k-no-due-date'):
            assert i['required_form'] == '6-K' and i['due_date'] is None and i['flags'] == [], \
                f"form {i['required_form']}, due {i['due_date']}, flags {i['flags']}"
        async with self.check('T-AC13-no-flags-after-30-days'):
            await self.clock('2026-11-04T15:00:00Z', run=fpi)
            flags = (await self.call('GET', base, run=fpi))['flags']
            assert flags == [], f'FPI incident flagged 30 days later: {flags}'
        async with self.check('T-AC13-home-date-required'):
            before = await self.call('GET', base, run=fpi)
            error = await self.call('POST', base + '/filings', self.filing(before), status=400,
                                    code='VALIDATION_ERROR', run=fpi)
            assert error.get('field') == 'home_disclosure_date', f'expected field home_disclosure_date: {error}'
            assert await self.call('GET', base, run=fpi) == before, 'rejected filing changed the incident'
        async with self.check('T-AC13-home-date-stored'):
            current = await self.call('GET', base, run=fpi)
            result = await self.call('POST', base + '/filings', self.filing(current, home_disclosure_date='2026-10-06'),
                                     status=201, run=fpi)
            assert result['filings'][-1]['home_disclosure_date'] == '2026-10-06'
            assert result['due_date'] is None and result['flags'] == []
        self.components.add('deadlines')

    async def ac14(self):
        u, _ = await self.prepared()
        i, e = await self.prepared('DeterminedMaterial')
        p = f"/incidents/{i['incident_id']}/filings"
        valid = self.filing(i)
        async with self.check('T-AC14-wrong-state'):
            await self.unchanged('POST', f"/incidents/{u['incident_id']}/filings",
                                 self.filing({'required_form': '8-K Item 1.05', 'version': u['version']}),
                                 status=409, code='INVALID_TRANSITION')
        for field in FILING_FIELDS:
            async with self.check(f'T-AC14-missing-{field}'):
                error = await self.unchanged('POST', p, {k: v for k, v in valid.items() if k != field})
                assert error.get('field') == field, f'missing {field}: {error}'
        for name, change, field in [('wrong-form', {'form_type': '6-K', 'home_disclosure_date': '2026-10-05'}, 'form_type'),
                                    ('bad-accession', {'accession_number': '12345'}, 'accession_number'),
                                    ('future-date', {'filing_date': '2026-10-06'}, 'filing_date')]:
            async with self.check(f'T-AC14-{name}'):
                error = await self.unchanged('POST', p, {**valid, **change})
                assert error.get('field') == field, f'{change}: {error}'
        async with self.check('T-AC14-wrong-role'):
            await self.unchanged('POST', p, valid, status=403, code='FORBIDDEN_ROLE', role='Responder')
        async with self.check('T-AC14-valid'):
            result = await self.call('POST', p, valid, status=201)
            validate('Incident', result)
            record = result['filings'][-1]
            validate('Filing', record)
            assert result['state'] == 'DisclosureRecorded' and result['version'] == i['version'] + 1, \
                f"{result['state']} version {result['version']}"
            assert (record['form_type'], record['filing_date'], record['accession_number']) == (
                '8-K Item 1.05', '2026-10-05', ACCESSION), f'stored filing {record}'
        async with self.check('T-AC14-audit-entry'):
            entries = (await self.call('GET', f"/incidents/{i['incident_id']}/audit"))['entries']
            assert entries[-1]['action'] == 'record_filing', f"last audit action {entries[-1]['action']}"

    async def ac15(self):
        await self.clock()  # Skips the whole case when the target has no clock control.
        try:
            i, e = await self.prepared('DisclosureRecorded')
            base = f"/incidents/{i['incident_id']}"
            await self.clock('2026-11-09T15:00:00Z')
            valid = self.amendment(i, '2026-11-09')
            for name, change, field in [('elements-not-unavailable', {'elements': ['nature']}, 'elements'),
                                        ('future-info-date', {'info_available_date': '2026-11-10'}, 'info_available_date')]:
                async with self.check(f'T-AC15-{name}'):
                    error = await self.unchanged('POST', base + '/transitions', {**valid, **change})
                    assert error.get('field') in ({'elements', 'elements[0]'} if field == 'elements' else {field}), f'{change}: {error}'
            async with self.check('T-AC15-8ka-due-date'):
                result = await self.call('POST', base + '/transitions', valid)
                assert result['state'] == 'AmendmentPending' and result['required_form'] == '8-K/A', \
                    f"{result['state']}, {result['required_form']}"
                assert result['due_date'] == '2026-11-16', f"8-K/A due {result['due_date']}"
            async with self.check('T-AC15-8ka-filing'):
                current = await self.call('GET', base)
                result = await self.call('POST', base + '/filings',
                                         self.filing(current, form_type='8-K/A', filing_date='2026-11-09'), status=201)
                assert result['state'] == 'DisclosureRecorded' and result['flags'] == [], \
                    f"{result['state']}, flags {result['flags']}"
            self.components.add('deadlines')
        finally:
            await self.clock()

    async def ac22(self):
        await self.optional_built('REQ-21')
        i, e = await self.prepared('DeterminedMaterial')
        base = f"/incidents/{i['incident_id']}/transitions"
        a = await self.call('POST', base, {'to': 'DisclosureDelayed', 'version': i['version']})
        async with self.check('T-AC22-stale-rejected'):
            error = await self.unchanged('POST', base, {'to': 'DeterminedMaterial', 'version': i['version']},
                                         status=409, code='STALE_VERSION')
            assert 'reload' in error.get('message', '').lower(), f'message does not say to reload: {error}'
        async with self.check('T-AC22-reload-succeeds'):
            reloaded = await self.call('GET', f"/incidents/{i['incident_id']}")
            assert reloaded == a, 'reloaded record differs from the accepted save'
            result = await self.call('POST', base, {'to': 'DeterminedMaterial', 'version': reloaded['version']})
            assert result['version'] == a['version'] + 1

    async def controls(self):
        async with self.check('T-CONTROL-duplicate-setup'):
            duplicate = await self.call('POST', '/test/setup', {'session_id': self.sid, 'setup': {}}, status=409)
            assert duplicate.get('source') == 'system' and duplicate.get('message'), f'error body {duplicate}'
        async with self.check('T-CONTROL-registrant-fixed'):
            snap = await self.snapshot()
            # The settings PATCH is a pod extension; a target without it may answer 501.
            await self.call('PATCH', f'/test/sessions/{self.sid}/settings', {'registrant_type': 'FPI'}, status=(400, 501))
            assert await self.snapshot() == snap, 'rejected settings change altered the session'
        async with self.check('T-CONTROL-coverage-report'):
            coverage = await self.call('GET', '/test/report?session_id=' + self.sid)
            assert coverage['session_id'] == self.sid
        self.components.add('session_control')

    async def roles_and_headers(self):
        i = await self.create()
        async with self.check('T-ROLES-board-create-forbidden'):
            await self.unchanged('POST', '/incidents', {'title': 'test', 'discovery_date': '2026-10-01'},
                                 status=403, code='FORBIDDEN_ROLE', role='Board')
        for role in ROLES:
            async with self.check(f'T-ROLES-get-as-{role}'):
                await self.call('GET', f"/incidents/{i['incident_id']}", role=role)
        for missing in HEADERS:
            async with self.check(f'T-HEADERS-missing-{missing}'):
                h = {k: v for k, v in {'X-User-Id': 'tester-user', 'X-User-Role': 'Board',
                                       'X-Test-Run': self.sid}.items() if k != missing}
                result = await self.call('GET', f"/incidents/{i['incident_id']}", status=400,
                                         code='VALIDATION_ERROR', headers=h)
                assert result['field'] == missing, f'expected field {missing}: {result}'
        async with self.check('T-HEADERS-unknown-role'):
            unknown = await self.unchanged('POST', '/incidents', {'title': 'test', 'discovery_date': '2026-10-01'},
                                           role='Auditor')
            assert unknown['field'] == 'X-User-Role', f'expected field X-User-Role: {unknown}'
        async with self.check('T-HEADERS-unknown-session'):
            await self.call('GET', f"/incidents/{i['incident_id']}", run='unknown-' + uuid.uuid4().hex,
                            status=404, code='NOT_FOUND')

    async def transitions_validation(self):
        i, e = await self.prepared('DeterminedMaterial')
        base = f"/incidents/{i['incident_id']}/transitions"
        for name, bad, field in [('missing-to', {'version': i['version']}, 'to'),
                                 ('missing-version', {'to': 'DisclosureDelayed'}, 'version'),
                                 ('invalid-state', {'to': 'InvalidState', 'version': i['version']}, 'to')]:
            async with self.check(f'T-TRANSITION-{name}'):
                error = await self.unchanged('POST', base, bad)
                assert error['field'] == field, f'expected field {field}: {error}'
        async with self.check('T-TRANSITION-wrong-role'):
            await self.unchanged('POST', base, {'to': 'DisclosureDelayed', 'version': i['version']},
                                 status=403, code='FORBIDDEN_ROLE', role='Responder')

    async def optional(self):
        i, e = await self.prepared()
        async with self.check('T-OPTIONAL-tag-evidence'):
            await self.unchanged('PATCH', f"/incidents/{i['incident_id']}/evidence/{e['evidence_id']}",
                                 {'impact_categories': ['financial']}, status=501, code='NOT_IMPLEMENTED')
        async with self.check('T-OPTIONAL-groups'):
            await self.unchanged('POST', '/groups', {'incident_ids': [i['incident_id']]},
                                 status=501, code='NOT_IMPLEMENTED')
        async with self.check('T-OPTIONAL-voluntary-disclosure'):
            await self.unchanged('POST', f"/incidents/{i['incident_id']}/determination",
                                 {**self.determination(e, decision='NotMaterial'), 'voluntary_disclosure': True},
                                 status=501, code='NOT_IMPLEMENTED')


def plan():
    """Ordered (case method, acceptance criteria, check IDs); the check IDs are the reported results."""
    return [
        ('ac01', ['AC-01'], ['T-AC01']),
        ('ac02', ['AC-02'], ['T-AC02']),
        ('ac03', ['AC-03'], ['T-AC03-ticketing', 'T-AC03-siem', 'T-AC03-distinct-ids']),
        ('ac06', ['AC-06'], [f'T-AC06-{a}-to-{b}' for a in STATES for b in STATES]),
        ('ac07', ['AC-07'], [f'T-AC07-missing-{f}' for f in DETERMINATION_FIELDS] + [
            'T-AC07-empty-evidence-refs', 'T-AC07-unknown-evidence-ref', 'T-AC07-other-incident-evidence',
            'T-AC07-valid', 'T-AC07-second-determination']),
        ('ac08', ['AC-08'], [f'T-AC08-{r}' for r in ROLES]),
        ('ac09', ['AC-09'], [f'T-AC09-API-to-{s}' for s in AC09_TARGETS] + ['T-AC09-API-determination-empty']),
        ('ac20', ['AC-20'], [f'T-AC20-{c}' for c in AC20_CASES]),
        ('ac23', ['AC-23'], ['T-AC23-API-audit-trail'] + [
            f'T-AC23-API-{m}-{k}-as-{r}' for r in ROLES for m, k in REFUSALS]),
        ('ac10', ['AC-10'], ['T-AC10-before-7-days', 'T-AC10-after-7-days', 'T-AC10-cleared-by-determination',
                             'T-AC10-before-3-days', 'T-AC10-after-3-days']),
        ('ac11', ['AC-11'], [f'T-AC11-{start}' for start, _ in DUE_DATES]),
        ('ac12', ['AC-12'], ['T-AC12-due-date', 'T-AC12-2026-10-07-no-flag', 'T-AC12-2026-10-08-warning',
                             'T-AC12-2026-10-09-warning', 'T-AC12-2026-10-10-overdue', 'T-AC12-filing-clears-flags']),
        ('ac13', ['AC-13'], ['T-AC13-6k-no-due-date', 'T-AC13-no-flags-after-30-days', 'T-AC13-home-date-required',
                             'T-AC13-home-date-stored']),
        ('ac14', ['AC-14'], ['T-AC14-wrong-state'] + [f'T-AC14-missing-{f}' for f in FILING_FIELDS] + [
            'T-AC14-wrong-form', 'T-AC14-bad-accession', 'T-AC14-future-date', 'T-AC14-wrong-role',
            'T-AC14-valid', 'T-AC14-audit-entry']),
        ('ac15', ['AC-15'], ['T-AC15-elements-not-unavailable', 'T-AC15-future-info-date', 'T-AC15-8ka-due-date',
                             'T-AC15-8ka-filing']),
        ('ac22', ['AC-22'], ['T-AC22-stale-rejected', 'T-AC22-reload-succeeds']),
        ('controls', [], ['T-CONTROL-duplicate-setup', 'T-CONTROL-registrant-fixed', 'T-CONTROL-coverage-report']),
        ('roles_and_headers', [], ['T-ROLES-board-create-forbidden'] + [f'T-ROLES-get-as-{r}' for r in ROLES] + [
            f'T-HEADERS-missing-{h}' for h in HEADERS] + ['T-HEADERS-unknown-role', 'T-HEADERS-unknown-session']),
        ('transitions_validation', [], ['T-TRANSITION-missing-to', 'T-TRANSITION-missing-version',
                                        'T-TRANSITION-invalid-state', 'T-TRANSITION-wrong-role']),
        ('optional', [], ['T-OPTIONAL-tag-evidence', 'T-OPTIONAL-groups', 'T-OPTIONAL-voluntary-disclosure']),
    ]


def cases():
    """Every reported check as (test_id, case method, acceptance criteria), in run order."""
    return [(test_id, method, acs) for method, acs, ids in plan() for test_id in ids]


PLANNED = {test_id for test_id, _, _ in cases()}

