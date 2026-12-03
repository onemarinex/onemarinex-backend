"""Fixed QA-only owner-lock scheduling and declared five-seat inventory."""
import threading
from app.db.session import SessionLocal,engine
assert engine.url.host=='127.0.0.1' and engine.url.port==55957 and engine.url.database=='company_ops_fixture'
def install(app):
    @app.post('/__fixture/batchb/owner-lock-barrier')
    def owner_lock_barrier():
        from batchb_reverify_fixture import STATE
        STATE['events']=[];STATE['gate']={'match':'from crew_profiles','pids':[],'barrier':threading.Barrier(2)}
        return {'participants':2,'match':'from crew_profiles','scope':'Before owner-row guard;existing SQL hooks retain native locks and transactions'}
    @app.post('/__fixture/batchb/five-seat-capacity')
    def five_seat_capacity():
        from app.db.models.pricing_controls import PricingVehicleCategory
        from app.db.models.port import Port
        with SessionLocal() as db:
            port=db.query(Port).filter_by(code='port_visakhapatnam').one();v=db.query(PricingVehicleCategory).filter_by(port_id=port.id,code='ac').one();v.seating_capacity=5;db.commit();return {'vehicle_id':v.id,'seating_capacity':5,'fixture_only':True}
