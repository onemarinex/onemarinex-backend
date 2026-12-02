"""Synthetic package/transfer rules and retained completed fare controls."""
from datetime import datetime,timezone,timedelta
from app.db.session import SessionLocal,engine
assert engine.url.host=='127.0.0.1' and engine.url.port==55957 and engine.url.database=='company_ops_fixture'
def install(app):
    @app.post('/__fixture/batchb/pricing-contract')
    def pricing_contract():
        from batcha_reverify_fixture import package_pricing
        from app.db.models.pricing_controls import PricingRule,PricingRideType
        from app.db.models.cab_booking import CabBooking
        from app.db.models.crew_profile import CrewProfile
        from app.db.models.user import User
        from app.db.models.vessel import Vessel
        from app.db.models.vessel_call import VesselCall
        from app.db.models.port import Port
        f=package_pricing()
        with SessionLocal() as db:
            rule=db.get(PricingRule,f['rule_id']);rule.base_fare=2000;rule.price_per_extra_hour=100;rule.platform_commission_pct=0;rule.adjustments=[]
            transfer=db.query(PricingRideType).filter_by(code='coordinated_transfer').first()
            if transfer is None:transfer=PricingRideType(code='coordinated_transfer',name='QA Separate Transfer',pricing_mode='distance',supports_duration=False,is_active=True);db.add(transfer);db.flush()
            t=PricingRule(port_id=rule.port_id,ride_type_id=transfer.id,vehicle_category_id=rule.vehicle_category_id,provider_type='partner_drivers',duration_id=None,base_fare=500,minimum_fare=500,price_per_km=0,price_per_minute=0,platform_commission_pct=0,adjustments=[],is_active=True,is_archived=False,version=1,created_by='QA synthetic separate transfer');db.add(t);db.flush()
            p=db.query(CrewProfile).join(User).filter(User.email=='collision@example.com').one();q=db.query(CrewProfile).join(User).filter(User.email=='qa.auth.q@example.com').one();v=db.query(Vessel).filter_by(name='Fixture MV').one();call=db.query(VesselCall).filter_by(vessel_id=v.id).one();port=db.get(Port,rule.port_id);now=datetime.now(timezone.utc)
            for profile,bid,final in [(p,'QA-FARE-OWN-COMPLETED',2200),(q,'QA-FARE-FOREIGN-COMPLETED',2100)]:
                db.add(CabBooking(booking_id=bid,crew_id=profile.id,vessel_id=v.id,vessel_call_id=call.id,agency_id=call.agency_id,port_id=port.id,port=port.code,pickup_address='QA Historical Gangway',pickup_lat=0,pickup_lng=0,drop_address='QA Historical City',drop_lat=0,drop_lng=0,vehicle_type='ac',vehicle_name='QA Sedan 5h Package',estimated_price=2000,final_fare=final,distance_km=10,num_passengers=1,status='completed',provider_id=f['provider_id'],assigned_driver_id=f['driver_id'],driver_id=f['driver_id'],trip_type='package_trip',quote_snapshot={'trip_type':'package_trip','quoted_price':2000,'base_fare':2000,'included_minutes':300,'extra_hour_rate':100,'pricing_rule_id':rule.id,'pricing_rule_version':1},created_at=now-timedelta(days=2),trip_started_at=now-timedelta(days=1,hours=7),trip_completed_at=now-timedelta(days=1),final_return_at=now-timedelta(days=1)))
            db.commit();return {**f,'transfer_rule_id':t.id,'package_base':2000,'transfer_base':500,'extra_hour_rate':100,'fixture_only':True}
