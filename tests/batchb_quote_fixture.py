"""Fixed synthetic pricing catalogue variants;live rule edits use genuine SA API."""
from pydantic import BaseModel
from fastapi import HTTPException
from app.db.session import SessionLocal,engine
assert engine.url.host=='127.0.0.1' and engine.url.port==55957 and engine.url.database=='company_ops_fixture'
class Variant(BaseModel):
    kind:str='aggregator'
def install(app):
    @app.post('/__fixture/batchb/quote-variant')
    def quote_variant(body:Variant):
        from app.db.models.pricing_controls import PricingRule,PricingDuration,PricingVehicleCategory
        from app.db.models.aggregator_profile import AggregatorProfile
        from app.db.models.driver import Driver
        from app.db.models.port import Port
        from app.db.models.port_rule import PortRule
        with SessionLocal() as db:
            port=db.query(Port).filter_by(code='port_visakhapatnam').one();driver=db.query(Driver).filter_by(vehicle_number='FIXTURE').one();g=db.get(AggregatorProfile,driver.aggregator_id);g.provider_type='aggregator';g.status='Active';g.operating_port_id=port.id
            rules=db.query(PricingRule).filter_by(port_id=port.id).all()
            for r in rules:r.provider_type='aggregators'
            rule=next(r for r in rules if r.duration_id is not None)
            if body.kind=='wrong_port':
                other=Port(name='QA Quote Other Port',code='qa-placeholder-other-quote',is_active=True,crew_visible=True);db.add(other);db.flush();db.add(PortRule(port_name=other.name,timezone='Asia/Kolkata'));vehicle=PricingVehicleCategory(port_id=other.id,code='ac',name='QA Sedan',seating_capacity=4,is_active=True);db.add(vehicle);db.flush();duration=PricingDuration(port_id=other.id,ride_type_id=rule.ride_type_id,name='5 hours',duration_minutes=300,is_active=True);db.add(duration);db.flush();rule.port_id=other.id;rule.vehicle_category_id=vehicle.id;rule.duration_id=duration.id
            elif body.kind!='aggregator':raise HTTPException(400,'Fixed quote variants only')
            db.commit();return {'kind':body.kind,'provider_id':g.id,'package_rule_id':rule.id,'fixture_only':True}
    from batchb_dashboard_fixture import install as dashboard_install
    dashboard_install(app)
