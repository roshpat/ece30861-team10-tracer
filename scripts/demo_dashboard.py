"""Seed a test session that shows every dashboard flag, then print its dashboard URL (AC-12 demo)."""
import argparse
import uuid

import httpx


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--base-url', default='http://127.0.0.1:8000')
    parser.add_argument('--clock', default='2026-10-08T15:00:00Z', help='Session clock after seeding')
    args = parser.parse_args()
    base = args.base_url.rstrip('/')
    sid = 'demo-' + uuid.uuid4().hex[:8]
    h = {'X-Test-Run': sid, 'X-User-Id': 'demo-approver', 'X-User-Role': 'DisclosureApprover'}
    with httpx.Client(base_url=base + '/system', headers=h, timeout=30, trust_env=False) as c:
        def ok(response):
            assert response.status_code < 300, response.text
            return response.json()

        def incident(title, discovered, decided=None, filed=None):
            i = ok(c.post('/incidents', json={'title': title, 'discovery_date': discovered}))
            if decided:
                e = ok(c.post(f"/incidents/{i['incident_id']}/evidence/import", json={'source': 'ticketing', 'items': [
                    {'ticket_id': 'T-' + title[:3].upper(), 'summary': title, 'created_at': discovered + 'T12:00:00Z'}]}))
                i = ok(c.post(f"/incidents/{i['incident_id']}/determination", json={
                    'decision': 'Material', 'determination_date': decided, 'rationale': 'Disclosure committee vote',
                    'evidence_refs': [e['evidence'][0]['evidence_id']], 'version': i['version']}))
            if filed:
                i = ok(c.post(f"/incidents/{i['incident_id']}/filings", json={
                    'form_type': '8-K Item 1.05', 'filing_date': filed,
                    'accession_number': '0001234567-26-000123', 'version': i['version']}))
            return i

        ok(c.post('/test/setup', json={'session_id': sid, 'setup': {}}))  # clock starts 2026-10-05
        incident('Customer database exfiltration', '2026-09-28', decided='2026-10-01')  # due Wed 10-07
        incident('Ransomware on ERP servers', '2026-10-01', decided='2026-10-05')       # due Fri 10-09
        incident('Payroll vendor breach', '2026-10-01', decided='2026-10-05')           # due Fri 10-09
        incident('Phishing of finance staff', '2026-09-25')                             # under assessment
        incident('Lost laptop, encrypted', '2026-10-01', decided='2026-10-02', filed='2026-10-05')
        ok(c.patch(f'/test/sessions/{sid}/settings', json={'test_now': args.clock}))
    print(f'Session:   {sid}')
    print(f'Dashboard: {base}/dashboard/?session_id={sid}')
    print(f'Move the clock: curl -X PATCH {base}/system/test/sessions/{sid}/settings '
          '-H "content-type: application/json" -d \'{"test_now":"2026-10-10T15:00:00Z"}\'')


if __name__ == '__main__':
    main()
