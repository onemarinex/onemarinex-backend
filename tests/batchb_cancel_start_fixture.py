"""QA-only ordering of two native Driver-start/Crew-cancel transactions.

Only the disposable loopback database is permitted. No provider claim route is
intercepted and no business response or source handler is replaced.
"""
from contextvars import ContextVar
import threading
from typing import Literal
from pydantic import BaseModel,Field
from sqlalchemy import event
from sqlalchemy.orm import Session
from app.db.session import engine
assert engine.url.host=='127.0.0.1' and engine.url.port==55957 and engine.url.database=='company_ops_fixture'
ROLE=ContextVar('qa_cancel_start_role',default=None)
STATE={'gate':None}
class Arm(BaseModel):
    booking_pk:int=Field(gt=0)
    booking_id:str
    winner:Literal['crew','driver']
def install(app):
    @app.middleware('http')
    async def bind_role(request,call_next):
        g=STATE['gate'];role=None
        if g:
            if request.url.path==f"/api/v1/crew/cab/bookings/{g['booking_id']}/cancel":role='crew'
            elif request.url.path==f"/api/v1/drivers/rides/{g['booking_pk']}/start":role='driver'
        token=ROLE.set(role)
        try:return await call_next(request)
        finally:ROLE.reset(token)
    def wait(g,key,role):
        if not g[key].wait(20):
            with g['mutex']:g['events'].append({'event':'scheduling-timeout','role':role,'waiting_for':key});g['invalid']=True
            raise RuntimeError('QA native cancellation/start schedule timeout;not product evidence')
    @event.listens_for(engine,'before_cursor_execute')
    def order_native_lock(conn,cursor,statement,parameters,context,executemany):
        g=STATE['gate'];role=ROLE.get();sql=statement.lower()
        if not g or role not in {'crew','driver'} or not sql.lstrip().startswith('select') or 'from cab_bookings' not in sql or 'for update' not in sql:return
        with g['mutex']:
            if role in g['pids']:return
            pid=cursor.connection.get_backend_pid();g['pids'][role]=pid;g['events'].append({'event':'native-lock-reached','role':role,'pid':pid});g[role].set()
        wait(g,'driver' if role=='crew' else 'crew',role)
        if role!=g['winner']:wait(g,'committed',role)
        with g['mutex']:g['events'].append({'event':'native-lock-executing','role':role,'pid':pid})
    @event.listens_for(Session,'after_commit')
    def native_commit(session):
        g=STATE['gate'];role=ROLE.get()
        if g and role==g['winner'] and role in g['pids'] and not g['committed'].is_set():
            with g['mutex']:g['events'].append({'event':'native-winner-committed','role':role,'pid':g['pids'][role]});g['committed'].set()
    def out():
        g=STATE['gate']
        if not g:return {'armed':False}
        with g['mutex']:return {'armed':True,'booking_pk':g['booking_pk'],'winner':g['winner'],'pids':dict(g['pids']),'events':list(g['events']),'winner_committed':g['committed'].is_set(),'invalid':g['invalid'],'cleanup_release':g['cleanup_release']}
    @app.post('/__fixture/batchb/cancel-start-order')
    def arm(body:Arm):
        STATE['gate']={**body.model_dump(),'crew':threading.Event(),'driver':threading.Event(),'committed':threading.Event(),'mutex':threading.RLock(),'pids':{},'events':[],'invalid':False,'cleanup_release':False};return out()
    @app.get('/__fixture/batchb/cancel-start-order')
    def status():return out()
    @app.post('/__fixture/batchb/cancel-start-release')
    def release():
        g=STATE['gate']
        if g:
            g['cleanup_release']=True
            for key in ['crew','driver','committed']:g[key].set()
        return {'released':True}
