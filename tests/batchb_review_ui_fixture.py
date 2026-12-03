"""Synthetic review targets only; genuine owner review routes remain unchanged."""
from datetime import datetime,timezone
import secrets
from datetime import timedelta
from pydantic import BaseModel
from fastapi import HTTPException
from app.db.session import SessionLocal,engine
from app.db.models.cab_booking import CabBooking
from app.db.models.driver_magic_link import DriverMagicLink,DriverMagicLinkReachEvent
assert engine.url.host=='127.0.0.1' and engine.url.port==55957 and engine.url.database=='company_ops_fixture'

class RetirementSetup(BaseModel):
    active:bool=False
    transfer_assignment_id:int

def install(app):
    from batchb_planner_fixture import install as install_planner
    install_planner(app)
    from batchb_history_fixture import install as install_history
    install_history(app)
    from batchb_pricing_fixture import install as install_pricing
    install_pricing(app)
    from batchb_owner_fixture import install as install_owner
    install_owner(app)
    from batchb_assignment_fixture import install as install_assignment
    install_assignment(app)
    from batchb_quote_fixture import install as install_quote
    install_quote(app)
    from batchb_identity_fixture import install as install_identity
    install_identity(app)
    from batchb_port_commit_fixture import install as install_port_commit
    install_port_commit(app)
    from batchb_receipt_fixture import install as install_receipt
    install_receipt(app)
    @app.post('/__fixture/batchb/shared-return-prerequisite')
    def shared_return_prerequisite():
        with SessionLocal() as db:
            b=db.query(CabBooking).filter_by(booking_id='QA-B-REVIEW').one()
            if b.status!='on_trip':raise HTTPException(400,'Synthetic shared return requires saved started trip')
            link=db.query(DriverMagicLink).filter_by(booking_id=b.id).one()
            if db.query(DriverMagicLinkReachEvent).filter_by(magic_link_id=link.id).count():raise HTTPException(400,'Synthetic shared return requires no prior reaches')
            from app.services.magic_link_service import _normalize_itinerary_stops
            link.itinerary_stops=_normalize_itinerary_stops(b,[{'id':'pickup','name':'QA Gangway','type':'pickup'},{'id':'f1','name':'QA Shared F1','type':'facility'},{'id':'f3','name':'QA Shared F3 Unreached','type':'facility'},{'id':'trip_end','name':'Trip End (Port)','type':'trip_end'}])
            b.num_passengers=1;db.commit();return {'booking_id':b.booking_id,'fixture_only':True,'scope':'Saved semantic itinerary prerequisite only;actual reach,return,fare,movement and completion handlers unchanged'}
    @app.post('/__fixture/batchb/retirement-history')
    def retirement_history(body:RetirementSetup):
        from app.db.models.driver import Driver
        from app.db.models.crew_profile import CrewProfile
        from app.db.models.user import User
        from app.db.models.agency_transfer import AgencyTransfer,AgencyTransferEvent
        from app.db.models.crew_assignment import CrewAssignment
        with SessionLocal() as db:
            b=db.query(CabBooking).filter_by(booking_id='QA-B-REVIEW').one();now=datetime.now(timezone.utc)
            d=db.get(Driver,b.assigned_driver_id);d.vehicle_type='ac';d.vehicle_name='QA Sedan';d.status='Busy' if body.active else 'Available'
            fields={c.name:getattr(b,c.name) for c in CabBooking.__table__.columns if c.name not in {'id','booking_id'}}
            historical=CabBooking(**fields,booking_id='QA-RETIRED-HISTORY-2');historical.driver_id=d.id;historical.assigned_driver_id=d.id;historical.created_at=now-timedelta(hours=5);historical.trip_started_at=now-timedelta(hours=4);historical.started_at=historical.trip_started_at;historical.trip_completed_at=now-timedelta(hours=3);historical.completed_at=historical.trip_completed_at;historical.final_return_at=historical.trip_completed_at;db.add(historical)
            q=db.query(CrewProfile).join(User).filter(User.email=='qa.auth.q@example.com').one()
            new=dict(fields);new.update(crew_id=q.id,status='provider_accepted',provider_id=d.aggregator_id,aggregator_id=d.aggregator_id,driver_id=None,assigned_driver_id=None,trip_started_at=None,started_at=None,trip_completed_at=None,completed_at=None,final_return_at=None,final_return_latitude=None,final_return_longitude=None,final_fare=None)
            unstarted=CabBooking(**new,booking_id='QA-RETIRED-NEW-WORK');db.add(unstarted)
            assignment=db.get(CrewAssignment,body.transfer_assignment_id)
            if assignment is None or assignment.vessel_call_id!=b.vessel_call_id:raise HTTPException(400,'Synthetic historical transfer requires matching call assignment')
            agent=db.query(User).filter_by(email='agent@example.com').one()
            transfer=AgencyTransfer(agency_id=b.agency_id,vessel_call_id=b.vessel_call_id,provider_id=d.aggregator_id,assignment_ids=[assignment.id],movement_type='SIGN_ON',pickup='QA Historical Airport',destination='QA Historical Gangway',travel_at=now-timedelta(hours=2.5),status='COMPLETED',driver_id=d.id,started_at=now-timedelta(hours=2.5),completed_at=now-timedelta(hours=2),created_by_user_id=agent.id)
            db.add(transfer);db.flush();db.add(AgencyTransferEvent(transfer_id=transfer.id,actor_user_id=agent.id,action='complete',previous_state={'status':'ON_TRIP'},next_state={'status':'COMPLETED','driver_id':d.id},reason='QA retained historical transport audit'))
            b.driver_id=d.id;b.created_at=now-timedelta(hours=2);b.trip_started_at=now-timedelta(minutes=90);b.started_at=b.trip_started_at;b.trip_completed_at=now-timedelta(minutes=60);b.completed_at=b.trip_completed_at;b.final_return_at=b.trip_completed_at
            link=db.query(DriverMagicLink).filter_by(booking_id=b.id).one()
            for e in db.query(DriverMagicLinkReachEvent).filter_by(magic_link_id=link.id):e.reached_at=now-timedelta(minutes={'pickup':90,'f1':80,'f3':70,'trip_end':60}.get(e.stop_id,75))
            if body.active:
                b.status='on_trip';b.driver_id=d.id;b.trip_started_at=now-timedelta(minutes=30);b.started_at=b.trip_started_at;b.trip_completed_at=None;b.completed_at=None;b.final_return_at=None;b.final_return_latitude=None;b.final_return_longitude=None;b.final_fare=None
                b.quote_snapshot={**(b.quote_snapshot or {}),'trip_type':'package_trip'}
                link=db.query(DriverMagicLink).filter_by(booking_id=b.id).one();link.otp_verified_at=b.trip_started_at
                db.query(DriverMagicLinkReachEvent).filter_by(magic_link_id=link.id,stop_id='trip_end').delete()
                for e in db.query(DriverMagicLinkReachEvent).filter_by(magic_link_id=link.id):e.reached_at=now-timedelta(minutes={'pickup':30,'f1':20,'f3':10}.get(e.stop_id,15))
            db.commit();return {'driver_id':d.id,'provider_id':d.aggregator_id,'booking_id':b.booking_id,'booking_pk':b.id,'historical_booking_id':historical.booking_id,'new_booking_id':unstarted.booking_id,'historical_transfer_id':transfer.id,'active':body.active,'context':'Saved chronological historical/ongoing state prerequisite only;retirement and completion remain genuine app operations'}
    @app.post('/__fixture/batchb/pass-venue')
    def pass_venue():
        from app.db.models.vendors import Vendors
        from app.db.models.port import Port
        from app.db.models.user import User
        from app.db.models.crew_profile import CrewProfile
        with SessionLocal() as db:
            port=db.query(Port).filter_by(code='port_visakhapatnam').one();port.is_active=True;port.crew_visible=True
            user=db.query(User).filter_by(email='collision@example.com').one()
            db.query(CrewProfile).filter_by(user_id=user.id).update({'current_port':port.name})
            v=Vendors(port_id=port.id,name='QA Pass Only Venue',email='qa.pass.venue@example.com',location_name='QA quay',distance_from_port=1,rating=4,lat=17.74,lng=83.35,phone='5550101004',status='Active',category='restaurant',images=[])
            db.add(v);db.commit();return {'venue_id':v.id,'port_id':port.id,'port_code':port.code,'no_trip_seeded':True}
    @app.post('/__fixture/batchb/review-ui')
    def review_ui():
        from app.db.models.crew_profile import CrewProfile
        from app.db.models.user import User
        with SessionLocal() as db:
            b=db.query(CabBooking).filter_by(booking_id='QA-B-REVIEW').one()
            owner=db.query(CrewProfile).join(User).filter(User.email=='qa.auth.r@example.com').one()
            values={c.name:getattr(b,c.name) for c in CabBooking.__table__.columns if c.name not in {'id','booking_id','crew_id'}}
            other=CabBooking(**values,booking_id='QA-B-FOREIGN-REVIEW',crew_id=owner.id);db.add(other);db.flush()
            link=DriverMagicLink(booking_id=other.id,token=secrets.token_urlsafe(32),created_by_aggregator_id=b.provider_id,itinerary_stops=[{'id':'foreign_reached','name':'QA Other Booking Reached Facility','type':'facility'}],otp_verified_at=b.trip_started_at,expires_at=datetime.now(timezone.utc))
            db.add(link);db.flush();db.add(DriverMagicLinkReachEvent(magic_link_id=link.id,stop_id='foreign_reached',stop_name='QA Other Booking Reached Facility',latitude=17.74,longitude=83.35,reached_at=datetime.now(timezone.utc)))
            db.commit();return {'foreign_stop_id':'foreign_reached','foreign_booking_id':other.booking_id,'prerequisite_only':True}
