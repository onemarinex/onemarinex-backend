"""QA-only loopback synthetic observer; genuine current pinned routes remain."""
from company_operations_browser_fixture import app, fixture, outbox
from app.db.session import engine, SessionLocal
from app.api.v1 import registration
import batcha_observer
assert engine.url.host=='127.0.0.1' and engine.url.port==55957 and engine.url.database=='company_ops_fixture'
app.include_router(registration.router,prefix='/api/v1/registration')
batcha_observer.install(app)
@app.get('/__fixture/reverify/contracts')
def contracts():
    return {'synthetic_only':True,'routes':[{'path':r.path,'methods':sorted(r.methods or [])} for r in app.routes if hasattr(r,'methods')], 'schema_setup':'Existing metadata/fleet fixture; this does not certify migration acceptance.'}

from app.db.models.agent_profile import AgentProfile
from app.db.models.port_rule import PortRule
from app.db.models.port import Port
from app.db.models.user import User
from test_company_operations_http import OperationsHTTP
@app.post('/__fixture/reverify/reset')
def reset_synthetic_only():
    assert engine.url.database=='company_ops_fixture' and engine.url.host=='127.0.0.1'
    if CLOCK.is_file():set_clock(datetime(2027,1,19,8,0,tzinfo=timezone.utc))
    reset=OperationsHTTP(); reset.setUp()
    reset.port.name='Visakhapatnam'
    reset.port.code='port_visakhapatnam'
    reset.agency.agent_identifier='AG-QA-001'
    reset.agency2.agent_identifier='AG-QA-002'
    reset.agency.assigned_port=reset.port.code
    reset.agency2.assigned_port=reset.port.code
    reset.db.add(PortRule(port_name=reset.port.name,timezone='Asia/Kolkata'))
    reset.db.commit()
    # Reserve a high id block for live calls so seeded history can be genuinely
    # chronological (older calls inserted with lower ids than the live call).
    # No application code or schema is changed; ids stay opaque to the tests.
    from sqlalchemy import text
    reset.db.execute(text("select setval(pg_get_serial_sequence('vessel_calls','id'),1000000,false)"))
    reset.db.commit()
    result={'agent_id':reset.agent.id,'agency_id':reset.agency.id,'company_id':reset.company.id,'port_id':reset.port.id,'port_name':reset.port.name}
    reset.tearDown();outbox.clear()
    return result

from pydantic import BaseModel
from fastapi import HTTPException
from datetime import datetime,timezone,timedelta
from app.db.models.vessel import Vessel
from app.db.models.vessel_call import VesselCall,VesselCallActual
from app.db.models.cab_booking import CabBooking
from app.db.models.incident import Incident,IncidentType
from app.db.models.shipping_company import VesselRoleClaim
class HistorySeed(BaseModel):
    vessel_id:int
    out_of_order:bool=False
