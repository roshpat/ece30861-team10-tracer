"""Vercel-discoverable FastAPI entrypoint; importing never migrates PostgreSQL."""
from tracer.app import app

# Vercel imports `app` from this module; __all__ marks the import as a deliberate re-export.
__all__ = ['app']
