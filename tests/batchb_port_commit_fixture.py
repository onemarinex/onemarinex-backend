"""One-shot scheduling immediately before the native final entitlement lock."""
import threading,time
from sqlalchemy import event
from app.db.session import engine
assert engine.url.host=='127.0.0.1' and engine.url.port==55957 and engine.url.database=='company_ops_fixture'
HOLD=None
@event.listens_for(engine,'before_cursor_execute')
def hold_final_lock(conn,cursor,statement,parameters,context,executemany):
    global HOLD
    sql=statement.lower();h=HOLD
    if h is None or h['taken'] or not sql.lstrip().startswith('select') or 'from vessels' not in sql or 'for update' not in sql:return
    h['taken']=True;h['pid']=conn.connection.driver_connection.get_backend_pid();h['entered_ns']=time.monotonic_ns();h['entered'].set();h['released_normally']=h['release'].wait(timeout=25);h['released_ns']=time.monotonic_ns()
def install(app):
    @app.post('/__fixture/batchb/port-commit-hold')
    def arm():
        global HOLD
        if HOLD is not None:HOLD['release'].set()
        HOLD={'taken':False,'pid':None,'entered':threading.Event(),'release':threading.Event(),'entered_ns':None,'released_ns':None,'released_normally':None}
        return {'armed':True,'match':'native final entitlement SELECT FROM vessels FOR UPDATE','scope':'No handler replacement;native lock and transaction ordering retained'}
    @app.get('/__fixture/batchb/port-commit-hold')
    def status():
        return {k:v for k,v in (HOLD or {}).items() if k not in {'entered','release'}}
    @app.post('/__fixture/batchb/port-commit-release')
    def release():
        if HOLD is not None:HOLD['release'].set()
        return {'released':HOLD is not None}
