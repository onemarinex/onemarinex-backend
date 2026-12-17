"""QA-only loopback synthetic observer; genuine current pinned routes remain."""
from company_operations_browser_fixture import app, fixture, outbox
from app.db.session import engine, SessionLocal
from app.api.v1 import registration
import batcha_observer
assert engine.url.host=='127.0.0.1' and engine.url.port==55957 and engine.url.database=='company_ops_fixture'
app.include_router(registration.router,prefix='/api/v1/registration')
from app.api.v1 import routes_trips,routes_bookings,routes_sos,routes_chat,routes_notifications,routes_pricing_controls
# Match genuine production router mounts required by the Batch A acceptance lanes.
for router,prefix in [(routes_trips.router,'/api/v1/trips'),(routes_bookings.router,'/api/v1/bookings'),(routes_sos.router,'/api/v1/sos'),(routes_chat.router,'/api/v1/chat'),(routes_notifications.router,'/api/v1/notifications'),(routes_pricing_controls.router,'/api/v1/superadmin')]:
    app.include_router(router,prefix=prefix)
batcha_observer.install(app)
# Outbound transport boundary only; feature settings and business handlers remain genuine.
# The CI network namespace has no external interface as a second isolation layer.
from app.services import whatsapp
import httpx
WHATSAPP_OUTBOX=[]
def capture_http(url, **kwargs):
    payload=kwargs.get('json') or {}
    WHATSAPP_OUTBOX.append({'to':payload.get('to'),'template':payload.get('template',{}).get('name')})
    return httpx.Response(200,json={'messages':[{'id':'qa-sink-'+str(len(WHATSAPP_OUTBOX))}]},request=httpx.Request('POST',url))
whatsapp.httpx.post=capture_http
@app.get('/__fixture/reverify/whatsapp-outbox')
def whatsapp_outbox():
    return {'enabled':whatsapp.settings.WHATSAPP_ENABLED,'transport':'capture_http','attempts':WHATSAPP_OUTBOX}

@app.post('/__fixture/reverify/sos-dispatch')
def sos_dispatch():
    from app.services.sos_delivery_worker import run_pending
    run_pending(limit=25)
    return {'fixture_only':True,'worker':'sos_delivery_worker.run_pending','limit':25,'whatsapp_enabled':whatsapp.settings.WHATSAPP_ENABLED}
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
    # QA-only defensive reset: requests can leave checked-out pool slots on the
    # long-lived loopback fixture server; dispose the pool between scenarios so
    # one scenario's leaked slots cannot cascade into later TimeoutErrors.
    import gc
    pool_before=getattr(engine.pool,'status',lambda:'unavailable')()
    gc.collect()
    engine.dispose()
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
    result={'agent_id':reset.agent.id,'agency_id':reset.agency.id,'company_id':reset.company.id,'port_id':reset.port.id,'port_name':reset.port.name,'pool_before_reset':pool_before}
    reset.tearDown();outbox.clear();WHATSAPP_OUTBOX.clear()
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
def set_clock(target,freeze=False):
    if not CLOCK.is_file() or os.getenv('FAKETIME_TIMESTAMP_FILE')!=str(CLOCK):
        raise HTTPException(503,'Shared QA clock was not enabled by isolated runner')
    import subprocess,sys
    # Read the host clock in a child with no preload when restoring ticking mode.
    # An absolute frozen timestamp cannot be parsed as a relative offset.
    clean={k:v for k,v in os.environ.items() if k!='LD_PRELOAD' and not k.startswith('FAKETIME')}
    real_now=float(subprocess.check_output([sys.executable,'-c','import time;print(time.time())'],env=clean,text=True).strip())
    value=target.astimezone(timezone.utc).strftime('%Y-%m-%d %H:%M:%S.%f') if freeze else f'{target.timestamp()-real_now:+.6f}s'
    temporary=CLOCK.with_suffix('.new')
    temporary.write_text(value)
    temporary.chmod(0o644);os.replace(temporary,CLOCK)
