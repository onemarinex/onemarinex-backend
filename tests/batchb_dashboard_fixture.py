"""Loopback-only synthetic dashboard histories and passive query observations.

No provider acceptance/decline probes, delivery sink, or application changes.
"""
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
import hashlib,json,re
from pydantic import BaseModel,Field
from sqlalchemy import event
from app.db.session import SessionLocal,engine
assert engine.url.host=='127.0.0.1' and engine.url.port==55957 and engine.url.database=='company_ops_fixture'
ACTIVE=ContextVar('qa_dashboard_sql',default=None)
METRICS=[]
class Dataset(BaseModel):
    assignment_id:int
    foreign_count:int=Field(ge=100,le=1000)
class Arrival(BaseModel):
    assignment_id:int
def install(app):
    @event.listens_for(engine,'before_cursor_execute')
    def observe(conn,cursor,statement,parameters,context,executemany):
        m=ACTIVE.get()
        if m is None:return
        text=statement.lower();m['sql_count']+=1
        if re.match(r'\s*(insert|update|delete)\b',text):m['writes']+=1
        if 'booking_timeline' in text and text.lstrip().startswith('select'):m['timeline_selects']+=1
    @app.middleware('http')
    async def capture(request,call_next):
        if request.url.path!='/api/v1/aggregators/dashboard':return await call_next(request)
        m={'sql_count':0,'writes':0,'timeline_selects':0};token=ACTIVE.set(m)
        try:
            r=await call_next(request);m['status']=r.status_code;return r
        finally:METRICS.append(m);ACTIVE.reset(token)
    @app.post('/__fixture/batchb/dashboard-dataset')
    def dataset(body:Dataset):
        assert body.foreign_count in {100,1000}
        from app.db.models.cab_booking import CabBooking
        from app.db.models.booking_timeline import BookingTimeline
        from app.db.models.crew_assignment import CrewAssignment
        from app.db.models.crew_profile import CrewProfile
        from app.db.models.user import User
        from app.db.models.driver import Driver
        from app.db.models.port import Port
        from app.db.models.port_rule import PortRule
        from app.db.models.aggregator_profile import AggregatorProfile
        from app.db.models.agency_transfer import AgencyTransfer,AgencyTransferEvent
        from app.db.models.vessel_call import VesselCall
        with SessionLocal() as db:
            a=db.get(CrewAssignment,body.assignment_id);call=db.get(VesselCall,a.vessel_call_id);p=db.get(CrewProfile,a.crew_profile_id);u=db.get(User,p.user_id)
            template=db.query(CabBooking).filter_by(booking_id='QA-FARE-OWN-COMPLETED').one()
            g=db.get(AggregatorProfile,template.provider_id);g.status='Active';g.provider_type='aggregator'
            port=db.get(Port,g.operating_port_id)
            mb=db.query(Port).filter_by(code='qa-dashboard-mumbai').first()
            if mb is None:
                mb=Port(name='QA Dashboard Mumbai',code='qa-dashboard-mumbai',is_active=True,crew_visible=True);db.add(mb);db.flush();db.add(PortRule(port_name=mb.code,timezone='Asia/Kolkata'))
                hu=User(email='qa.dashboard.h@example.com',hashed_password=u.hashed_password,role='aggregator');db.add(hu);db.flush();h=AggregatorProfile(user_id=hu.id,company_name='QA Dashboard MB',provider_type='aggregator',operating_port_id=mb.id,status='Active');db.add(h);db.flush()
            else:h=db.query(AggregatorProfile).join(User).filter(User.email=='qa.dashboard.h@example.com').one()
            now=datetime.now(timezone.utc);local_midnight=datetime(2027,1,2,18,30,tzinfo=timezone.utc)
            def booking(bid,owner,provider,status,at,driver=None,foreign=False):
                return CabBooking(booking_id=bid,crew_id=owner,crew_assignment_id=None if foreign else body.assignment_id if owner==p.id else None,vessel_id=call.vessel_id,vessel_call_id=a.vessel_call_id,agency_id=call.agency_id,port_id=mb.id if foreign else port.id,port=mb.code if foreign else port.code,pickup_address='QA Dashboard Gangway',pickup_lat=17.69,pickup_lng=83.29,drop_address='QA Dashboard City',drop_lat=17.74,drop_lng=83.35,vehicle_type='ac',vehicle_name='QA Sedan 5h Package',estimated_price=2000,distance_km=10,num_passengers=1,status=status,provider_id=provider,aggregator_id=provider,ride_type='guaranteed_coordinated_ride',trip_type='package_trip',driver_id=driver,assigned_driver_id=driver,created_at=at-timedelta(hours=5),updated_at=at,completed_at=at if status=='completed' else None,trip_started_at=at-timedelta(hours=5) if status=='completed' else None,trip_completed_at=at if status=='completed' else None,final_return_at=at if status=='completed' else None,final_fare=2000 if status=='completed' else None)
            if not db.query(CabBooking).filter_by(booking_id='QA-DASH-C-000').first():
                for i in range(61):
                    cu=User(email=f'qa.dashboard.history.{i}@example.com',hashed_password=u.hashed_password,role='crew');db.add(cu);db.flush()
                    cp=CrewProfile(user_id=cu.id,full_name=f'QA Dashboard Historical Crew {i}',rank='AB',nationality='IN',passport_number=f'QADASH{i:05}',current_port=port.code,vessel=p.vessel);db.add(cp);db.flush()
                    d=Driver(aggregator_id=g.id,name=f'QA Dashboard Fleet {i}',phone=f'55508011{i:03}',vehicle_number=f'QA-DASH-{i:03}',vehicle_type='ac',vehicle_name='QA Sedan',status='Available');db.add(d);db.flush()
                    at=local_midnight+timedelta(seconds=1+i) if i<60 else local_midnight-timedelta(seconds=1)
                    db.add(booking(f'QA-DASH-C-{i:03}',cp.id,g.id,'completed',at,d.id))
                own=booking('QA-DASH-OWN-PENDING',p.id,None,'pending_provider_response',now);db.add(own);db.flush();db.add(BookingTimeline(booking_id=own.id,event_type='PROVIDER_NOTIFIED',event_metadata={'eligible_provider_ids':[g.id]},event_time=now))
            existing=db.query(CabBooking).filter(CabBooking.booking_id.like('QA-DASH-F-%')).count()
            for i in range(existing,body.foreign_count):
                # Separate owners prevent an impossible collection of concurrent unfinished owner bookings.
                cu=User(email=f'qa.dashboard.foreign.{i}@example.com',hashed_password=u.hashed_password,role='crew');db.add(cu);db.flush()
                cp=CrewProfile(user_id=cu.id,full_name=f'QA Foreign Crew {i}',rank='AB',nationality='IN',passport_number=f'QAFRG{i:05}',current_port=mb.code);db.add(cp);db.flush()
                b=booking(f'QA-DASH-F-{i:04}',cp.id,None,'pending_provider_response',now,foreign=True);b.vessel_id=None;b.vessel_call_id=None;b.agency_id=None;b.context_resolution='SELF_SELECTED_UNMANAGED';db.add(b);db.flush();db.add(BookingTimeline(booking_id=b.id,event_type='PROVIDER_NOTIFIED',event_metadata={'eligible_provider_ids':[h.id]},event_time=now))
            db.commit();METRICS.clear()
            return {'foreign_count':body.foreign_count,'own_completed_local_today':60,'own_completed_previous_local_day':1,'own_pending':['QA-DASH-OWN-PENDING'],'provider_id':g.id,'foreign_provider_id':h.id,'local_midnight_utc':local_midnight.isoformat(),'completed_ids':[f'QA-DASH-C-{i:03}' for i in range(61)],'histories':'61 distinct crew and drivers;immutable completed snapshots;performance fixture does not certify admission/lifecycle','fixture_only':True}
    @app.get('/__fixture/batchb/dashboard-observations')
    def observations():
        from app.db.models.cab_booking import CabBooking
        with SessionLocal() as db:
            r=db.query(CabBooking.id,CabBooking.booking_id,CabBooking.status,CabBooking.provider_id,CabBooking.port_id,CabBooking.completed_at).filter(CabBooking.booking_id.like('QA-DASH-%')).order_by(CabBooking.id).all()
            state=[list(map(str,x)) for x in r]
            return {'metrics':METRICS[-30:],'row_count':len(r),'foreign_count':sum(x.booking_id.startswith('QA-DASH-F-') for x in r),'sha256':hashlib.sha256(json.dumps(state).encode()).hexdigest(),'bound':'Untruncated SQL count/hash;no credentials or full query parameters recorded'}
