"""QA-only two-request scheduling at the native read-receipt INSERT."""
import threading
from fastapi import HTTPException
from sqlalchemy import event
from app.db.session import engine
assert engine.url.host == '127.0.0.1' and engine.url.port == 55957 and engine.url.database == 'company_ops_fixture'
STATE = None
LOCK = threading.Lock()

def install(app):
    @app.post('/__fixture/batchc/notification-race')
    def arm():
        global STATE
        with LOCK:
            STATE = {'barrier': threading.Barrier(2), 'pids': [], 'events': []}
        return {'armed': True, 'participants': 2, 'placement': 'before native notification_reads INSERT after negative existence checks; no SQL/results changed'}

    @app.get('/__fixture/batchc/notification-race')
    def state():
        with LOCK:
            return {'pids': list(STATE['pids']) if STATE else [], 'events': list(STATE['events']) if STATE else []}

    @event.listens_for(engine, 'before_cursor_execute')
    def before(conn, cursor, statement, parameters, context, executemany):
        current = STATE
        if current is None or not statement.lower().lstrip().startswith('insert into notification_reads'):
            return
        pid = conn.connection.driver_connection.get_backend_pid()
        with LOCK:
            if pid in current['pids'] or len(current['pids']) >= 2:
                return
            current['pids'].append(pid)
            current['events'].append({'kind': 'native-insert-ready-after-negative-read', 'pid': pid})
        try:
            current['barrier'].wait(timeout=15)
            with LOCK:
                current['events'].append({'kind': 'native-insert-released', 'pid': pid})
        except threading.BrokenBarrierError:
            with LOCK:
                current['events'].append({'kind': 'barrier-timeout', 'pid': pid})
