"""Read-only incident dashboard (REQ-09, REQ-10, REQ-11 display; AC-12 demonstration)."""
from html import escape

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse

from .businessdays import business_days_left
from .store import Store
from .system import FILING_FROM, present
from .validation import day, timestamp

STYLE = '''
:root{--fg:#1a1a1a;--bg:#fff;--muted:#5f6368;--line:#e2e2e2;--panel:#f7f7f7;--link:#0b5cad;
--warn-bg:#fff4d6;--warn-fg:#7a5200;--over-bg:#fde2e1;--over-fg:#a1160a;--risk-bg:#e8eefc;--risk-fg:#1f4aa8}
@media (prefers-color-scheme:dark){:root{--fg:#e6e6e6;--bg:#151515;--muted:#a0a0a0;--line:#333;
--panel:#1f1f1f;--link:#7ab7ff;--warn-bg:#3d2f00;--warn-fg:#ffd36b;--over-bg:#47100c;--over-fg:#ff9b90;
--risk-bg:#14244a;--risk-fg:#9bb8ff}}
body{font-family:system-ui,sans-serif;color:var(--fg);background:var(--bg);margin:0;line-height:1.45}
main{max-width:72rem;margin:0 auto;padding:1.5rem 1rem 3rem}
h1{font-size:1.5rem;margin:0 0 .25rem}p.meta{color:var(--muted);margin:0 0 1.25rem}
a{color:var(--link)}form{display:flex;gap:.5rem;flex-wrap:wrap;margin:0 0 1.25rem}
input{flex:1 1 18rem;padding:.45rem .6rem;border:1px solid var(--line);border-radius:6px;
background:var(--bg);color:var(--fg)}
button{padding:.45rem .9rem;border:1px solid var(--line);border-radius:6px;background:var(--panel);
color:var(--fg);cursor:pointer}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(9rem,1fr));gap:.75rem;margin-bottom:1.25rem}
.tile{background:var(--panel);border:1px solid var(--line);border-radius:8px;padding:.75rem}
.tile b{display:block;font-size:1.6rem;font-variant-numeric:tabular-nums}.tile span{color:var(--muted)}
.wrap{overflow-x:auto;border:1px solid var(--line);border-radius:8px}
table{border-collapse:collapse;width:100%;font-size:.92rem}
th,td{text-align:left;padding:.55rem .7rem;border-bottom:1px solid var(--line);white-space:nowrap}
th{background:var(--panel);font-weight:600}tr:last-child td{border-bottom:0}
td.num{font-variant-numeric:tabular-nums}code{font-size:.85em;color:var(--muted)}
.flag{display:inline-block;padding:.05rem .5rem;border-radius:999px;font-size:.8rem;font-weight:600;margin-right:.25rem}
.warning{background:var(--warn-bg);color:var(--warn-fg)}.overdue{background:var(--over-bg);color:var(--over-fg)}
.at_risk{background:var(--risk-bg);color:var(--risk-fg)}.empty{color:var(--muted);padding:1rem}
'''
LABELS = {'warning': 'Warning', 'overdue': 'Overdue', 'at_risk': 'At risk'}


def page(body, refresh=False):
    meta = '<meta http-equiv="refresh" content="15">' if refresh else ''
    return HTMLResponse(f'''<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">{meta}
<title>Tracer Dashboard</title><style>{STYLE}</style></head><body><main>
<h1>Tracer incident dashboard</h1>{body}</main></body></html>''')


def picker(sid=''):
    return (f'<form method="get"><input name="session_id" value="{escape(sid)}" '
            'placeholder="Test session ID" aria-label="Test session ID" required>'
            '<button type="submit">Show incidents</button></form>')


def row(incident, today):
    left = ''
    if incident['due_date'] and incident['state'] in FILING_FROM:
        due = day(incident['due_date'])
        left = 'past due' if today > due else str(business_days_left(today, due))
    badges = ''.join(f'<span class="flag {f}">{LABELS[f]}</span>' for f in incident['flags'])
    cells = [f"{escape(incident['title'])}<br><code>{escape(incident['incident_id'])}</code>",
             escape(incident['state']), escape(incident['required_form'] or '—'),
             escape(incident['due_date'] or '—'), left or '—', badges or '—']
    return '<tr>' + ''.join(f'<td{" class=num" if n in (3, 4) else ""}>{c}</td>'
                            for n, c in enumerate(cells)) + '</tr>'


def build_dashboard(store):
    app = FastAPI(title='Tracer Dashboard', docs_url=None, redoc_url=None, openapi_url=None)

    @app.get('/')
    async def dashboard(request: Request):
        sid = request.query_params.get('session_id', '').strip()
        if not sid:
            return page('<p class="meta">Enter a test session to see its incidents, deadlines and flags.</p>'
                        + picker())
        with store.transaction() as db:
            run = Store.run(db, sid)
            if run is None:
                return HTMLResponse(page('<p class="meta">Unknown test session.</p>' + picker(sid)).body,
                                    status_code=404)
            incidents = [present(i, run) for i in Store.snapshot(db, sid)['incidents']]
        today = timestamp(run['test_now'], 'test_now').date()
        counts = {f: sum(f in i['flags'] for i in incidents) for f in LABELS}
        tiles = [('Incidents', len(incidents))] + [(LABELS[f], counts[f]) for f in ('overdue', 'warning', 'at_risk')]
        rows = ''.join(row(i, today) for i in sorted(
            incidents, key=lambda i: (not i['flags'], i['due_date'] or '9999', i['incident_id'])))
        table = ('<div class="wrap"><table><thead><tr><th>Incident</th><th>State</th><th>Required form</th>'
                 '<th>Due date</th><th>Business days left</th><th>Flags</th></tr></thead><tbody>'
                 + rows + '</tbody></table></div>') if incidents else '<p class="empty">No incidents yet.</p>'
        meta = (f'<p class="meta">Session <code>{escape(sid)}</code> · {escape(run["registrant_type"])} registrant · '
                f'clock {escape(run["test_now"])} · at-risk after {run.get("at_risk_threshold_days", 7)} days · '
                'refreshes every 15 s</p>')
        return page(meta + picker(sid) + '<div class="tiles">' + ''.join(
            f'<div class="tile"><b>{n}</b><span>{label}</span></div>' for label, n in tiles) + '</div>' + table,
            refresh=True)

    return app
