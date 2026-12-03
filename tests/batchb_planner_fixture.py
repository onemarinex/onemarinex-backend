"""QA-only planner inventory and passive SQL/allocation observations."""
import hashlib,json,time,tracemalloc
from contextvars import ContextVar
from sqlalchemy import event
from pydantic import BaseModel,Field
from app.db.session import SessionLocal,engine
from app.db.models.port import Port
from app.db.models.port_rule import PortRule
from app.db.models.vendors import Vendors
assert engine.url.host=='127.0.0.1' and engine.url.port==55957 and engine.url.database=='company_ops_fixture'
ACTIVE=ContextVar('qa_planner_observation',default=None)
METRICS=[]
ALLOCATION_ENABLED=False
def enable_allocation_observation():
    global ALLOCATION_ENABLED
    ALLOCATION_ENABLED=True
    if not tracemalloc.is_tracing():tracemalloc.start(1)
class Inventory(BaseModel):
    count:int=Field(ge=20,le=1000)
def install(app):
    from app.api.v1 import routes_itinerary
    app.include_router(routes_itinerary.router,prefix='/api/v1/itinerary')
    @app.get('/__fixture/batchb/allocation-observation-state')
    def allocation_state():
        return {'enabled':ALLOCATION_ENABLED,'tracing':tracemalloc.is_tracing(),'scope':'Explicit planner/history performance fixtures only;ordinary UI process must remain unprofiled'}
    @event.listens_for(engine,'before_cursor_execute')
    def observe_sql(conn,cursor,statement,parameters,context,executemany):
        m=ACTIVE.get()
        if m is not None:
            m['sql_count']+=1
            if statement.lstrip().split(None,1)[0].upper() in {'INSERT','UPDATE','DELETE'}:m['sql_writes']+=1
    @app.middleware('http')
    async def observe_planner(request,call_next):
        if not ALLOCATION_ENABLED or (request.url.path not in {'/api/v1/itinerary/catalog','/api/v1/itinerary/suggest','/api/v1/crew/cab/history'} and not request.url.path.startswith('/api/v1/crew/cab/bookings/')):return await call_next(request)
        m={'path':request.url.path,'sql_count':0,'sql_writes':0};token=ACTIVE.set(m)
        start=time.perf_counter();before=tracemalloc.get_traced_memory()[0];tracemalloc.reset_peak()
        try:
            response=await call_next(request);m['status']=response.status_code;return response
        finally:
            current,peak=tracemalloc.get_traced_memory();m.update(elapsed_ms=round((time.perf_counter()-start)*1000,3),allocation_growth_bytes=max(0,current-before),peak_extra_bytes=max(0,peak-before),allocation_blocks=sum(s.count for s in tracemalloc.take_snapshot().statistics('filename')))
            METRICS.append(m);ACTIVE.reset(token)
    @app.post('/__fixture/batchb/planner-inventory')
    def inventory(body:Inventory):
        enable_allocation_observation()
        assert body.count in {20,200,1000}
        with SessionLocal() as db:
            for pid,name,visible in [(701,'QA Planner London',True),(702,'QA Planner Foreign',True),(703,'QA Planner Hidden',False)]:
                if db.get(Port,pid) is None:db.add(Port(id=pid,name=name,code='qa-placeholder-'+str(pid),is_active=True,crew_visible=visible));db.flush()
                if not db.query(PortRule).filter_by(port_name=name).first():db.add(PortRule(port_name=name,timezone='Europe/London'))
            db.query(Vendors).filter(Vendors.port_id.in_([701,702,703])).delete(synchronize_session=False)
            for i in range(body.count+8):
                own=i<body.count;pid=701 if own or i<body.count+5 else 702;closed=i%5==0
                db.add(Vendors(port_id=pid,name=f'QA Planner {i:04}',location_name='QA quay',distance_from_port=1+(i%4)*0.1,rating=4+(i%5)/10,lat=51.5+(i%3)*0.001,lng=0.01+(i%3)*0.001,phone='5550660900',email=f'qa.planner.{i}@example.com',status='Active' if own or pid==702 else 'Inactive',category='restaurant' if i%2==0 else 'shopping',images=[],other_information={'tags':['food' if i%2==0 else 'shopping'],'avg_time_hours':1,'open_time':'05:00' if closed else '09:00','close_time':'07:00' if closed else '22:00','working_days':['Mon','Tue','Wed','Thu','Fri','Sat','Sun']}))
            db.commit();METRICS.clear();return {'port_id':701,'foreign_port_id':702,'hidden_port_id':703,'active_own':body.count,'closed_own':len([i for i in range(body.count) if i%5==0]),'fixture_only':True}
    @app.get('/__fixture/batchb/planner-observations')
    def observations():
        with SessionLocal() as db:
            rows=db.query(Vendors).filter(Vendors.port_id.in_([701,702,703])).order_by(Vendors.id).all()
            digest=hashlib.sha256(json.dumps([{c.name:str(getattr(r,c.name)) for c in Vendors.__table__.columns} for r in rows],sort_keys=True).encode()).hexdigest()
            return {'metrics':METRICS[-30:],'inventory_count':len(rows),'inventory_sha256':digest,'measurement_limit':'Passive QA instrumentation;single-job sequential requests. Allocations are process-level Python tracemalloc observations,not an approved SLA.'}
