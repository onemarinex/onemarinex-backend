"""QA scheduling for normal first declines from a fresh original offer audience.

Accept paths, identity overrides and notification transport are never modified.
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
ROLE=ContextVar('qa_normal_decline_route',default=None);STATE={'gate':None}
class Arm(BaseModel):
    booking_pk:int=Field(gt=0)
    booking_id:str
    provider_ids:list[int]=Field(min_length=2,max_length=2)
    winner:Literal['canonical','alias']
def install(app):
    @app.middleware('http')
    async def route_role(request,call_next):
        g=STATE['gate'];role=None
        if g:
            if request.url.path==f"/api/v1/bookings/{g['booking_id']}/reject":role='canonical'
            elif request.url.path=='/api/v1/aggregators/dashboard/decline-ride' and request.query_params.get('booking_id')==g['booking_id']:role='alias'
        token=ROLE.set(role)
        try:return await call_next(request)
        finally:ROLE.reset(token)
    def wait(g,key):
        if not g[key].wait(20):g['invalid']=True;raise RuntimeError('QA normal-decline ordering timeout;not product assertion')
    @event.listens_for(engine,'before_cursor_execute')
    def order(conn,cursor,statement,parameters,context,executemany):
        g=STATE['gate'];role=ROLE.get();sql=statement.lower()
        if not g or role not in {'canonical','alias'} or not sql.lstrip().startswith('select') or 'from cab_bookings' not in sql or 'for update' not in sql:return
        with g['mutex']:
            if role in g['pids']:return
            pid=cursor.connection.get_backend_pid();g['pids'][role]=pid;g['events'].append({'event':'native-first-decline-lock-reached','role':role,'pid':pid});g[role].set()
        wait(g,'alias' if role=='canonical' else 'canonical')
        if role!=g['winner']:wait(g,'committed')
        with g['mutex']:g['events'].append({'event':'native-lock-executing','role':role,'pid':pid})
    @event.listens_for(Session,'after_commit')
    def committed(session):
        g=STATE['gate'];role=ROLE.get()
        if g and role==g['winner'] and role in g['pids'] and not g['committed'].is_set():
            with g['mutex']:g['events'].append({'event':'native-first-decline-committed','role':role,'pid':g['pids'][role]});g['committed'].set()
    def out():
        g=STATE['gate']
        if not g:return {'armed':False}
        with g['mutex']:return {k:g[k] for k in ['booking_pk','winner','pids','events','invalid','cleanup_release']}
    @app.post('/__fixture/batchb/normal-decline-order')
    def arm(body:Arm):
        from app.db.models.cab_booking import CabBooking
        from app.db.models.booking_provider_rejection import BookingProviderRejection
        from app.db.models.aggregator_profile import AggregatorProfile
        from app.services.booking_service import original_offer_ids
        with SessionLocal() as db:
            b=db.get(CabBooking,body.booking_pk);ids=set(body.provider_ids)
            if b is None or b.booking_id!=body.booking_id or getattr(b.status,'value',b.status)!='pending_provider_response' or db.query(BookingProviderRejection).filter_by(booking_id=b.id).count() or not ids.issubset(original_offer_ids(db,b.id)) or db.query(AggregatorProfile).filter(AggregatorProfile.id.in_(ids),AggregatorProfile.status=='Active',AggregatorProfile.operating_port_id==b.port_id).count()!=2:raise HTTPException(400,'Only two active original-audience providers with no prior declines on a fresh pending booking')
        STATE['gate']={**body.model_dump(),'canonical':threading.Event(),'alias':threading.Event(),'committed':threading.Event(),'mutex':threading.RLock(),'pids':{},'events':[],'invalid':False,'cleanup_release':False};return out()
    @app.get('/__fixture/batchb/normal-decline-order')
    def status():return out()
    @app.post('/__fixture/batchb/normal-decline-release')
    def release():
        g=STATE['gate']
        if g:
            g['cleanup_release']=True
            for key in ['canonical','alias','committed']:g[key].set()
        return {'released':True}
