"""QA observation of two genuine correct-OTP start paths; no attempt policy changes."""
import threading
from contextvars import ContextVar
from typing import Literal
from pydantic import BaseModel,Field
from fastapi import HTTPException
from sqlalchemy import event
from sqlalchemy.orm import Session
from app.db.session import engine,SessionLocal
assert engine.url.host=='127.0.0.1' and engine.url.port==55957 and engine.url.database=='company_ops_fixture'
ROLE=ContextVar('batchc_start_writer',default=None);STATE={'gate':None}
class Arm(BaseModel):
    booking_pk:int=Field(gt=0)
    winner:Literal['driver','magic']
def install(app):
    @app.middleware('http')
    async def identify(request,call_next):
        g=STATE['gate'];r=None;p=request.url.path
        if g and request.method=='POST':
            if p==f"/api/v1/drivers/rides/{g['booking_pk']}/start":r='driver'
            elif p.startswith('/api/v1/bookings/magic/') and p.endswith('/verify-otp'):r='magic'
        token=ROLE.set(r)
        try:return await call_next(request)
        finally:ROLE.reset(token)
    @event.listens_for(engine,'before_cursor_execute')
    def before(conn,cursor,statement,parameters,context,executemany):
        g=STATE['gate'];r=ROLE.get();sql=statement.lower()
        if not g or r not in {'driver','magic'} or not sql.lstrip().startswith('select') or 'from cab_bookings' not in sql or 'for update' not in sql:return
        with g['mutex']:
            if r in g['pids']:return
            g['pids'][r]=cursor.connection.get_backend_pid();g['events'].append({'kind':'native-booking-lock-ready','role':r,'pid':g['pids'][r]});g[r].set()
        for key in [('magic' if r=='driver' else 'driver')]+(['committed','allow_loser'] if r!=g['winner'] else []):
            if not g[key].wait(20):g['invalid']=True;raise RuntimeError('QA native start schedule timeout')
    @event.listens_for(engine,'after_cursor_execute')
    def after(conn,cursor,statement,parameters,context,executemany):
        g=STATE['gate'];r=ROLE.get();sql=statement.lower().lstrip()
        if not g or r not in {'driver','magic'}:return
        if sql.startswith('select') and 'from cab_bookings' in sql and 'for update' in sql:
            with g['mutex']:g['events'].append({'kind':'native-booking-lock-acquired','role':r})
        if sql.startswith('update drivers set') and isinstance(parameters,dict) and 'status' in parameters:
            with g['mutex']:g['events'].append({'kind':'native-driver-status-write','role':r,'sets_busy':parameters['status']=='Busy','rows':cursor.rowcount})
    @event.listens_for(Session,'after_commit')
    def committed(session):
        g=STATE['gate'];r=ROLE.get()
        if g and r==g['winner'] and r in g['pids'] and not g['committed'].is_set():
            with g['mutex']:g['events'].append({'kind':'native-first-start-committed','role':r});g['committed'].set()
    def out():
        g=STATE['gate']
        if not g:return {'armed':False}
        with SessionLocal() as db:
            from app.db.models.cab_booking import CabBooking
            from app.db.models.driver_magic_link import DriverMagicLink
            b=db.get(CabBooking,g['booking_pk']);m=db.query(DriverMagicLink).filter_by(booking_id=b.id).one()
            counters={'booking':{'failed_attempts':b.otp_failed_attempts,'last_attempt_at':b.otp_last_attempt_at,'locked_until':b.otp_locked_until},'link':{'failed_attempts':m.otp_failed_attempts,'last_attempt_at':m.otp_last_attempt_at,'locked_until':m.otp_locked_until,'verified_at':m.otp_verified_at}}
        with g['mutex']:return {**{k:g[k] for k in ['booking_pk','winner','pids','events','invalid','cleanup_release']},'winner_committed':g['committed'].is_set(),'loser_allowed':g['allow_loser'].is_set(),'counters':counters,'secrets_collected':False}
    @app.post('/__fixture/batchc/start-order')
    def arm(body:Arm):
        from app.db.models.cab_booking import CabBooking
        with SessionLocal() as db:
            b=db.get(CabBooking,body.booking_pk)
            if b is None or getattr(b.status,'value',b.status) not in {'driver_assigned','driver_accepted'} or b.trip_started_at:raise HTTPException(400,'Original assigned unstarted synthetic booking required')
        STATE['gate']={**body.model_dump(),'driver':threading.Event(),'magic':threading.Event(),'committed':threading.Event(),'allow_loser':threading.Event(),'mutex':threading.RLock(),'pids':{},'events':[],'invalid':False,'cleanup_release':False};return out()
    @app.get('/__fixture/batchc/start-order')
    def state():return out()
    @app.post('/__fixture/batchc/start-order/allow-loser')
    def allow():
        g=STATE['gate']
        if not g or not g['committed'].is_set():raise HTTPException(409,'Winner has not committed')
        g['allow_loser'].set();return {'released_after_native_commit':True,'attempt_limits_changed':False}
    @app.post('/__fixture/batchc/start-order/cleanup')
    def cleanup():
        g=STATE['gate']
        if g:
            g['cleanup_release']=True
            for k in ['driver','magic','committed','allow_loser']:g[k].set()
        return {'released':True}