def observed_clocks():
    with engine.connect() as c:
        database=c.execute(text('select clock_timestamp()')).scalar_one()
    value=CLOCK.read_text().strip() if CLOCK.is_file() else None
    return {'api_utc':datetime.now(timezone.utc).isoformat(),'postgres_utc':database.isoformat(),'offset':value,'frozen':bool(value and not value.startswith(('+','-','@'))),'mechanism':'isolated LD_PRELOAD libfaketime absolute frozen or relative ticking wall clock; monotonic clock remains real'}
class ClockInput(BaseModel):
    absolute_utc:datetime
    freeze:bool=False
@app.get('/__fixture/reverify/clock')
def read_clock():return observed_clocks()
@app.post('/__fixture/reverify/clock')
def advance_clock(body:ClockInput):
    if body.absolute_utc.tzinfo is None or not 2026<=body.absolute_utc.year<=2028:raise HTTPException(400,'Bound synthetic 2026-2028 clock only')
    set_clock(body.absolute_utc,freeze=body.freeze);return observed_clocks()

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

@app.get('/__fixture/reverify/auth-counts')
def auth_counts():
    from app.db.base import Base
    from sqlalchemy import select,func
    with engine.connect() as conn:
        return {t.name:conn.execute(select(func.count()).select_from(t)).scalar_one()
                for t in Base.metadata.sorted_tables
                if any(word in t.name for word in ('session','refresh','token'))}

@app.post('/__fixture/reverify/package-pricing')
def package_pricing():
    """Published synthetic five-hour fare and serving provider, no route replacement."""
    from app.db.models.driver import Driver
    from app.db.models.aggregator_profile import AggregatorProfile
    from app.db.models.pricing_controls import PricingRideType,PricingVehicleCategory,PricingDuration,PricingRule
    with SessionLocal() as db:
        port=db.query(Port).filter_by(code='port_visakhapatnam').one()
        driver=db.query(Driver).filter_by(vehicle_number='FIXTURE').one()
        driver.vehicle_type='ac';driver.vehicle_name='QA Sedan';driver.status='Available'
        provider=db.get(AggregatorProfile,driver.aggregator_id)
        provider.provider_type='partnered_driver';provider.status='Active'
        ride=db.query(PricingRideType).filter_by(code='package_trip').first()
        if ride is None:
            ride=PricingRideType(code='package_trip',name='QA five hour package',pricing_mode='package',supports_duration=True,is_active=True)
            db.add(ride);db.flush()
        vehicle=db.query(PricingVehicleCategory).filter_by(port_id=port.id,code='ac').first()
        if vehicle is None:
            vehicle=PricingVehicleCategory(port_id=port.id,code='ac',name='QA Sedan',seating_capacity=4,is_active=True)
            db.add(vehicle);db.flush()
        duration=db.query(PricingDuration).filter_by(port_id=port.id,ride_type_id=ride.id,duration_minutes=300).first()
        if duration is None:
            duration=PricingDuration(port_id=port.id,ride_type_id=ride.id,name='5 hours',duration_minutes=300,is_active=True)
            db.add(duration);db.flush()
        rule=db.query(PricingRule).filter_by(port_id=port.id,ride_type_id=ride.id,vehicle_category_id=vehicle.id,provider_type='partner_drivers',duration_id=duration.id).first()
        if rule is None:
            rule=PricingRule(port_id=port.id,ride_type_id=ride.id,vehicle_category_id=vehicle.id,provider_type='partner_drivers',duration_id=duration.id,base_fare=100,included_km=50,price_per_extra_hour=20,is_active=True,is_archived=False,version=1,created_by='QA isolated fixture')
            db.add(rule)
        db.commit()
        return {'rule_id':rule.id,'provider_id':provider.id,'driver_id':driver.id,'vehicle_name':'QA Sedan 5h Package','duration_minutes':300}

import batcha_historical_fixture  # QA synthetic prerequisite routes only
