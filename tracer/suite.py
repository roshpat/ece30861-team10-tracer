"""Black-box Phase 4 suite; only the target URL changes across teams."""
import copy
import json
import uuid
from datetime import datetime, timezone
from pathlib import Path

from .validation import ORIGINAL, ROOT, validate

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


class SkipTest(Exception):
    """The target reports that an optional requirement under test is not built."""


class TargetError(Exception):
    def __init__(self, message, source='system'):
        super().__init__(message)
        self.source = source


class Suite:
    def __init__(self, client, sid):
        self.client, self.sid = client, sid
        self.components, self.acs = set(), set()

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
        ids = set()
        for _ in range(100):
            i = await self.create()
            validate('Incident', i)
            assert i['incident_id'] not in ids
            ids.add(i['incident_id'])
            assert i['discovery_date'] == '2026-10-01' and i['state'] == 'UnderAssessment' and i['version'] == 1
        assert len(ids) == 100

    async def ac02(self):
        i = await self.create()
        start = datetime.now(timezone.utc)
        e = await self.imported(i)
        end = datetime.now(timezone.utc)
        validate('EvidenceItem', e)
        actual = instant(e['imported_at'])
        assert start.timestamp() - 5 <= actual.timestamp() <= end.timestamp() + 5
        assert e['source'] == 'ticketing' and e['imported_by'] == 'tester-user'
        got = await self.call('GET', f"/incidents/{i['incident_id']}")
        assert got['evidence'] == [e] and got['version'] == 1

    async def ac03(self):
        i = await self.create()
        all_items = []
        for source in ['ticketing', 'siem']:
            fixture = json.loads((ROOT / f'fixtures/{source}.json').read_text())
            response = await self.call('POST', f"/incidents/{i['incident_id']}/evidence/import", fixture, status=201)
            assert len(response['evidence']) == 20
            for raw, e in zip(fixture['items'], response['evidence']):
                validate('EvidenceItem', e)
                assert e['source'] == source and e['incident_id'] == i['incident_id']
                assert e['source_ref'] == raw['ticket_id' if source == 'ticketing' else 'alert_id']
                assert e['summary'] == raw['summary' if source == 'ticketing' else 'rule_name']
                assert instant(e['observed_at']) == instant(raw['created_at' if source == 'ticketing' else 'detected_at'])
            all_items += response['evidence']
        assert len({e['evidence_id'] for e in all_items}) == 40
        self.components.add('evidence_ingestion')

    async def ac06(self):
        attempts = 0
        for state in STATES:
            # Rejections change nothing, so one probe incident per state serves every disallowed pair.
            probe, _ = await self.prepared(state)
            for to in STATES:
                operation = EDGES.get((state, to))
                if operation is None:
                    body = self.amendment(probe) if to == 'AmendmentPending' else {'to': to, 'version': probe['version']}
                    await self.unchanged('POST', f"/incidents/{probe['incident_id']}/transitions", body,
                                         status=409, code='INVALID_TRANSITION')
                    result = await self.call('GET', f"/incidents/{probe['incident_id']}")
                    assert result['state'] == state and result['version'] == probe['version']
                    attempts += 1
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
                assert result['state'] == to and result['version'] == i['version'] + 1, f'{state} -> {to}'
                attempts += 1
        assert attempts == 49
        self.components.add('workflow')

    async def ac07(self):
        i, e = await self.prepared()
        p = f"/incidents/{i['incident_id']}/determination"
        valid = self.determination(e)
        for field in ['decision', 'determination_date', 'rationale', 'evidence_refs', 'version']:
            bad = dict(valid)
            del bad[field]
            error = await self.unchanged('POST', p, bad)
            assert error.get('field') == field, f'missing {field}: {error}'
        for refs in [[], ['missing-evidence']]:
            error = await self.unchanged('POST', p, {**valid, 'evidence_refs': refs})
            assert error.get('field') == 'evidence_refs', f'evidence_refs {refs}: {error}'
        other, other_e = await self.prepared()
        error = await self.unchanged('POST', p, {**valid, 'evidence_refs': [other_e['evidence_id']]})
        assert error.get('field') == 'evidence_refs', f'other incident evidence: {error}'
        result = await self.call('POST', p, valid)
        # REQ-07 only; due dates and flags are checked by AC-11/AC-12.
        assert result['state'] == 'DeterminedMaterial', f"state {result['state']}"
        assert result['determination']['recorded_by'] == 'tester-user', f"recorded_by {result['determination']}"
        assert result['required_form'] == '8-K Item 1.05', f"required_form {result['required_form']}"
        await self.unchanged('POST', p, {**valid, 'version': result['version']}, status=409, code='INVALID_TRANSITION')
        self.components.add('workflow')

    async def ac08(self):
        for role in ['Responder', 'Board', 'DisclosureApprover']:
            i, e = await self.prepared()
            p = f"/incidents/{i['incident_id']}/determination"
            if role == 'DisclosureApprover':
                await self.call('POST', p, self.determination(e), role=role)
            else:
                await self.unchanged('POST', p, self.determination(e), status=403, code='FORBIDDEN_ROLE', role=role)
        self.components.add('workflow')

    async def ac09(self):
        for _ in range(10):
            i, e = await self.prepared()
            base = f"/incidents/{i['incident_id']}"
            for to in ['DeterminedMaterial', 'DeterminedNotMaterial', 'UnderAssessment']:
                await self.unchanged('POST', base + '/transitions', {'to': to, 'version': 1},
                                     status=409, code='INVALID_TRANSITION')
            result = await self.call('GET', base)
            assert result['determination'] is None and result['state'] == 'UnderAssessment'
        self.components.add('workflow')

    async def ac20(self):
        for bad, field in [({'discovery_date': '2026-10-01'}, 'title'),
                           ({'title': 'test'}, 'discovery_date'),
                           ({'title': 'test', 'discovery_date': '2026-10-06'}, 'discovery_date')]:
            result = await self.unchanged('POST', '/incidents', bad)
            assert result.get('field') == field
        for value in ['2026-09-30', '2026-10-06']:
            i, e = await self.prepared()
            result = await self.unchanged('POST', f"/incidents/{i['incident_id']}/determination",
                                         {**self.determination(e), 'determination_date': value})
            assert result.get('field') == 'determination_date'
        for value in ['2026-10-01', '2026-10-05']:
            i, e = await self.prepared()
            result = await self.call('POST', f"/incidents/{i['incident_id']}/determination",
                                     {**self.determination(e), 'determination_date': value})
            assert result['determination']['determination_date'] == value
        # A malformed final item must not store valid earlier items or audit entries.
        i = await self.create()
        fixture = json.loads((ROOT / 'fixtures/siem.json').read_text())
        del fixture['items'][-1]['severity']
        error = await self.unchanged('POST', f"/incidents/{i['incident_id']}/evidence/import", fixture)
        assert error.get('field') == 'items[19].severity'

    async def ac23(self):
        i = await self.create()
        for _ in range(7):
            e = await self.imported(i)
        i = await self.call('POST', f"/incidents/{i['incident_id']}/determination", self.determination(e))
        i = await self.call('POST', f"/incidents/{i['incident_id']}/transitions", {'to': 'DisclosureDelayed', 'version': i['version']})
        base = f"/incidents/{i['incident_id']}"
        entries = (await self.call('GET', base + '/audit'))['entries']
        expected = ['create_incident'] + ['import_evidence'] * 7 + ['record_determination', 'transition']
        assert [e['action'] for e in entries] == expected
        assert len({e['entry_id'] for e in entries}) == 10
        for entry in entries:
            validate('AuditEntry', entry)
            assert entry['user_id'] == 'tester-user' and entry['target_id'] == i['incident_id']
        times = [instant(entry['timestamp']) for entry in entries]
        assert times == sorted(times)
        assert entries[-2]['before']['version'] == 1 and entries[-2]['after']['version'] == 2
        assert entries[-1]['before'] == {'state': 'DeterminedMaterial', 'version': 2}
        assert entries[-1]['after'] == {'state': 'DisclosureDelayed', 'version': 3}
        # Pod agreement: replace/delete is an approver-only operation, so other roles get 403 first.
        for role, status, code in [('Responder', 403, 'FORBIDDEN_ROLE'), ('Board', 403, 'FORBIDDEN_ROLE'),
                                   ('DisclosureApprover', 405, 'METHOD_NOT_ALLOWED')]:
            for method, path in [('PUT', base), ('DELETE', base), ('DELETE', base + '/evidence/' + e['evidence_id']),
                                 ('PUT', base + '/audit'), ('PATCH', base + '/audit'), ('DELETE', base + '/audit')]:
                await self.unchanged(method, path, {}, status=status, code=code, role=role)
        self.components.add('audit')

    async def ac10(self):
        await self.optional_built('REQ-09')
        try:
            i, e = await self.prepared()
            base = f"/incidents/{i['incident_id']}"
            await self.clock('2026-10-07T23:59:00Z')
            assert 'at_risk' not in (await self.call('GET', base))['flags'], 'at_risk before 7 days'
            await self.clock('2026-10-08T00:01:00Z')
            assert 'at_risk' in (await self.call('GET', base))['flags'], 'no at_risk after 7 days'
            result = await self.call('POST', base + '/determination', self.determination(e))
            assert 'at_risk' not in result['flags'], 'at_risk kept after determination'
            await self.clock('2026-10-03T23:59:00Z', at_risk_threshold_days=3)
            j = await self.create()
            assert 'at_risk' not in j['flags'], 'at_risk before 3-day threshold'
            await self.clock('2026-10-04T00:01:00Z')
            assert 'at_risk' in (await self.call('GET', f"/incidents/{j['incident_id']}"))['flags']
            self.components.add('deadlines')
        finally:
            await self.clock(at_risk_threshold_days=7)

    async def ac11(self):
        try:
            await self.clock('2027-07-01T15:00:00Z')
            for start, due in DUE_DATES:
                i = await self.create()
                e = await self.imported(i)
                result = await self.call('POST', f"/incidents/{i['incident_id']}/determination",
                                         {**self.determination(e), 'determination_date': start})
                assert result['due_date'] == due, f"{start}: expected {due}, got {result['due_date']}"
            self.components.add('deadlines')
        finally:
            await self.clock()

    async def ac12(self):
        try:
            i, e = await self.prepared('DeterminedMaterial')
            base = f"/incidents/{i['incident_id']}"
            assert i['due_date'] == '2026-10-09' and i['flags'] == []
            for day, expected in [('07', []), ('08', ['warning']), ('09', ['warning']), ('10', ['overdue'])]:
                await self.clock(f'2026-10-{day}T15:00:00Z')
                flags = (await self.call('GET', base))['flags']
                assert flags == expected, f'2026-10-{day}: expected {expected}, got {flags}'
            result = await self.call('POST', base + '/filings', self.filing(i, filing_date='2026-10-09'), status=201)
            assert result['state'] == 'DisclosureRecorded' and result['flags'] == []
            self.components.add('deadlines')
        finally:
            await self.clock()

    async def ac13(self):
        # Registrant type is fixed per session, so FPI behavior needs a second session.
        fpi = self.sid + '-fpi'
        await self.call('POST', '/test/setup', {'session_id': fpi, 'setup': {
            'test_now': DEFAULT_NOW, 'registrant_type': 'FPI'}}, status=201)
        i, e = await self.prepared('DeterminedMaterial', run=fpi)
        base = f"/incidents/{i['incident_id']}"
        assert i['required_form'] == '6-K' and i['due_date'] is None and i['flags'] == []
        await self.clock('2026-11-04T15:00:00Z', run=fpi)
        before = await self.call('GET', base, run=fpi)
        assert before['flags'] == [], 'FPI incident flagged 30 days later'
        error = await self.call('POST', base + '/filings', self.filing(i), status=400, code='VALIDATION_ERROR', run=fpi)
        assert error.get('field') == 'home_disclosure_date'
        assert await self.call('GET', base, run=fpi) == before
        result = await self.call('POST', base + '/filings', self.filing(i, home_disclosure_date='2026-10-06'),
                                 status=201, run=fpi)
        assert result['filings'][-1]['home_disclosure_date'] == '2026-10-06'
        assert result['due_date'] is None and result['flags'] == []
        self.components.add('deadlines')

    async def ac14(self):
        u, _ = await self.prepared()
        await self.unchanged('POST', f"/incidents/{u['incident_id']}/filings",
                             self.filing({'required_form': '8-K Item 1.05', 'version': u['version']}),
                             status=409, code='INVALID_TRANSITION')
        i, e = await self.prepared('DeterminedMaterial')
        p = f"/incidents/{i['incident_id']}/filings"
        valid = self.filing(i)
        for field in ['form_type', 'filing_date', 'accession_number', 'version']:
            bad = dict(valid)
            del bad[field]
            error = await self.unchanged('POST', p, bad)
            assert error.get('field') == field, f'missing {field}: {error}'
        for change, field in [({'form_type': '6-K'}, 'form_type'), ({'accession_number': '12345'}, 'accession_number'),
                              ({'filing_date': '2026-10-06'}, 'filing_date')]:
            error = await self.unchanged('POST', p, {**valid, **change})
            assert error.get('field') == field, f'{change}: {error}'
        await self.unchanged('POST', p, valid, status=403, code='FORBIDDEN_ROLE', role='Responder')
        result = await self.call('POST', p, valid, status=201)
        validate('Incident', result)
        record = result['filings'][-1]
        validate('Filing', record)
        assert result['state'] == 'DisclosureRecorded' and result['version'] == i['version'] + 1
        assert (record['form_type'], record['filing_date'], record['accession_number']) == (
            '8-K Item 1.05', '2026-10-05', ACCESSION)
        entries = (await self.call('GET', f"/incidents/{i['incident_id']}/audit"))['entries']
        assert entries[-1]['action'] == 'record_filing'

    async def ac15(self):
        try:
            i, e = await self.prepared('DisclosureRecorded')
            base = f"/incidents/{i['incident_id']}"
            await self.clock('2026-11-09T15:00:00Z')
            valid = self.amendment(i, '2026-11-09')
            for change, field in [({'elements': ['nature']}, 'elements'),
                                  ({'info_available_date': '2026-11-10'}, 'info_available_date')]:
                error = await self.unchanged('POST', base + '/transitions', {**valid, **change})
                assert error.get('field') == field, f'{change}: {error}'
            result = await self.call('POST', base + '/transitions', valid)
            assert result['state'] == 'AmendmentPending' and result['required_form'] == '8-K/A'
            assert result['due_date'] == '2026-11-16', f"8-K/A due {result['due_date']}"
            result = await self.call('POST', base + '/filings',
                                     self.filing(result, form_type='8-K/A', filing_date='2026-11-09'), status=201)
            assert result['state'] == 'DisclosureRecorded' and result['flags'] == []
            self.components.add('deadlines')
        finally:
            await self.clock()

    async def ac22(self):
        await self.optional_built('REQ-21')
        i, e = await self.prepared('DeterminedMaterial')
        base = f"/incidents/{i['incident_id']}/transitions"
        a = await self.call('POST', base, {'to': 'DisclosureDelayed', 'version': i['version']})
        error = await self.unchanged('POST', base, {'to': 'DeterminedMaterial', 'version': i['version']},
                                     status=409, code='STALE_VERSION')
        assert 'reload' in error.get('message', '').lower()
        reloaded = await self.call('GET', f"/incidents/{i['incident_id']}")
        assert reloaded == a
        result = await self.call('POST', base, {'to': 'DeterminedMaterial', 'version': reloaded['version']})
        assert result['version'] == a['version'] + 1

    async def controls(self):
        duplicate = await self.call('POST', '/test/setup', {'session_id': self.sid, 'setup': {}}, status=409)
        assert duplicate.get('source') == 'system' and duplicate.get('message')
        snap = await self.snapshot()
        # The settings PATCH is a pod extension the Phase 3 tester plan does not require; 501 is acceptable.
        await self.call('PATCH', f'/test/sessions/{self.sid}/settings', {'registrant_type': 'FPI'}, status=(400, 501))
        assert await self.snapshot() == snap
        coverage = await self.call('GET', '/test/report?session_id=' + self.sid)
        assert coverage['session_id'] == self.sid
        self.components.add('session_control')

    async def roles_and_headers(self):
        i = await self.create()
        await self.unchanged('POST', '/incidents', {'title': 'test', 'discovery_date': '2026-10-01'},
                             status=403, code='FORBIDDEN_ROLE', role='Board')
        for role in ['Responder', 'DisclosureApprover', 'Board']:
            await self.call('GET', f"/incidents/{i['incident_id']}", role=role)
        for missing in ['X-User-Id', 'X-User-Role', 'X-Test-Run']:
            h = {'X-User-Id': 'tester-user', 'X-User-Role': 'Board', 'X-Test-Run': self.sid}
            del h[missing]
            result = await self.call('GET', f"/incidents/{i['incident_id']}", status=400, code='VALIDATION_ERROR', headers=h)
            assert result['field'] == missing
        unknown = await self.unchanged('POST', '/incidents', {'title': 'test', 'discovery_date': '2026-10-01'},
                                       role='Auditor')
        assert unknown['field'] == 'X-User-Role'
        await self.call('GET', f"/incidents/{i['incident_id']}", run='unknown-' + uuid.uuid4().hex,
                         status=404, code='NOT_FOUND')

    async def transitions_validation(self):
        i, e = await self.prepared('DeterminedMaterial')
        base = f"/incidents/{i['incident_id']}/transitions"
        for bad, field in [({'version': i['version']}, 'to'), ({'to': 'DisclosureDelayed'}, 'version'),
                           ({'to': 'InvalidState', 'version': i['version']}, 'to')]:
            error = await self.unchanged('POST', base, bad)
            assert error['field'] == field
        await self.unchanged('POST', base, {'to': 'DisclosureDelayed', 'version': i['version']},
                             status=403, code='FORBIDDEN_ROLE', role='Responder')

    async def optional(self):
        i, e = await self.prepared()
        await self.unchanged('PATCH', f"/incidents/{i['incident_id']}/evidence/{e['evidence_id']}",
                             {'impact_categories': ['financial']}, status=501, code='NOT_IMPLEMENTED')
        await self.unchanged('POST', '/groups', {'incident_ids': [i['incident_id']]},
                             status=501, code='NOT_IMPLEMENTED')
        await self.unchanged('POST', f"/incidents/{i['incident_id']}/determination",
                             {**self.determination(e, decision='NotMaterial'), 'voluntary_disclosure': True},
                             status=501, code='NOT_IMPLEMENTED')


def cases():
    return [
        ('T-AC01', 'ac01', ['AC-01']), ('T-AC02', 'ac02', ['AC-02']), ('T-AC03', 'ac03', ['AC-03']),
        ('T-AC06', 'ac06', ['AC-06']), ('T-AC07', 'ac07', ['AC-07']), ('T-AC08', 'ac08', ['AC-08']),
        ('T-AC09-API', 'ac09', ['AC-09']), ('T-AC20', 'ac20', ['AC-20']), ('T-AC23-API', 'ac23', ['AC-23']),
        ('T-AC10', 'ac10', ['AC-10']), ('T-AC11', 'ac11', ['AC-11']), ('T-AC12', 'ac12', ['AC-12']),
        ('T-AC13', 'ac13', ['AC-13']), ('T-AC14', 'ac14', ['AC-14']), ('T-AC15', 'ac15', ['AC-15']),
        ('T-AC22', 'ac22', ['AC-22']),
        ('T-CONTROL', 'controls', []), ('T-ROLES-HEADERS', 'roles_and_headers', []),
        ('T-TRANSITION-VALIDATION', 'transitions_validation', []), ('T-OPTIONAL', 'optional', []),
    ]
