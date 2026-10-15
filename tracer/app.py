import os
from pathlib import Path

from fastapi import FastAPI

from .store import Store
from .system import build_system
from .tester import build_tester


def create_app(db_path=None, client_factory=None, suite_factory=None):
    store = Store(db_path or os.environ.get('TRACER_DB_PATH', 'data/tracer.sqlite3'))
    app = FastAPI(title='Tracer Phase 3', version='1.1.0-phase3')
    app.state.store = store
    system = build_system(store)
    options = {'client_factory': client_factory}
    if suite_factory:
        options['suite_factory'] = suite_factory
    tester = build_tester(store, **options)
    app.mount('/system', system)
    app.mount('/tester', tester)
    app.state.system, app.state.tester = system, tester

    @app.get('/health')
    async def health():
        return {'status': 'ok', 'phase': 3}

    return app


app = create_app()
