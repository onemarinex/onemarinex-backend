"""Synthetic review targets only; genuine owner review routes remain unchanged."""
from datetime import datetime,timezone
import secrets
from app.db.session import SessionLocal,engine
from app.db.models.cab_booking import CabBooking
from app.db.models.driver_magic_link import DriverMagicLink,DriverMagicLinkReachEvent
assert engine.url.host=='127.0.0.1' and engine.url.port==55957 and engine.url.database=='company_ops_fixture'

def install(app):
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