@app.post('/__fixture/reverify/history')
def seed_history(body:HistorySeed):
    with SessionLocal() as db:
        v=db.get(Vessel,body.vessel_id)
        if not v or not v.name.startswith('QA '):raise HTTPException(400,'Synthetic vessel only')
        w=db.query(VesselCall).filter_by(vessel_id=v.id,ended_at=None).one()
        user=db.query(User).filter_by(email='agent@example.com').one()
        now=datetime.now(timezone.utc)
        other_user=db.query(User).filter_by(email='otheragent@example.com').one()
        other_agency=db.query(AgentProfile).filter_by(user_id=other_user.id).one()
        existing_history=db.query(VesselCall).filter(VesselCall.vessel_id==v.id,VesselCall.ended_at.isnot(None)).all()
        if not existing_history:
            for index,(days,agency) in enumerate([(20,w.agency_id),(10,other_agency.id)]):
                # Chronological default: older calls keep lower ids than the live
                # call (normal insertion order). out_of_order preserves the former
                # fixture shape for the negative max(id) regression.
                synthetic_id={} if body.out_of_order else {'id':900000+v.id*2+index}
                db.add(VesselCall(**synthetic_id,vessel_id=v.id,agency_id=agency,port_id=w.port_id,vessel_name=v.name,imo_number=v.imo_number,agency_name='QA historical agency',port_name=w.port_name,port_timezone='Asia/Kolkata',started_at=now-timedelta(days=days),ended_at=now-timedelta(days=days-1),status='DEPARTED'))
        if db.get(VesselCallActual,(w.id,'ATA')) is None:
            db.add(VesselCallActual(call_id=w.id,event='ATA',occurred_at=now-timedelta(hours=1),actor_id=user.id,evidence_reference='QA synthetic fixture actual',port_timezone='Asia/Kolkata'))
        b=CabBooking(booking_id='QA-history-'+str(v.id),vessel_id=v.id,vessel_call_id=w.id,agency_id=w.agency_id,context_resolution='CONFIRMED_AGENCY',pickup_address='QA Gate',pickup_lat=17.72,pickup_lng=83.31,drop_address='QA Town',drop_lat=17.73,drop_lng=83.32,vehicle_type='ac',vehicle_name='QA Sedan',estimated_price=0,distance_km=1,status='completed',num_passengers=1,created_at=now,trip_completed_at=now)
        db.add(b)
        incident=Incident(incident_id='QA-HISTORY-'+str(v.id),type=IncidentType.CREW,title='QA historical event',description='Synthetic pre-existing stamp',vessel_id=v.id,vessel_call_id=w.id,agency_id=w.agency_id,context_resolution='CONFIRMED_AGENCY',created_at=now)
        db.add(incident)
        port=db.query(Port).filter_by(code='port_qaother').first()
        if port is None:
            port=Port(name='QA Other Port',code='qa_other');db.add(port);db.flush()
            db.add(PortRule(port_name=port.name,timezone='Asia/Kolkata'))
        from app.db.models.shipping_company import CompanyUserMembership
        admin=db.query(User).filter_by(email='admin@example.com').one()
        company_id=db.query(CompanyUserMembership).filter_by(user_id=admin.id,enabled=True).one().company_id
        db.add(VesselRoleClaim(company_id=company_id,vessel_id=v.id,role='ISM_MANAGER',effective_start=now-timedelta(days=1),status='APPROVED'))
        db.commit()
        return {'vessel_id':v.id,'call_id':w.id,'booking_id':b.id,'incident_id':incident.id,'port_id':port.id,'port_code':port.code}

# Shared process/database/browser wall-clock source, enabled only in the guarded CI namespace.
import os,time
from pathlib import Path
from sqlalchemy import text
CLOCK=Path('/tmp/heyports-qa-clock-offset')
def set_clock(target):
    if not CLOCK.is_file() or os.getenv('FAKETIME_TIMESTAMP_FILE')!=str(CLOCK):
        raise HTTPException(503,'Shared QA clock was not enabled by isolated runner')
    offset=float(CLOCK.read_text().strip().removesuffix('s'))
    real_now=time.time()-offset
    new_offset=target.timestamp()-real_now
    temporary=CLOCK.with_suffix('.new')
    temporary.write_text(f'{new_offset:+.6f}s')
    temporary.chmod(0o644);os.replace(temporary,CLOCK)
def observed_clocks():
    with engine.connect() as c:
        database=c.execute(text('select clock_timestamp()')).scalar_one()
    return {'api_utc':datetime.now(timezone.utc).isoformat(),'postgres_utc':database.isoformat(),'offset':CLOCK.read_text().strip() if CLOCK.is_file() else None,'mechanism':'isolated LD_PRELOAD libfaketime relative offset; monotonic clock remains real'}
class ClockInput(BaseModel):
    absolute_utc:datetime
@app.get('/__fixture/reverify/clock')
def read_clock():return observed_clocks()
@app.post('/__fixture/reverify/clock')
def advance_clock(body:ClockInput):
    if body.absolute_utc.tzinfo is None or not 2026<=body.absolute_utc.year<=2028:raise HTTPException(400,'Bound synthetic 2026-2028 clock only')
    set_clock(body.absolute_utc);return observed_clocks()

@app.post('/__fixture/reverify/package-driver')
def package_driver():
    """Set credentials only on the existing disposable fixture driver."""
    from app.db.models.driver import Driver
    from app.services.auth import get_password_hash
    with SessionLocal() as db:
        driver=db.query(Driver).filter_by(vehicle_number='FIXTURE').one()
        driver.email='qa.package.driver@example.com'
        driver.hashed_password=get_password_hash('fixture-only-secret')
        driver.is_temp_password=0
        driver.status='Busy'
        db.commit()
        return {'driver_id':driver.id,'aggregator_id':driver.aggregator_id,'email':driver.email}
