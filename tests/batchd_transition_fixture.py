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
