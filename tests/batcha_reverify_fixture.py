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
    reset=OperationsHTTP(); reset.setUp()
    reset.port.name='Visakhapatnam'
    reset.port.code='port_visakhapatnam'
    reset.agency.agent_identifier='AG-QA-001'
    reset.agency2.agent_identifier='AG-QA-002'
    reset.agency.assigned_port=reset.port.code
    reset.agency2.assigned_port=reset.port.code
    reset.db.add(PortRule(port_name=reset.port.name,timezone='Asia/Kolkata'))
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
@app.post('/__fixture/reverify/history')
def seed_history(body:HistorySeed):
    with SessionLocal() as db:
        v=db.get(Vessel,body.vessel_id)
        if not v or not v.name.startswith('QA '):raise HTTPException(400,'Synthetic vessel only')
        w=db.query(VesselCall).filter_by(vessel_id=v.id,ended_at=None).one()
        user=db.query(User).filter_by(email='agent@example.com').one()
        now=datetime.now(timezone.utc)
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
