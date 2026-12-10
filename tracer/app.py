import os
import time
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse

from . import RELEASE_VERSION
from .dashboard import build_dashboard
from .metrics import Metrics, MetricsMiddleware
from .store import Store
from .system import build_system
from .tester import build_tester

LOCAL_ENV_FILE = Path(__file__).resolve().parents[1] / '.env.local'


def load_local_llm_settings(path=LOCAL_ENV_FILE):
    """Read only GEMINI_* settings from a local, git-ignored .env.local for development.

    Other keys in that file (such as a production DATABASE_URL) are deliberately ignored, so a
    local server never touches deployed data. On Vercel the settings come from its environment.
    """
    if os.environ.get('VERCEL') or not path.is_file():
        return
    for line in path.read_text(encoding='utf-8').splitlines():
        key, sep, value = line.strip().partition('=')
        if sep and key.startswith('GEMINI_') and key not in os.environ:
            os.environ[key] = value.strip().strip('"').strip("'")


# Static landing page so the bare base URL points visitors at the APIs instead of a 404.
LANDING = '''<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Tracer - Team 10</title>
<style>
body{font-family:system-ui,sans-serif;max-width:40rem;margin:3rem auto;padding:0 1rem;line-height:1.5;
color:#1a1a1a;background:#fff}
a{color:#0b5cad}code{background:#f2f2f2;padding:0 .25rem;border-radius:3px}
li{margin:.5rem 0}
@media (prefers-color-scheme:dark){body{color:#e6e6e6;background:#151515}a{color:#7ab7ff}code{background:#2a2a2a}}
</style></head><body>
<h1>Tracer &mdash; Team 10</h1>
<p>Phase 6 service for tracking cybersecurity incidents, evidence, human materiality
determinations, Form 8-K/6-K deadlines, filings, amendments, LLM-drafted disclosures with
evidence citations, and an append-only audit trail (SEC Form 8-K Item 1.05).</p>
<ul>
<li><a href="system/docs">System API docs</a> &mdash; base URL <code>/system</code></li>
<li><a href="tester/docs">Tester API docs</a> &mdash; base URL <code>/tester</code></li>
<li><a href="dashboard">Incident dashboard</a> &mdash; deadlines and flags per test session</li>
<li><a href="health">Health check</a> and <a href="metrics">metrics</a></li>
</ul>
<p>System operations need the <code>X-Test-Run</code>, <code>X-User-Id</code> and
<code>X-User-Role</code> headers; start a session with <code>POST /system/test/setup</code>.</p>
</body></html>'''


def create_app(db_path=None, client_factory=None, suite_factory=None, llm_client_factory=None):
    load_local_llm_settings()
    database = db_path or os.environ.get('DATABASE_URL')
    if not database:
        if os.environ.get('VERCEL'):
            raise RuntimeError('DATABASE_URL is required on Vercel; local SQLite is not persistent')
        database = os.environ.get('TRACER_DB_PATH', 'data/tracer.sqlite3')
    store = Store(database)
    app = FastAPI(title='Tracer Phase 6', version=RELEASE_VERSION)
    app.state.store = store
    metrics = app.state.metrics = Metrics()
    app.add_middleware(MetricsMiddleware, metrics=metrics)
    system = build_system(store, llm_client_factory)
    options = {'client_factory': client_factory}
    if suite_factory:
        options['suite_factory'] = suite_factory
    tester = build_tester(store, **options)

    # Exact base paths must precede mounts to avoid a trailing-slash redirect.
    # Metadata is public; /health remains the database readiness check.
    @app.get('/system', include_in_schema=False)
    async def system_info(request: Request):
        return {'service': system.title, 'version': app.version, 'status': 'ok',
                'documentation_url': str(request.base_url) + 'system/docs'}

    @app.get('/tester', include_in_schema=False)
    async def tester_info(request: Request):
        return {'service': tester.title, 'version': app.version, 'status': 'ok',
                'documentation_url': str(request.base_url) + 'tester/docs'}

    app.mount('/system', system)
    app.mount('/tester', tester)
    app.mount('/dashboard', build_dashboard(store))
    app.state.system, app.state.tester = system, tester

    @app.get('/', include_in_schema=False)
    async def landing():
        return HTMLResponse(LANDING)

    @app.get('/health')
    async def health():
        try:
            store.check()
        except Exception:
            return JSONResponse({'status': 'unavailable', 'database': 'unavailable'}, status_code=503)
        return {'status': 'ok', 'phase': 6}

    @app.get('/metrics')
    async def metrics_view():
        """Health and usage of this instance: availability, latency per operation, drafting and
        tester-run outcomes, and database round-trip time. See docs/operations.md."""
        start = time.perf_counter()
        try:
            store.check()
            database = {'status': 'ok'}
        except Exception:
            database = {'status': 'unavailable'}
        database['latency_ms'] = round((time.perf_counter() - start) * 1000, 1)
        snapshot = metrics.snapshot()
        snapshot['internal']['database'] = database
        return {'service': 'Tracer', 'version': app.version, **snapshot}

    return app


app = create_app()
