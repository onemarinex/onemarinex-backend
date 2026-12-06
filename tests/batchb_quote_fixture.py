"""Fixed synthetic pricing catalogue variants;live rule edits use genuine SA API."""
from pydantic import BaseModel
from fastapi import HTTPException
from app.db.session import SessionLocal,engine
assert engine.url.host=='127.0.0.1' and engine.url.port==55957 and engine.url.database=='company_ops_fixture'
class Variant(BaseModel):
    kind:str='aggregator'
class PortCatalogue(BaseModel):
    port_id:int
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
    @app.post('/__fixture/batchb/copy-port-catalogue')
    def copy_port_catalogue(body:PortCatalogue):
        from app.db.models.pricing_controls import PricingRule,PricingVehicleCategory,PricingDuration
        from app.db.models.port import Port
        with SessionLocal() as db:
            source=db.query(Port).filter_by(code='port_visakhapatnam').one();target=db.get(Port,body.port_id)
            if target is None or target.id==source.id:raise HTTPException(400,'Separate existing synthetic port required')
            def clone(model,obj,changes):
                data={c.name:getattr(obj,c.name) for c in model.__table__.columns if c.name not in {'id','created_at','updated_at'}};data.update(changes);row=model(**data);db.add(row);db.flush();return row
            vehicles={};durations={};ids=[]
            for rule in db.query(PricingRule).filter_by(port_id=source.id,is_active=True).all():
                if rule.vehicle_category_id not in vehicles:vehicles[rule.vehicle_category_id]=clone(PricingVehicleCategory,db.get(PricingVehicleCategory,rule.vehicle_category_id),{'port_id':target.id}).id
                if rule.duration_id is not None and rule.duration_id not in durations:durations[rule.duration_id]=clone(PricingDuration,db.get(PricingDuration,rule.duration_id),{'port_id':target.id}).id
                ids.append(clone(PricingRule,rule,{'port_id':target.id,'vehicle_category_id':vehicles[rule.vehicle_category_id],'duration_id':durations.get(rule.duration_id),'created_by':'QA isolated second-port catalogue prerequisite'}).id)
            db.commit();return {'port_id':target.id,'rule_ids':ids,'vehicle_ids':list(vehicles.values()),'fixture_only':True,'scope':'Same native pricing models copied todeclared isolated secondport;not application logic or configuration approval'}
    from batchb_dashboard_fixture import install as dashboard_install
    dashboard_install(app)
    from batchb_cancel_start_fixture import install as cancel_start_install
    cancel_start_install(app)
    from batchb_normal_decline_fixture import install as normal_decline_install
    normal_decline_install(app)
    from batchc_return_order_fixture import install as original_return_order_install
    original_return_order_install(app)
    from batchc_sos_commit_fixture import install as sos_commit_install
    sos_commit_install(app)

    from batchc_notification_race_fixture import install as notification_race_install
    notification_race_install(app)

    from batchc_sos_order_fixture import install as sos_order_install
    sos_order_install(app)

    from batchc_incident_race_fixture import install as incident_race_install
    incident_race_install(app)

    from batchc_sos_cancel_fixture import install as sos_cancel_install
    sos_cancel_install(app)

    from batchc_start_order_fixture import install as start_order_install
    start_order_install(app)

    from batchc_sos_note_order_fixture import install as sos_note_order_install
    sos_note_order_install(app)
