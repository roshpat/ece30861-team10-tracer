from datetime import date, timedelta

import holidays
import pytest

from conftest import create, headers, prepared, setup
from tracer.businessdays import add_business_days, business_days_left
from tracer.validation import validate


def snap(c, sid='test-session'):
    return c.get('/system/test/report/' + sid).json()


def clock(c, when, sid='test-session', **extra):
    response = c.patch(f'/system/test/sessions/{sid}/settings', json={'test_now': when, **extra})
    assert response.status_code == 200, response.text


def get(c, i, sid='test-session'):
    return c.get('/system/incidents/' + i['incident_id'], headers=headers(sid)).json()


def material(c, sid='test-session', when='2026-10-05'):
    i, e, data = prepared(c, sid)
    response = c.post(f"/system/incidents/{i['incident_id']}/determination", headers=headers(sid),
                      json={**data, 'determination_date': when})
    assert response.status_code == 200, response.text
    return response.json()


def filing(incident, **changes):
    return {'form_type': '8-K Item 1.05', 'filing_date': '2026-10-05',
            'accession_number': '0001234567-26-000123', 'version': incident['version'], **changes}


def post(c, incident, op, body, sid='test-session', role='DisclosureApprover'):
    return c.post(f"/system/incidents/{incident['incident_id']}/{op}", headers=headers(sid, role), json=body)


# AC-11: fixed pod examples, then every 2026-2027 start date against the independent holidays library.
@pytest.mark.parametrize('start,due', [('2026-10-05', '2026-10-09'), ('2026-10-03', '2026-10-08'),
    ('2026-10-08', '2026-10-15'), ('2026-11-09', '2026-11-16'), ('2026-11-24', '2026-12-01'),
    ('2026-12-23', '2026-12-30'), ('2027-06-17', '2027-06-24')])
def test_ac11_fixed_due_dates(start, due):
    assert add_business_days(date.fromisoformat(start), 4).isoformat() == due


def test_ac11_all_730_dates_match_reference_library():
    reference = holidays.US(years=range(2026, 2029))

    def expected(start):
        day, left = start, 4
        while left:
            day += timedelta(days=1)
            left -= day.weekday() < 5 and day not in reference
        return day
    starts = [date(2026, 1, 1) + timedelta(days=n) for n in range(730)]
    assert starts[-1] == date(2027, 12, 31)
    assert [add_business_days(d, 4) for d in starts] == [expected(d) for d in starts]


def test_business_days_left_counts_after_today_through_due():
    due = date(2026, 10, 9)
    assert [business_days_left(date(2026, 10, d), due) for d in (5, 7, 8, 9)] == [4, 2, 1, 0]
    assert business_days_left(date(2026, 10, 9), date(2026, 10, 13)) == 1  # Columbus Day skipped


def test_ac11_api_due_date_through_determination(client):
    setup(client)
    clock(client, '2027-07-01T15:00:00Z')
    i = material(client, when='2027-06-17')
    assert i['due_date'] == '2027-06-24'


def test_ac12_warning_overdue_and_filing_clears(client):
    setup(client)
    i = material(client)
    assert i['due_date'] == '2026-10-09' and i['flags'] == []
    for when, expected in [('07', []), ('08', ['warning']), ('09', ['warning']), ('10', ['overdue'])]:
        clock(client, f'2026-10-{when}T15:00:00Z')
        assert get(client, i)['flags'] == expected, when
    page = client.get('/dashboard/?session_id=test-session')
    assert page.status_code == 200 and 'class="flag overdue"' in page.text
    response = post(client, i, 'filings', filing(i, filing_date='2026-10-09'))
    assert response.status_code == 201 and response.json()['flags'] == []
    assert response.json()['state'] == 'DisclosureRecorded'


def test_ac12_warning_visible_on_dashboard(client):
    setup(client)
    i = material(client)
    clock(client, '2026-10-08T15:00:00Z')
    page = client.get('/dashboard/?session_id=test-session').text
    assert 'class="flag warning"' in page and i['incident_id'] in page and '2026-10-09' in page


def test_ac13_fpi_uses_6k_without_clock(client):
    setup(client, registrant='FPI')
    i = material(client)
    assert i['required_form'] == '6-K' and i['due_date'] is None and i['flags'] == []
    clock(client, '2026-11-04T15:00:00Z')
    assert get(client, i)['flags'] == []
    before = snap(client)
    response = post(client, i, 'filings', filing(i, form_type='6-K'))
    assert response.status_code == 400 and response.json()['field'] == 'home_disclosure_date'
    assert snap(client) == before
    response = post(client, i, 'filings', filing(i, form_type='6-K', home_disclosure_date='2026-10-06'))
    assert response.status_code == 201
    result = response.json()
    assert result['filings'][0]['home_disclosure_date'] == '2026-10-06' and result['flags'] == []
    assert result['due_date'] is None


def test_ac14_filing_stores_fields_and_moves_state(client):
    setup(client)
    i = material(client)
    response = post(client, i, 'filings', filing(i, unavailable_elements=['impact']))
    assert response.status_code == 201
    result = response.json()
    validate('Incident', result)
    record = result['filings'][0]
    assert result['state'] == 'DisclosureRecorded' and result['version'] == i['version'] + 1
    assert (record['form_type'], record['filing_date'], record['accession_number']) == (
        '8-K Item 1.05', '2026-10-05', '0001234567-26-000123')
    assert record['unavailable_elements'] == ['impact'] and record['recorded_by'] == 'human-approver'
    entry = client.get(f"/system/incidents/{i['incident_id']}/audit", headers=headers()).json()['entries'][-1]
    validate('AuditEntry', entry)
    assert entry['action'] == 'record_filing' and entry['after']['state'] == 'DisclosureRecorded'


