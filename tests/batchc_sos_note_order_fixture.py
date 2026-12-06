"""QA-only scheduling of original SOS close/update writers; no handler replacements."""
import threading
from contextvars import ContextVar
from typing import Literal
from pydantic import BaseModel, Field
from fastapi import HTTPException
from sqlalchemy import event
from sqlalchemy.orm import Session
from app.db.session import engine, SessionLocal
assert engine.url.host=='127.0.0.1' and engine.url.port==55957 and engine.url.database=='company_ops_fixture'
ROLE=ContextVar('batchc_sos_note_writer',default=None)
STATE={'gate':None}
class Arm(BaseModel):
    sos_id:int=Field(gt=0)
    winner:Literal['close','note']
def install(app):
    @app.middleware('http')
    async def identify(request, call_next):
        g=STATE['gate'];r=None
        if g:
            if request.method=='PATCH' and request.url.path==f"/api/v1/sos/{g['sos_id']}/status":r='close'
            elif request.method=='POST' and request.url.path==f"/api/v1/sos/{g['sos_id']}/notes":r='note'
        token=ROLE.set(r)
        try:return await call_next(request)
        finally:ROLE.reset(token)
    @event.listens_for(engine,'before_cursor_execute')
    def order(conn,cursor,statement,parameters,context,executemany):
        g=STATE['gate'];r=ROLE.get();sql=statement.lower()
        if not g or r not in {'close','note'} or not sql.lstrip().startswith('select') or 'from crew_sos_requests' not in sql or 'for update' not in sql:return
        with g['mutex']:
            if r in g['pids']:return
            g['pids'][r]=cursor.connection.get_backend_pid();g['events'].append({'kind':'native-case-lock-ready','role':r,'pid':g['pids'][r]});g[r].set()
        for key in [('note' if r=='close' else 'close')]+(['committed'] if r!=g['winner'] else []):
            if not g[key].wait(20):g['invalid']=True;raise RuntimeError('QA SOS scheduling timeout')
        with g['mutex']:g['events'].append({'kind':'native-case-lock-executing','role':r})
    @event.listens_for(Session,'after_commit')
    def commit(session):
        g=STATE['gate'];r=ROLE.get()
        if g and r==g['winner'] and r in g['pids'] and not g['committed'].is_set():
            with g['mutex']:g['events'].append({'kind':'winning-native-commit-confirmed','role':r});g['committed'].set()
    def out():
        g=STATE['gate']
        if not g:return {'armed':False}
        with g['mutex']:return {k:g[k] for k in ['sos_id','winner','pids','events','invalid','cleanup_release']}
    @app.post('/__fixture/batchc/sos-note-order')
    def arm(body:Arm):
        from app.db.models.crew_sos import CrewSos
        with SessionLocal() as db:
            s=db.get(CrewSos,body.sos_id)
            if s is None or s.status not in {'ACTIVE','ACKNOWLEDGED'}:raise HTTPException(400,'Existing open synthetic case required')
        STATE['gate']={**body.model_dump(),'close':threading.Event(),'note':threading.Event(),'committed':threading.Event(),'mutex':threading.RLock(),'pids':{},'events':[],'invalid':False,'cleanup_release':False}
        return out()
    @app.get('/__fixture/batchc/sos-note-order')
    def state():return out()
    @app.post('/__fixture/batchc/sos-note-order/release')
    def release():
        g=STATE['gate']
        if g:
            g['cleanup_release']=True
            for k in ['close','note','committed']:g[k].set()
        return {'released':True}
