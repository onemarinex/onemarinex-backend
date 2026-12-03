"""Synthetic completed history inventories;genuine history/review routes unchanged."""
from datetime import datetime,timezone,timedelta
from pydantic import BaseModel
from fastapi import HTTPException
from app.db.session import SessionLocal,engine
from app.db.models.cab_booking import CabBooking
assert engine.url.host=='127.0.0.1' and engine.url.port==55957 and engine.url.database=='company_ops_fixture'
class HistoryInventory(BaseModel):
    count:int
def install(app):
    @app.post('/__fixture/batchb/history-inventory')
    def history_inventory(body:HistoryInventory):
        if body.count not in {1,25,100}:raise HTTPException(400,'Bound synthetic inventory only')
        from app.db.models.crew_profile import CrewProfile
        from app.db.models.user import User
        from app.db.models.booking_review import BookingReview
        from batchb_planner_fixture import METRICS,enable_allocation_observation
        enable_allocation_observation()
        with SessionLocal() as db:
            b=db.query(CabBooking).filter_by(booking_id='QA-B-REVIEW').one();now=datetime.now(timezone.utc)
            b.created_at=now-timedelta(hours=5);b.trip_started_at=now-timedelta(hours=4);b.trip_completed_at=now-timedelta(hours=3);b.driver_id=b.assigned_driver_id
            values={c.name:getattr(b,c.name) for c in CabBooking.__table__.columns if c.name not in {'id','booking_id'}}
            for i in range(1,body.count):
                item=CabBooking(**values,booking_id=f'QA-HISTORY-{i:03}');item.created_at=now-timedelta(hours=5+i*8);item.trip_started_at=now-timedelta(hours=4+i*8);item.trip_completed_at=now-timedelta(hours=3+i*8);item.started_at=item.trip_started_at;item.completed_at=item.trip_completed_at;item.final_return_at=item.trip_completed_at;db.add(item)
            q=db.query(CrewProfile).join(User).filter(User.email=='qa.auth.r@example.com').one()
            foreign=CabBooking(**{**values,'crew_id':q.id,'vehicle_name':'QA Foreign History Marker'},booking_id='QA-HISTORY-FOREIGN');db.add(foreign);db.flush()
            db.add(BookingReview(booking_id=foreign.id,crew_id=q.id,review_type='driver',driver_id=b.assigned_driver_id,rating=1,review_text='QA FOREIGN REVIEW PRIVATE MARKER'))
            db.add(BookingReview(booking_id=b.id,crew_id=b.crew_id,review_type='driver',driver_id=b.assigned_driver_id,rating=4,review_text='QA OWN IMMUTABLE HISTORY MARKER'))
            db.commit();METRICS.clear();return {'count':body.count,'first_booking_id':b.booking_id,'foreign_booking_id':foreign.booking_id,'fixture_only':True}
    @app.post('/__fixture/batchb/history-active-prerequisite')
    def history_active():
        from app.db.models.driver import Driver
        with SessionLocal() as db:
            b=db.query(CabBooking).filter_by(booking_id='QA-B-REVIEW').one();now=datetime.now(timezone.utc)
            values={c.name:getattr(b,c.name) for c in CabBooking.__table__.columns if c.name not in {'id','booking_id'}}
            values.update(status='on_trip',created_at=now-timedelta(hours=1),trip_started_at=now-timedelta(minutes=30),started_at=now-timedelta(minutes=30),trip_completed_at=None,completed_at=None,final_return_at=None,final_return_latitude=None,final_return_longitude=None,final_fare=None,quote_snapshot={'trip_type':'package_trip','base_fare':2000,'quoted_price':2000,'included_minutes':300,'extra_hour_rate':100})
            active=CabBooking(**values,booking_id='QA-HISTORY-ACTIVE');db.add(active);db.get(Driver,b.assigned_driver_id).status='Busy';db.commit();return {'booking_id':active.booking_id,'fixture_only':True,'scope':'Saved active prerequisite only;subsequent Driver completion genuine'}