@pytest.mark.parametrize('change,field', [({'form_type': None}, 'form_type'), ({'filing_date': None}, 'filing_date'),
    ({'accession_number': None}, 'accession_number'), ({'version': None}, 'version'),
    ({'form_type': '6-K'}, 'form_type'), ({'accession_number': '123'}, 'accession_number'),
    ({'filing_date': '2026-10-06'}, 'filing_date'), ({'filing_date': '2026-10-02'}, 'filing_date')])
def test_ac14_invalid_filings_change_nothing(client, change, field):
    setup(client)
    i = material(client)
    body = {k: v for k, v in {**filing(i), **change}.items() if v is not None}
    before = snap(client)
    response = post(client, i, 'filings', body)
    assert response.status_code == 400 and response.json()['field'] == field
    assert snap(client) == before


def test_ac14_filing_state_role_and_version_rules(client):
    setup(client)
    i, e, data = prepared(client)
    before = snap(client)
    response = post(client, i, 'filings', filing(i))
    assert response.status_code == 409 and response.json()['error'] == 'INVALID_TRANSITION'
    m = material(client)
    assert post(client, m, 'filings', filing(m), role='Responder').status_code == 403
    response = post(client, m, 'filings', filing(m, version=1))
    assert response.status_code == 409 and response.json()['error'] == 'STALE_VERSION'
    delayed = post(client, m, 'transitions', {'to': 'DisclosureDelayed', 'version': m['version']}).json()
    assert post(client, delayed, 'filings', filing(delayed)).json()['state'] == 'DisclosureRecorded'
    assert len(snap(client)['incidents']) == len(before['incidents']) + 1


def recorded(c):
    i = material(c)
    return post(c, i, 'filings', filing(i, unavailable_elements=['impact'])).json()


def test_ac15_amendment_due_date_and_8ka_filing(client):
    setup(client)
    i = recorded(client)
    clock(client, '2026-11-09T15:00:00Z')
    response = post(client, i, 'transitions', {'to': 'AmendmentPending', 'info_available_date': '2026-11-09',
                                               'elements': ['impact'], 'version': i['version']})
    assert response.status_code == 200, response.text
    a = response.json()
    assert (a['state'], a['required_form'], a['due_date'], a['flags']) == (
        'AmendmentPending', '8-K/A', '2026-11-16', [])
    clock(client, '2026-11-13T15:00:00Z')
    assert get(client, a)['flags'] == ['warning']
    response = post(client, a, 'filings', filing(a, form_type='8-K/A', filing_date='2026-11-13'))
    assert response.status_code == 201
    done = response.json()
    assert done['state'] == 'DisclosureRecorded' and done['flags'] == [] and len(done['filings']) == 2
    closed = post(client, done, 'transitions', {'to': 'Closed', 'version': done['version']}).json()
    assert closed['state'] == 'Closed'


@pytest.mark.parametrize('change,field', [({'info_available_date': None}, 'info_available_date'),
    ({'elements': None}, 'elements'), ({'elements': ['nature']}, 'elements'),
    ({'info_available_date': '2026-11-10'}, 'info_available_date'),
    ({'info_available_date': '2026-10-04'}, 'info_available_date')])
def test_ac15_invalid_amendments_change_nothing(client, change, field):
    setup(client)
    i = recorded(client)
    clock(client, '2026-11-09T15:00:00Z')
    body = {k: v for k, v in {'to': 'AmendmentPending', 'info_available_date': '2026-11-09',
                              'elements': ['impact'], 'version': i['version'], **change}.items() if v is not None}
    before = snap(client)
    response = post(client, i, 'transitions', body)
    assert response.status_code == 400 and response.json()['field'] == field
    assert snap(client) == before


def test_ac15_fpi_amendment_has_no_clock(client):
    setup(client, registrant='FPI')
    i = material(client)
    i = post(client, i, 'filings', filing(i, form_type='6-K', home_disclosure_date='2026-10-05',
                                          unavailable_elements=['scope'])).json()
    a = post(client, i, 'transitions', {'to': 'AmendmentPending', 'info_available_date': '2026-10-05',
                                        'elements': ['scope'], 'version': i['version']}).json()
    assert (a['required_form'], a['due_date'], a['flags']) == ('6-K', None, [])


def test_ac10_at_risk_threshold_boundaries(client):
    setup(client)
    i, e, data = prepared(client)
    clock(client, '2026-10-07T23:59:00Z')
    assert get(client, i)['flags'] == []
    clock(client, '2026-10-08T00:01:00Z')
    assert get(client, i)['flags'] == ['at_risk']
    response = post(client, i, 'determination', data)
    assert response.status_code == 200 and 'at_risk' not in response.json()['flags']
    clock(client, '2026-10-03T23:59:00Z', at_risk_threshold_days=3)
    j = create(client)
    assert j['flags'] == []
    clock(client, '2026-10-04T00:01:00Z')
    assert get(client, j)['flags'] == ['at_risk']


def test_dashboard_picker_unknown_session_and_escaping(client):
    assert 'name="session_id"' in client.get('/dashboard/').text
    assert client.get('/dashboard/?session_id=nope').status_code == 404
    setup(client)
    client.post('/system/incidents', headers=headers(), json={'title': '<script>x</script>',
                                                               'discovery_date': '2026-10-01'})
    page = client.get('/dashboard/?session_id=test-session').text
    assert '<script>x' not in page and '&lt;script&gt;x' in page
