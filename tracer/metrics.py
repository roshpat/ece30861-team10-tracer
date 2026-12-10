"""Request metrics for one running server instance: counts, status classes and latency per operation.

Vercel runs the service as serverless instances that start and stop on demand, so these counters
cover one instance since its start, not the whole deployment. Platform-wide numbers come from the
Vercel dashboard (docs/operations.md); this endpoint shows what the code itself observes.
"""
import re
import threading
import time
from collections import deque
from datetime import datetime, timezone

# A path segment with a digit and at least 8 characters is an ID (incident-…, draft-…, session IDs).
ID_SEGMENT = re.compile(r'^(?=.*\d)[A-Za-z0-9_.:-]{8,}$')
LATENCY_WINDOW = 500  # Latest requests kept per operation for percentiles.
MAX_OPERATIONS = 200  # Unknown paths (scanners, typos) beyond this share one bucket.
OTHER = 'other'
DRAFTS = 'POST /system/incidents/{id}/drafts'
TESTER_RUN = 'POST /tester/test/run'


def operation(method, path):
    parts = ['{id}' if ID_SEGMENT.match(part) else part for part in path.split('/')]
    return f"{method} {'/'.join(parts) or '/'}"


def percentile(values, share):
    if not values:
        return None
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(share * len(ordered)))]


class Metrics:
    def __init__(self):
        self.lock = threading.Lock()
        self.started = time.time()
        self.operations = {}

    def record(self, op, status, seconds):
        with self.lock:
            if op not in self.operations and len(self.operations) >= MAX_OPERATIONS:
                op = OTHER
            stats = self.operations.setdefault(op, {'count': 0, 'client_errors': 0, 'server_errors': 0,
                                                    'latency': deque(maxlen=LATENCY_WINDOW)})
            stats['count'] += 1
            stats['client_errors'] += 400 <= status < 500
            stats['server_errors'] += status >= 500
            stats['latency'].append(seconds * 1000)

    def snapshot(self):
        with self.lock:
            operations = {op: {'requests': s['count'], 'client_errors_4xx': s['client_errors'],
                               'server_errors_5xx': s['server_errors'],
                               'p50_ms': _round(percentile(s['latency'], 0.50)),
                               'p95_ms': _round(percentile(s['latency'], 0.95)),
                               'max_ms': _round(max(s['latency'], default=None))}
                          for op, s in sorted(self.operations.items())}
            latencies = [v for s in self.operations.values() for v in s['latency']]
        requests = sum(o['requests'] for o in operations.values())
        server_errors = sum(o['server_errors_5xx'] for o in operations.values())
        drafts = operations.get(DRAFTS, {})
        runs = operations.get(TESTER_RUN, {})
        return {
            'scope': 'This server instance since it started; Vercel may run several instances and '
                     'restarts reset the counters. See docs/operations.md.',
            'instance': {'started_at': datetime.fromtimestamp(self.started, timezone.utc).isoformat(),
                         'uptime_seconds': round(time.time() - self.started)},
            'customer_facing': {
                'requests': requests,
                'availability': round(1 - server_errors / requests, 4) if requests else None,
                'server_errors_5xx': server_errors,
                'client_errors_4xx': sum(o['client_errors_4xx'] for o in operations.values()),
                'p95_ms': _round(percentile(latencies, 0.95)),
                'drafting': {'requests': drafts.get('requests', 0),
                             'unavailable_503': drafts.get('server_errors_5xx', 0),
                             'p95_ms': drafts.get('p95_ms')},
            },
            'internal': {
                'tester_runs': {'requests': runs.get('requests', 0), 'aborted_500': runs.get('server_errors_5xx', 0),
                                'p95_seconds': _round(runs['p95_ms'] / 1000) if runs.get('p95_ms') else None},
            },
            'operations': operations,
        }


def _round(value):
    return None if value is None else round(value, 1)


class MetricsMiddleware:
    """Pure ASGI middleware, so streamed and long-running responses are timed without buffering."""

    def __init__(self, app, metrics):
        self.app, self.metrics = app, metrics

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http':
            await self.app(scope, receive, send)
            return
        start = time.perf_counter()
        status = {'code': 500}  # An exception before the response starts counts as a server error.

        async def send_with_status(message):
            if message['type'] == 'http.response.start':
                status['code'] = message['status']
            await send(message)

        try:
            await self.app(scope, receive, send_with_status)
        finally:
            self.metrics.record(operation(scope['method'], scope['path']), status['code'],
                                time.perf_counter() - start)
