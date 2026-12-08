"""QA-only pre-lock scheduling and read-only catalog, disposable loopback PG."""
import threading,time
from fastapi import HTTPException
from pydantic import BaseModel
from typing import Literal
from sqlalchemy import event,text
from app.db.session import engine,SessionLocal
from app.db.fleet_schema import fleet_guards_ready
assert engine.url.host=='127.0.0.1' and engine.url.port==55957 and engine.url.database=='company_ops_fixture'
STATE={'gate':None,'events':[]};LOCK=threading.Lock()
@event.listens_for(engine,'before_cursor_execute')
def boundary(conn,cursor,statement,parameters,context,executemany):
    gate=STATE['gate'];sql=statement.lower().strip()
    if not gate:return
    matches=(gate['kind']=='claim-advisory' and sql.startswith('select') and 'pg_advisory_xact_lock' in sql) or (gate['kind']=='sos-row' and sql.startswith('select') and 'from crew_sos_requests' in sql and 'for update' in sql)
    if not matches:return
    pid=conn.connection.driver_connection.get_backend_pid()
    with LOCK:
        take=pid not in gate['pids'] and len(gate['pids'])<2
        if take:gate['pids'].append(pid);STATE['events'].append({'kind':'before-native-lock','pid':pid,'monotonic_ns':time.monotonic_ns(),'boundary':gate['kind']})
    if take:
        try:gate['barrier'].wait(timeout=12);result='released'
        except threading.BrokenBarrierError:result='timeout'
        with LOCK:STATE['events'].append({'kind':result,'pid':pid,'monotonic_ns':time.monotonic_ns()})
class Gate(BaseModel):kind:Literal['claim-advisory','sos-row']
def install(app):
    @app.post('/__fixture/batchd/transition-barrier')
    def arm(body:Gate):
        STATE.update(gate={'kind':body.kind,'pids':[],'barrier':threading.Barrier(2)},events=[]);return {'fixture_only':True,'before_native_lock':True}
    @app.get('/__fixture/batchd/transition-barrier')
    def observe():return {'pids':STATE['gate']['pids'] if STATE['gate'] else [],'events':STATE['events']}
    @app.get('/__fixture/batchd/fleet-catalog')
    def catalog():
        with SessionLocal() as db:
            constraints=db.execute(text("SELECT conname,pg_get_constraintdef(oid) AS definition,convalidated FROM pg_constraint WHERE conrelid='vessel_role_claims'::regclass AND contype='x' ORDER BY conname")).mappings().all()
            triggers=db.execute(text("SELECT tgname,pg_get_triggerdef(oid) AS definition,tgenabled FROM pg_trigger WHERE tgrelid='vessel_role_claims'::regclass AND NOT tgisinternal ORDER BY tgname")).mappings().all()
            return {'fixture_only':True,'metadata_fixture_not_migration_proof':True,'native_fleet_guards_ready':fleet_guards_ready(db),'constraints':[dict(x) for x in constraints],'triggers':[dict(x) for x in triggers],'postgres_version':db.execute(text('select version()')).scalar()}

    @app.post('/__fixture/batchd/facility-source')
    def facility_source():
        from app.db.models.shipping_company import ShippingCompany
        from app.db.models.port import Port
        from app.db.models.vendors import Vendors
        from app.db.models.crew_profile import CrewProfile
        from app.db.models.user import User
        with SessionLocal() as db:
            port=db.get(Port,701)
            if port is None or db.get(ShippingCompany,801) is None:raise HTTPException(400,'Fresh shared D prerequisite')
            if db.query(Vendors).filter(Vendors.name.like('QA D X04-10%')).first():raise HTTPException(409,'Fresh isolated case required')
            rows=[]
            for name,category,status in [('F1','massage','Active'),('F2','massage','Pending'),('F3 QR control','restaurant','Active')]:
                row=Vendors(name='QA D X04-10 '+name,category=category,status=status,port_id=701,location_name='QA synthetic maritime facility',distance_from_port=1,rating=4,lat=17.74,lng=83.35,phone='+12025550104',email='qa.facility@example.com',images=[],other_information={'about':'Synthetic source fixture'})
                db.add(row);db.flush();rows.append(row.id)
            user=db.query(User).filter_by(email='crew@example.com').one();db.query(CrewProfile).filter_by(user_id=user.id).one().current_port=port.code
            db.commit();return {'fixture_only':True,'f1':rows[0],'f2':rows[1],'registered_qr_control':rows[2],'current_port_declared':port.code,'native_vendor_document_verification_claim':False}
