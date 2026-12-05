"""Disposable QA observation/scheduling of native original Driver return writers.

No application handler,identity,notification transport or booking field is changed.
"""
import threading
from contextvars import ContextVar
from typing import Literal
from pydantic import BaseModel,Field
from fastapi import HTTPException
from sqlalchemy import event
from sqlalchemy.orm import Session
from app.db.session import engine,SessionLocal
assert engine.url.host=='127.0.0.1' and engine.url.port==55957 and engine.url.database=='company_ops_fixture'
ROLE=ContextVar('qa_batchc_original_return_writer',default=None);STATE={'gate':None}
class Arm(BaseModel):
    booking_pk:int=Field(gt=0)
    booking_id:str
    winner:Literal['reach','complete']
    carrier:Literal['magic','portal']
def install(app):
    @app.middleware('http')
    async def role(request,call_next):
        g=STATE['gate'];value=None;p=request.url.path
        if g:
            if p.startswith('/api/v1/bookings/magic/') and p.endswith('/stops/trip_end/reached'):value='reach'
            elif (g['carrier']=='magic' and p.startswith('/api/v1/bookings/magic/') and p.endswith('/complete-ride')) or (g['carrier']=='portal' and p==f"/api/v1/bookings/{g['booking_id']}/complete-trip"):value='complete'
        token=ROLE.set(value)
        try:return await call_next(request)
        finally:ROLE.reset(token)
    def wait(g,key):
        if not g[key].wait(20):g['invalid']=True;raise RuntimeError('QA original return ordering timeout;not product verdict')
    @event.listens_for(engine,'before_cursor_execute')
    def order(conn,cursor,statement,parameters,context,executemany):
        g=STATE['gate'];r=ROLE.get();sql=statement.lower()
        if not g or r not in {'reach','complete'} or not sql.lstrip().startswith('select') or 'from driver_magic_links' not in sql or 'for update' not in sql:return
        with g['mutex']:
            if r in g['pids']:return
            pid=cursor.connection.get_backend_pid();g['pids'][r]=pid;g['events'].append({'event':'native-original-link-lock-reached','role':r,'pid':pid});g[r].set()
        wait(g,'complete' if r=='reach' else 'reach')
        if r!=g['winner']:wait(g,'committed')
        with g['mutex']:g['events'].append({'event':'native-lock-executing','role':r,'pid':pid})
    @event.listens_for(Session,'after_commit')
    def committed(session):
        g=STATE['gate'];r=ROLE.get()
        if g and r==g['winner'] and r in g['pids'] and not g['committed'].is_set():
            with g['mutex']:g['events'].append({'event':'first-native-return-writer-committed','role':r,'pid':g['pids'][r]});g['committed'].set()
    def out():
        g=STATE['gate']
        if not g:return {'armed':False}
        with g['mutex']:return {k:g[k] for k in ['booking_pk','winner','carrier','pids','events','invalid','cleanup_release']}
    @app.post('/__fixture/batchc/return-order')
    def arm(body:Arm):
        from app.db.models.cab_booking import CabBooking
        from app.db.models.driver_magic_link import DriverMagicLink,DriverMagicLinkReachEvent
        with SessionLocal() as db:
            b=db.get(CabBooking,body.booking_pk);link=db.query(DriverMagicLink).filter_by(booking_id=body.booking_pk).one_or_none()
            if b is None or b.booking_id!=body.booking_id or getattr(b.status,'value',b.status)!='on_trip' or link is None or link.otp_verified_at is None or db.query(DriverMagicLinkReachEvent).filter_by(magic_link_id=link.id,stop_id='trip_end').count():raise HTTPException(400,'Original ON_TRIP,verified bound link and no prior final return required')
        STATE['gate']={**body.model_dump(),'reach':threading.Event(),'complete':threading.Event(),'committed':threading.Event(),'mutex':threading.RLock(),'pids':{},'events':[],'invalid':False,'cleanup_release':False};return out()
    @app.get('/__fixture/batchc/return-order')
    def status():return out()
    @app.post('/__fixture/batchc/return-release')
    def release():
        g=STATE['gate']
        if g:
            g['cleanup_release']=True
            for key in ['reach','complete','committed']:g[key].set()
        return {'released':True}
