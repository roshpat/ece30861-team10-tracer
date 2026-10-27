"""Black-box Phase 3 suite; only the target URL changes across teams."""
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
COMPONENTS = ['session_control', 'incident_storage', 'evidence_ingestion', 'workflow', 'audit']
PHASE3_ACS = ['AC-01', 'AC-02', 'AC-03', 'AC-06', 'AC-07', 'AC-08', 'AC-09', 'AC-20', 'AC-23']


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
        if '/evidence/' in path:
            self.components.add('evidence_ingestion')
        elif path.endswith(('/determination', '/transitions')):
            self.components.add('workflow')
        elif path.endswith('/audit'):
            self.components.add('audit')
        allowed = status if isinstance(status, tuple) else (status,)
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

    async def create(self):
        return await self.call('POST', '/incidents', {'title': 'Synthetic classroom incident',
                              'discovery_date': '2026-10-01'}, status=201, role='Responder')

    async def imported(self, incident):
        payload = json.loads((ROOT / 'fixtures/ticketing.json').read_text())
        payload['items'] = payload['items'][:1]
        result = await self.call('POST', f"/incidents/{incident['incident_id']}/evidence/import",
                                 payload, status=201, role='Responder')
        self.components.add('evidence_ingestion')
        return result['evidence'][0]

    def determination(self, evidence, version=1, decision='Material'):
        return {'decision': decision, 'determination_date': '2026-10-05',
                'rationale': 'Decision recorded by the human approver for testing.',
                'evidence_refs': [evidence['evidence_id']], 'version': version}

    async def prepared(self, state='UnderAssessment'):
        i = await self.create()
        e = await self.imported(i)
        if state != 'UnderAssessment':
            decision = 'NotMaterial' if state in {'DeterminedNotMaterial', 'Closed'} else 'Material'
            i = await self.call('POST', f"/incidents/{i['incident_id']}/determination",
                                self.determination(e, decision=decision))
            if state in {'DisclosureDelayed', 'Closed'}:
                i = await self.call('POST', f"/incidents/{i['incident_id']}/transitions",
                                    {'to': state, 'version': i['version']})
        return i, e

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
        allowed = {('DeterminedMaterial', 'DisclosureDelayed'), ('DisclosureDelayed', 'DeterminedMaterial'),
                   ('DeterminedNotMaterial', 'Closed')}
        for state in ['UnderAssessment', 'DeterminedMaterial', 'DeterminedNotMaterial', 'DisclosureDelayed', 'Closed']:
            for to in STATES:
                if state in {'DeterminedMaterial', 'DisclosureDelayed'} and to == 'DisclosureRecorded':
                    continue  # Filing-only edges are deferred, not failures of /transitions.
                i, e = await self.prepared(state)
                base = f"/incidents/{i['incident_id']}"
                if state == 'UnderAssessment' and to in {'DeterminedMaterial', 'DeterminedNotMaterial'}:
                    result = await self.call('POST', base + '/determination',
                        self.determination(e, decision='Material' if to == 'DeterminedMaterial' else 'NotMaterial'))
                elif (state, to) in allowed:
                    result = await self.call('POST', base + '/transitions', {'to': to, 'version': i['version']})
                else:
                    await self.unchanged('POST', base + '/transitions', {'to': to, 'version': i['version']},
                                         status=409, code='INVALID_TRANSITION')
                    result = await self.call('GET', base)
                    assert result['state'] == state
                    attempts += 1
                    continue
                assert result['state'] == to and result['version'] == i['version'] + 1
                attempts += 1
        assert attempts == 33
        self.components.add('workflow')

    async def ac07(self):
        i, e = await self.prepared()
        p = f"/incidents/{i['incident_id']}/determination"
        valid = self.determination(e)
        for field in ['decision', 'determination_date', 'rationale', 'evidence_refs', 'version']:
            bad = dict(valid)
            del bad[field]
            error = await self.unchanged('POST', p, bad)
            assert error.get('field') == field
        for refs in [[], ['missing-evidence']]:
            error = await self.unchanged('POST', p, {**valid, 'evidence_refs': refs})
            assert error.get('field') == 'evidence_refs'
        other, other_e = await self.prepared()
        error = await self.unchanged('POST', p, {**valid, 'evidence_refs': [other_e['evidence_id']]})
        assert error.get('field') == 'evidence_refs'
        result = await self.call('POST', p, valid)
        assert result['state'] == 'DeterminedMaterial' and result['determination']['recorded_by'] == 'tester-user'
        assert result['required_form'] == '8-K Item 1.05' and result['due_date'] is None and result['flags'] == []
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
        for role in ['Responder', 'DisclosureApprover', 'Board']:
            for method, path in [('PUT', base), ('DELETE', base), ('DELETE', base + '/evidence/' + e['evidence_id']),
                                 ('PUT', base + '/audit'), ('PATCH', base + '/audit'), ('DELETE', base + '/audit')]:
                await self.unchanged(method, path, {}, status=405, code='METHOD_NOT_ALLOWED', role=role)
        self.components.add('audit')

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
        ('T-CONTROL', 'controls', []), ('T-ROLES-HEADERS', 'roles_and_headers', []),
        ('T-TRANSITION-VALIDATION', 'transitions_validation', []), ('T-OPTIONAL', 'optional', []),
    ]
