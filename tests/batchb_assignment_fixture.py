"""Declared accepted cab/agency work prerequisites for native Driver assignment."""
from datetime import datetime,timezone,timedelta
import threading,secrets
from pydantic import BaseModel
from fastapi import HTTPException
from app.db.session import SessionLocal,engine
assert engine.url.host=='127.0.0.1' and engine.url.port==55957 and engine.url.database=='company_ops_fixture'
class Setup(BaseModel):
    owner_assignment_id:int
    second_assignment_id:int
    transfer_assignment_id:int
    active:bool=False
def install(app):
    @app.post('/__fixture/batchb/assignment-link-fault')
    def link_fault():
        from batchb_reverify_fixture import STATE
        STATE['events']=[];STATE['fault']='insert into driver_magic_links';return {'armed':True,'one_shot':True,'scope':'Fail before native link INSERT after assignment updates are flushed;transaction semantics unchanged'}
    @app.post('/__fixture/batchb/assignment-booking-barrier')
    def booking_barrier():
        from batchb_reverify_fixture import STATE
        STATE['events']=[];STATE['gate']={'match':'from cab_bookings','pids':[],'barrier':threading.Barrier(2)};return {'participants':2,'match':'from cab_bookings','scope':'Before native assignment compare-and-update guard'}
    @app.post('/__fixture/batchb/second-available-driver')
    def second_driver():
        from app.db.models.driver import Driver
        with SessionLocal() as db:
            original=db.query(Driver).filter_by(vehicle_number='FIXTURE').one();d=Driver(aggregator_id=original.aggregator_id,name='QA Second Own Available Driver',email='qa.second.available.driver@example.com',phone='5550808004',vehicle_number='QA-SECOND-AVAILABLE',vehicle_type=original.vehicle_type,vehicle_name=original.vehicle_name,hashed_password=original.hashed_password,is_temp_password=0,status='Available',rating=4);db.add(d);db.commit();return {'driver_id':d.id,'fixture_only':True,'scope':'Saved previously enrolled own-fleet available Driver;not provisioning evidence'}
    @app.post('/__fixture/batchb/driver-lock-barrier')
    def driver_barrier():
        from batchb_reverify_fixture import STATE
        STATE['events']=[];STATE['gate']={'match':'from drivers','pids':[],'barrier':threading.Barrier(2)};return {'participants':2,'match':'from drivers','scope':'Native Driver row lock scheduling only'}
    @app.post('/__fixture/batchb/assignment-prerequisites')
    def setup(body:Setup):
        from app.db.models.crew_assignment import CrewAssignment
        from app.db.models.cab_booking import CabBooking
        from app.db.models.aggregator_profile import AggregatorProfile
        from app.db.models.driver import Driver
        from app.db.models.user import User
        from app.db.models.vessel_call import VesselCall
        from app.db.models.port import Port
        from app.db.models.agency_transfer import AgencyTransfer,AgencyTransferEvent
        from app.db.models.driver_magic_link import DriverMagicLink
        from app.db.models.pricing_controls import PricingRule
        with SessionLocal() as db:
            p=db.get(CrewAssignment,body.owner_assignment_id);q=db.get(CrewAssignment,body.second_assignment_id);passenger=db.get(CrewAssignment,body.transfer_assignment_id)
            if not p or not q or not passenger or len({p.vessel_call_id,q.vessel_call_id,passenger.vessel_call_id})!=1:raise HTTPException(400,'Exact same-call synthetic prerequisites required')
            call=db.get(VesselCall,p.vessel_call_id);port=db.get(Port,call.port_id);now=datetime.now(timezone.utc);d=db.query(Driver).filter_by(vehicle_number='FIXTURE').one();g=db.get(AggregatorProfile,d.aggregator_id);g.provider_type='aggregator';g.status='Active';g.operating_port_id=port.id;d.vehicle_type='ac';d.vehicle_name='QA Sedan';d.status='Busy' if body.active else 'Available'
            rule=db.query(PricingRule).filter(PricingRule.port_id==port.id,PricingRule.provider_type=='partner_drivers',PricingRule.duration_id.is_not(None)).one()
            if rule:rule.provider_type='aggregators'
            h_user=db.query(User).filter_by(email='otherprovider@example.com').one();h=db.query(AggregatorProfile).filter_by(user_id=h_user.id).one();h.status='Active';h.operating_port_id=port.id
            d2=Driver(aggregator_id=h.id,name='QA Foreign Assignment Driver',email='qa.assignment.h@example.com',phone='5550813002',vehicle_number='QA-ASSIGN-H',vehicle_type='ac',vehicle_name='QA Sedan',status='Available',rating=4);d3=Driver(aggregator_id=g.id,name='QA Wrong Category Driver',email='qa.assignment.xl@example.com',phone='5550813003',vehicle_number='QA-ASSIGN-XL',vehicle_type='xl',vehicle_name='QA XL',status='Available',rating=4);db.add_all([d2,d3]);db.flush()
            values=dict(port_id=port.id,port=port.code,vessel_id=call.vessel_id,vessel_call_id=call.id,agency_id=call.agency_id,pickup_address='QA Gangway',pickup_lat=17.69,pickup_lng=83.29,drop_address='QA City',drop_lat=17.74,drop_lng=83.35,vehicle_type='ac',vehicle_name='QA Sedan 5h Package',estimated_price=2000,distance_km=6,num_passengers=1,provider_id=g.id,aggregator_id=g.id,ride_type='guaranteed_coordinated_ride',trip_type='package_trip',quote_snapshot={'trip_type':'package_trip','quoted_price':2000,'base_fare':2000,'included_minutes':300,'extra_hour_rate':100,'pricing_rule_version':1},created_at=now-timedelta(minutes=60),scheduled_time=now+timedelta(minutes=60),status='provider_accepted')
            k1=CabBooking(**values,booking_id='QA-ASSIGN-K1',crew_id=p.crew_profile_id,crew_assignment_id=p.id);k2=CabBooking(**values,booking_id='QA-ASSIGN-K2',crew_id=q.crew_profile_id,crew_assignment_id=q.id)
            if body.active:k1.status='on_trip';k1.driver_id=d.id;k1.assigned_driver_id=d.id;k1.trip_started_at=now-timedelta(minutes=30);k1.started_at=k1.trip_started_at;k1.scheduled_time=None
            db.add_all([k1,k2]);db.flush()
            if body.active:db.add(DriverMagicLink(booking_id=k1.id,token=secrets.token_urlsafe(32),created_by_aggregator_id=g.id,itinerary_stops=[{'id':'pickup','name':'QA Gangway','type':'pickup'},{'id':'trip_end','name':'Trip End (Port)','type':'trip_end'}],otp_verified_at=k1.trip_started_at,expires_at=now+timedelta(hours=18)))
            agent=db.query(User).filter_by(email='agent@example.com').one();t=AgencyTransfer(agency_id=call.agency_id,vessel_call_id=call.id,provider_id=g.id,assignment_ids=[passenger.id],movement_type='SIGN_ON',pickup='QA Airport',destination='QA Gangway',travel_at=now+timedelta(minutes=60),status='ACCEPTED',created_by_user_id=agent.id);db.add(t);db.flush();db.add(AgencyTransferEvent(transfer_id=t.id,actor_user_id=agent.id,action='created',previous_state=None,next_state={'status':'ACCEPTED','provider_id':g.id,'driver_id':None},reason='QA saved accepted transport prerequisite'))
            db.commit();return {'driver_id':d.id,'foreign_driver_id':d2.id,'wrong_category_driver_id':d3.id,'provider_id':g.id,'k1_id':k1.id,'k2_id':k2.id,'k1':k1.booking_id,'k2':k2.booking_id,'transfer_id':t.id,'fixture_only':True,'scope':'Saved accepted/ongoing work only;does not certify provider offer acceptance,creation entitlement or missing authorized-agency configuration'}
