"""Fixed isolated AgencyTransfer prerequisites and observable native provider-lock ordering.
No handler replacement, OTP relay, or provider-offer acceptance.
"""
import threading
from datetime import datetime, timezone
from fastapi import HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import event, text
from app.db.session import engine, SessionLocal
assert engine.url.host == '127.0.0.1' and engine.url.port == 55957 and engine.url.database == 'company_ops_fixture'
STATE = {'ids': [], 'provider_id': None, 'mode': None}
READY = threading.Event()
RELEASE = threading.Event()
MARKER = 'QA C M09-13 eligibility prerequisite'

class Setup(BaseModel):
    booking_pk: int
    count: int = Field(default=1, ge=1, le=2)
class Arm(BaseModel):
    transfer_id: int
    mode: str

def install(app):
    @app.post('/__fixture/batchc/transfer-setup')
    def setup(body: Setup):
        from app.db.models.cab_booking import CabBooking
        from app.db.models.driver import Driver
        from app.db.models.user import User
        from app.db.models.agency_transfer import AgencyTransfer
        with SessionLocal() as db:
            b = db.get(CabBooking, body.booking_pk)
            if not b or b.booking_id != 'QA-B-REVIEW': raise HTTPException(400, 'Declared saved QA package required')
            actor = db.query(User).filter_by(email='agent@example.com').one()
            ids=[]; drivers=[]
            for n in range(body.count):
                d=Driver(aggregator_id=b.provider_id,name=f'QA M09-13 Transfer Driver {n}',email=f'qa.m0913.{n}@example.com',phone=f'555091300{n}',vehicle_number=f'QA-M0913-{n}',vehicle_type='ac',vehicle_name='QA Sedan',status='Available',is_temp_password=0)
                db.add(d); db.flush()
                t=AgencyTransfer(agency_id=b.agency_id,vessel_call_id=b.vessel_call_id,provider_id=b.provider_id,assignment_ids=[b.crew_assignment_id],movement_type='SIGN_ON',pickup='QA eligibility airport',destination='QA original gangway',travel_at=datetime.now(timezone.utc),status='ACCEPTED',created_by_user_id=actor.id,requirements=MARKER)
                db.add(t);db.flush();ids.append(t.id);drivers.append(d.id)
            db.commit()
            STATE.clear();STATE.update(ids=ids,provider_id=b.provider_id,mode=None);READY.clear();RELEASE.clear()
            return {'transfer_ids':ids,'driver_ids':drivers,'provider_id':b.provider_id,'fixture_only':True,'scope':'Saved accepted transport, not creation/acceptance entitlement evidence'}

    def suspend_worker(hold):
        try:
            with engine.connect() as conn:
                trans=conn.begin();STATE['suspend_pid']=conn.execute(text('select pg_backend_pid()')).scalar_one();STATE['suspend_requested']=True
                conn.execute(text("update aggregator_profiles set status='Suspended' where id=:id"),{'id':STATE['provider_id']})
                STATE['suspend_update_obtained']=True
                if hold:
                    READY.set()
                    if not RELEASE.wait(25):
                        trans.rollback();STATE['error']='Suspension hold timed out and rolled back';return
                trans.commit();STATE['suspend_committed']=True
        except Exception as exc:STATE['error']=type(exc).__name__

    @event.listens_for(engine,'after_cursor_execute')
    def native_provider_share(conn,cursor,statement,parameters,context,executemany):
        sql=statement.lower()
        if STATE.get('mode')!='start-first' or 'from aggregator_profiles' not in sql or 'for share' not in sql or STATE.get('start_pid'):return
        STATE['start_pid']=conn.connection.driver_connection.get_backend_pid();READY.set()
        if not RELEASE.wait(25):STATE['error']='Native start share-lock hold timed out'

    @app.post('/__fixture/batchc/transfer-lock-arm')
    def arm(body: Arm):
        if body.transfer_id not in STATE.get('ids',[]) or body.mode not in ('start-first','suspend-first'):raise HTTPException(400,'Fixed declared transfer and lock order required')
        READY.clear();RELEASE.clear();STATE.update(mode=body.mode,start_pid=None,suspend_pid=None,suspend_requested=False,suspend_update_obtained=False,suspend_committed=False,error=None)
        if body.mode=='suspend-first':threading.Thread(target=suspend_worker,args=(True,),daemon=True).start()
        return {'armed':True,'mode':body.mode}

    @app.post('/__fixture/batchc/transfer-suspend')
    def suspend():
        if STATE.get('mode')!='start-first' or not READY.is_set() or STATE.get('suspend_requested'):raise HTTPException(400,'Native start must hold share lock first')
        threading.Thread(target=suspend_worker,args=(False,),daemon=True).start()
        return {'requested':True}

    @app.get('/__fixture/batchc/transfer-lock-status')
    def status():
        holder=STATE.get('start_pid') if STATE.get('mode')=='start-first' else STATE.get('suspend_pid')
        with engine.connect() as conn:
            waits=[dict(x) for x in conn.execute(text("select pid,wait_event_type,wait_event,pg_blocking_pids(pid) blockers from pg_stat_activity where datname=current_database() and wait_event_type='Lock'")).mappings() if holder in x['blockers']]
        return {**STATE,'ready':READY.is_set(),'blocking_waits':waits,'release_set':RELEASE.is_set()}

    @app.post('/__fixture/batchc/transfer-lock-release')
    def release():
        RELEASE.set();return {'released':True}
