from tracer.metrics import MAX_OPERATIONS, OTHER, Metrics, operation


def test_operation_names_replace_ids():
    assert operation('GET', '/system/incidents/incident-3f2a9c1e5b7d') == 'GET /system/incidents/{id}'
    assert operation('POST', '/system/incidents/incident-1a2b3c4d/drafts') == 'POST /system/incidents/{id}/drafts'
    assert operation('GET', '/system/test/report/7d4e5f6a8b90c1d2') == 'GET /system/test/report/{id}'
    assert operation('GET', '/health') == 'GET /health'
    assert operation('GET', '/system/docs') == 'GET /system/docs'


def test_unknown_paths_share_one_bucket_past_the_cap():
    metrics = Metrics()
    for n in range(MAX_OPERATIONS + 5):
        metrics.record(f'GET /scan{n}', 404, 0.001)
    ops = metrics.snapshot()['operations']
    assert len(ops) == MAX_OPERATIONS + 1 and ops[OTHER]['requests'] == 5


def test_metrics_endpoint_reports_requests_errors_and_database(client):
    sid = 'metrics-session-1'
    assert client.post('/system/test/setup', json={'session_id': sid, 'setup': {}}).status_code == 201
    assert client.get('/health').status_code == 200
    headers = {'X-Test-Run': sid, 'X-User-Id': 'u', 'X-User-Role': 'Responder'}
    assert client.get('/system/incidents/incident-00000000', headers=headers).status_code == 404
    body = client.get('/metrics').json()
    ops = body['operations']
    assert ops['POST /system/test/setup']['requests'] == 1
    assert ops['GET /system/incidents/{id}']['client_errors_4xx'] == 1
    assert ops['GET /health']['p95_ms'] is not None
    facing = body['customer_facing']
    assert facing['requests'] >= 3 and facing['server_errors_5xx'] == 0 and facing['availability'] == 1.0
    assert body['internal']['database']['status'] == 'ok' and body['internal']['database']['latency_ms'] >= 0
    assert body['version'] and body['instance']['uptime_seconds'] >= 0


def test_drafting_unavailable_counts_as_a_server_error():
    metrics = Metrics()
    metrics.record('POST /system/incidents/{id}/drafts', 201, 2.0)
    metrics.record('POST /system/incidents/{id}/drafts', 503, 60.0)
    drafting = metrics.snapshot()['customer_facing']['drafting']
    assert drafting == {'requests': 2, 'unavailable_503': 1, 'p95_ms': 60000.0}
