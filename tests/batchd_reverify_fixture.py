"""Batch D declared company-members fixture; private loopback QA only."""
from batchb_reverify_fixture import app
from app.db.session import SessionLocal,engine
from app.db.models.user import User
from app.db.models.shipping_company import ShippingCompany,CompanyUserMembership
from app.services.auth import get_password_hash
from fastapi import HTTPException
from app.api.v1 import routes_privacy
# Production mount parity from app/main.py1736-1737; native router bodies intact.
if not any(getattr(route,'path','')=='/api/v1/privacy/data-controls' for route in app.routes):
    app.include_router(routes_privacy.router,prefix='/api/v1')
    app.include_router(routes_privacy.admin_router,prefix='/api/v1/superadmin')
assert engine.url.host=='127.0.0.1' and engine.url.port==55957 and engine.url.database=='company_ops_fixture'
from batchd_artifact_fault_fixture import install as install_artifact_faults
install_artifact_faults(app)
from batchd_transition_fixture import install as install_transition_controls
install_transition_controls(app)
from batchd_pg_boot_fixture import install as install_disposable_pg_probe
install_disposable_pg_probe(app)
@app.post('/__fixture/batchd/company-members')
def company_members():
    with SessionLocal() as db:
        company=db.query(ShippingCompany).filter_by(legal_name='Fixture company').one_or_none()
        if company is None:raise HTTPException(400,'Declared fresh fixture required')
        if db.query(User).filter_by(email='viewer@example.com').first():raise HTTPException(409,'Fresh reset required')
        viewer=User(email='viewer@example.com',name='QA D Viewer',role='shipping_company',hashed_password=get_password_hash('fixture-only-secret'))
        db.add(viewer);db.flush();membership=CompanyUserMembership(company_id=company.id,user_id=viewer.id,role='VIEWER',enabled=True);db.add(membership);db.commit()
        return {'company_id':company.id,'viewer_user_id':viewer.id,'fixture_only':True,'admins':['admin@example.com','admin2@example.com']}
# D-specific approved shared fixture. These are synthetic prerequisites, never
# proof of registry onboarding, migration readiness or application operations.
from datetime import datetime,timezone
from sqlalchemy import update,text
from pydantic import BaseModel
from typing import Literal
from batcha_reverify_fixture import set_clock
from app.db.models.port import Port
from app.db.models.port_rule import PortRule
from app.db.models.port_geography import PortGeography
from app.db.models.agent_profile import AgentProfile
from app.db.models.aggregator_profile import AggregatorProfile
from app.db.models.vessel_call import VesselCall
from app.db.models.vessel import Vessel
from app.db.models.crew_assignment import CrewAssignment
from app.db.models.crew_profile import CrewProfile
from app.db.models.driver import Driver
from app.db.models.shipping_company import VesselRoleClaim
class SharedFixture(BaseModel):
    variant:Literal['base','no-vz-rule','registry','registry-inactive-published','registry-t04','registry-t05']='base'
@app.post('/__fixture/batchd/shared')
def shared_fixture(body:SharedFixture):
    set_clock(datetime(2026,6,15,12,tzinfo=timezone.utc),freeze=False)
    with SessionLocal() as db:
        old=db.query(Port).filter_by(code='port_visakhapatnam').one_or_none()
        original=db.query(ShippingCompany).filter_by(legal_name='Fixture company').one_or_none()
        if old is None or original is None or db.get(Port,701) is not None or db.get(ShippingCompany,801) is not None:
            raise HTTPException(409,'Fresh inherited reset required before approved D fixture')
        actors={u.email.split('@')[0]:u for u in db.query(User).all()}
        sa=actors['superadmin']
        # M14-02 registry variant: VZ active/published and MB inactive/hidden.
        # London (703) and Dubai (704) are deliberately absent so PM-T01 can
        # create the exact approved Z with no canonical-key collision.
        if body.variant=='registry':
            port_data=[(701,'QA Vizag','port_qa_vizag','IN','Asia/Kolkata',True),(702,'QA Mumbai','port_qa_mumbai','IN','Asia/Kolkata',False)]
            inactive={702};no_rule=set()
        elif body.variant=='registry-inactive-published':
            # PM-T03 second variant: MB is already published to crew but still
            # inactive, so activation alone must make it crew-available without
            # changing the publication flag.
            port_data=[(701,'QA Vizag','port_qa_vizag','IN','Asia/Kolkata',True),(702,'QA Mumbai','port_qa_mumbai','IN','Asia/Kolkata',True)]
            inactive={702};no_rule=set()
        elif body.variant=='registry-t04':
            # PM-T04: Z (703) is a hidden/inactive no-call port with reviewed
            # London geography; U (704) is an imported hidden port whose zone is
            # deliberately unverified (no rule and a non-fallback country).
            port_data=[(701,'QA Vizag','port_qa_vizag','IN','Asia/Kolkata',True),(702,'QA Mumbai','port_qa_mumbai','IN','Asia/Kolkata',False),(703,'QA London','port_qa_london','GB','Europe/London',False),(704,'QA Olympus','port_qa_olympus','GR','Europe/Athens',False)]
            inactive={702,703,704};no_rule={704}
        elif body.variant=='registry-t05':
            # PM-T05: MB (702) is active but hidden, so activation is already
            # satisfied and only publication changes. U (703) is inactive but
            # published, so it must never become crew-available.
            port_data=[(701,'QA Vizag','port_qa_vizag','IN','Asia/Kolkata',True),(702,'QA Mumbai','port_qa_mumbai','IN','Asia/Kolkata',False),(703,'QA Unavailable','port_qa_u','IN','Asia/Kolkata',True)]
            inactive={703};no_rule=set()
        else:
            port_data=[(701,'QA Vizag','port_qa_vizag','IN','Asia/Kolkata',True),(702,'QA Mumbai','port_qa_mumbai','IN','Asia/Kolkata',False),(703,'QA London','port_qa_london','GB','Europe/London',False),(704,'QA Dubai','port_qa_dubai','AE','Asia/Dubai',False)]
            inactive=set();no_rule=set()
        for pid,name,code,country,zone,visible in port_data:
            port=Port(id=pid,name=name,code=code,is_active=(pid not in inactive),crew_visible=visible);db.add(port);db.flush()
            # Approved legacy string codes are declared fixture aliases. The
            # application's ORM normalizer is not edited or replaced.
            db.execute(update(Port.__table__).where(Port.__table__.c.id==pid).values(code=code))
            db.add(PortGeography(port_id=pid,country_code=country,evidence_reference='QA-D-approved-synthetic-geography-'+str(pid),updated_by_user_id=sa.id))
            if not (pid==701 and body.variant=='no-vz-rule') and pid not in no_rule:
                db.add(PortRule(port_name=code,timezone=zone,opening_time='06:00',closing_time='18:00',working_days=['Mon','Tue','Wed','Thu','Fri','Sat','Sun'],helpline_number='+12025550109' if pid==701 else None,rules=[{'title':'QA global port guidance','description':'Shared all agencies','icon_type':'time'}] if pid==701 else []))
        # Move only the fresh, declared base call/providers into VZ; no protected
        # application history exists in this private database at this point.
        for vessel in db.query(Vessel):
            vessel.name='QA Vessel';vessel.imo_number='1234567';vessel.eta=datetime(2026,6,14,tzinfo=timezone.utc);vessel.etd=datetime(2026,6,16,tzinfo=timezone.utc)
        for call in db.query(VesselCall).filter_by(port_id=old.id):
            call.port_id=701;call.port_name='QA Vizag';call.port_timezone='Asia/Kolkata';call.vessel_name='QA Vessel';call.imo_number='1234567';call.started_at=datetime(2026,6,1,tzinfo=timezone.utc);call.eta=datetime(2026,6,14,tzinfo=timezone.utc);call.etd=datetime(2026,6,16,tzinfo=timezone.utc)
        for assignment in db.query(CrewAssignment):assignment.started_at=datetime(2026,6,1,1,tzinfo=timezone.utc)
        for agency in db.query(AgentProfile):agency.assigned_port='port_qa_vizag';agency.location='QA Vizag';agency.support_number=None;agency.agency_rules=None
        for provider in db.query(AggregatorProfile).filter_by(operating_port_id=old.id):provider.operating_port_id=701
        for rule in db.query(PortRule).filter(PortRule.port_name.in_([old.name,old.code])):db.delete(rule)
        db.flush();db.delete(old)
        company_a=ShippingCompany(id=801,legal_name='QA Shipping A',normalized_name='QA SHIPPING A',status='VERIFIED')
        company_b=ShippingCompany(id=802,legal_name='QA Shipping B',normalized_name='QA SHIPPING B',status='VERIFIED')
        db.add_all([company_a,company_b]);db.flush()
        for member in db.query(CompanyUserMembership).filter_by(company_id=original.id):member.company_id=801
        for claim in db.query(VesselRoleClaim).filter_by(company_id=original.id):
            claim.company_id=801;claim.imo_number='1234567';claim.effective_start=datetime(2026,6,1,tzinfo=timezone.utc);claim.effective_end=datetime(2026,7,1,tzinfo=timezone.utc)
        viewer=User(email='viewer@example.com',name='QA D Viewer',role='shipping_company',hashed_password=get_password_hash('fixture-only-secret'))
        cb=User(email='cb@example.com',name='QA D Company B Admin',role='shipping_company',hashed_password=get_password_hash('fixture-only-secret'))
        crew=User(email='crew@example.com',name='QA D Crew',role='crew',hashed_password=get_password_hash('fixture-only-secret'))
        db.add_all([viewer,cb,crew]);db.flush()
        db.add_all([CompanyUserMembership(company_id=801,user_id=viewer.id,role='VIEWER',enabled=True),CompanyUserMembership(company_id=802,user_id=cb.id,role='ADMIN',enabled=True)])
        db.add(CrewProfile(user_id=crew.id,full_name=crew.name,passport_number='QA7614001',nationality='IN',rank='AB',linkage_status='COMPLETE'))
        driver=db.query(Driver).filter_by(vehicle_number='FIXTURE').one();driver.email='driver.qa@example.com';driver.hashed_password=get_password_hash('QA-Driver-Only-2026!');driver.is_temp_password=0
        db.flush()
        db.execute(text("select setval(pg_get_serial_sequence('ports','id'),:v,true)"),{'v':max(p[0] for p in port_data)})
        db.execute(text("select setval(pg_get_serial_sequence('shipping_companies','id'),802,true)"))
        db.execute(text("select setval(pg_get_serial_sequence('vessel_calls','id'),1000000,false)"))
        db.commit()
        port_ids={'VZ':701,'MB':702}
        if body.variant=='registry-t04':port_ids.update({'LN':703,'U':704})
        if body.variant=='registry-t05':port_ids['U']=703
        return {'fixture_only':True,'source':'D-Architecture shared blocks314-320','variant':body.variant,'company_id':801,'company_b_id':802,'viewer_user_id':viewer.id,'crew_user_id':crew.id,'agent_id':actors['agent'].id,'port_id':701,'port_code':'port_qa_vizag','port_ids':port_ids,'clock':'2026-06-15T12:00:00Z ticking','browser_timezone':'Asia/Tokyo','driver_and_crew_credentials_separate':True,'new_registry_target_Z_created':False}
@app.post('/__fixture/batchd/missing-vz-rule')
def missing_vz_rule():
    with SessionLocal() as db:
        if db.get(Port,701) is None or db.get(ShippingCompany,801) is None:
            raise HTTPException(400,'Approved D fixture required')
        rules=db.query(PortRule).filter_by(port_name='port_qa_vizag').all()
        if len(rules)!=1:raise HTTPException(409,'One declared global rule required')
        for rule in rules:db.delete(rule)
        db.commit();return {'fixture_only':True,'variant':'approved M14-03 missing-global-row clone','port_id':701,'historical_call_timezone_unchanged':True}

class ContinuityFixture(BaseModel):
    assignment_id:int
    saved_trip:bool=False

@app.post('/__fixture/batchd/continuity')
def continuity_fixture(body:ContinuityFixture):
    """PM-T06/07 prerequisites only; never evidence of admission or trip start."""
    import secrets
    from datetime import timedelta
    from app.db.models.cab_booking import CabBooking,BookingStatus
    from app.db.models.driver_magic_link import DriverMagicLink
    from app.db.models.pricing_controls import PricingRideType,PricingVehicleCategory,PricingDuration,PricingRule
    with SessionLocal() as db:
        assignment=db.get(CrewAssignment,body.assignment_id)
        if assignment is None:raise HTTPException(400,'Declared native assignment required')
        call=db.get(VesselCall,assignment.vessel_call_id)
        if call.port_id!=701 or db.get(ShippingCompany,801) is None:raise HTTPException(400,'Approved D VZ fixture required')
        driver=db.query(Driver).filter_by(vehicle_number='FIXTURE').one()
        provider=db.get(AggregatorProfile,driver.aggregator_id)
        provider.operating_port_id=701;provider.provider_type='partnered_driver';provider.status='Active'
        # PM-T06/07 require otherwise-admissible fresh booking. Keep the approved
        # June15 clock; this explicit control clone stays outside the final-2h
        # closing cutoff. The registry action remains the only admission change.
        rule_vz=db.query(PortRule).filter_by(port_name='port_qa_vizag').one()
        rule_vz.closing_time='22:00'
        driver.vehicle_type='ac';driver.vehicle_name='QA Sedan';driver.status='Available'
        ride=db.query(PricingRideType).filter_by(code='package_trip').first()
        if ride is None:
            ride=PricingRideType(code='package_trip',name='QA five hour package',pricing_mode='package',supports_duration=True,is_active=True);db.add(ride);db.flush()
        vehicle=db.query(PricingVehicleCategory).filter_by(port_id=701,code='ac').first()
        if vehicle is None:
            vehicle=PricingVehicleCategory(port_id=701,code='ac',name='QA Sedan',seating_capacity=4,is_active=True);db.add(vehicle);db.flush()
        duration=db.query(PricingDuration).filter_by(port_id=701,ride_type_id=ride.id,duration_minutes=300).first()
        if duration is None:
            duration=PricingDuration(port_id=701,ride_type_id=ride.id,name='5 hours',duration_minutes=300,is_active=True);db.add(duration);db.flush()
        rule=db.query(PricingRule).filter_by(port_id=701,ride_type_id=ride.id,vehicle_category_id=vehicle.id,provider_type='partner_drivers',duration_id=duration.id).first()
        if rule is None:
            rule=PricingRule(port_id=701,ride_type_id=ride.id,vehicle_category_id=vehicle.id,provider_type='partner_drivers',duration_id=duration.id,base_fare=2000,included_km=50,price_per_extra_hour=100,is_active=True,is_archived=False,version=1,created_by='QA declared PM-T06/07 prerequisite');db.add(rule)
        # The approved C1 tenure applies to this synthetic hull as a prerequisite.
        for claim in db.query(VesselRoleClaim).filter_by(company_id=801):
            claim.imo_number=call.imo_number;claim.vessel_id=call.vessel_id
        result={'fixture_only':True,'port_id':701,'assignment_id':assignment.id,'call_id':call.id}
        if body.saved_trip:
            if db.query(CabBooking).filter_by(booking_id='QA-D-CONTINUITY').first():raise HTTPException(409,'Fresh saved trip required')
            now=datetime.now(timezone.utc)
            booking=CabBooking(booking_id='QA-D-CONTINUITY',crew_id=assignment.crew_profile_id,crew_assignment_id=assignment.id,vessel_id=call.vessel_id,vessel_call_id=call.id,agency_id=call.agency_id,port_id=701,port='port_qa_vizag',context_resolution='CONFIRMED_AGENCY',pickup_address='QA Gangway',pickup_lat=17.69,pickup_lng=83.29,drop_address='QA City',drop_lat=17.74,drop_lng=83.35,vehicle_type='ac',vehicle_name='QA Sedan 5h Package',estimated_price=2000,distance_km=6,status=BookingStatus.ON_TRIP,assigned_driver_id=driver.id,driver_id=driver.id,provider_id=provider.id,trip_type='package_trip',quote_snapshot={'trip_type':'package_trip','quoted_price':2000,'base_fare':2000,'included_minutes':300,'extra_hour_rate':100,'pricing_rule_version':1,'fixture_origin':'approved saved ON_TRIP prerequisite'},trip_started_at=now,started_at=now,num_passengers=1,otp='804216')
            db.add(booking);db.flush();driver.status='Busy'
            link=DriverMagicLink(booking_id=booking.id,token=secrets.token_urlsafe(32),created_by_aggregator_id=provider.id,itinerary_stops=[{'id':'pickup','name':'QA Gangway','type':'pickup','lat':17.69,'lng':83.29},{'id':'trip_end','name':'Trip End (Port)','type':'trip_end','lat':17.69,'lng':83.29}],otp_verified_at=now,expires_at=now+timedelta(hours=18));db.add(link);db.flush()
            result.update(booking_id=booking.booking_id,booking_pk=booking.id,token=link.token,started_at=now.isoformat())
        db.commit();return result

@app.post('/__fixture/batchd/legacy-aliases')
def legacy_aliases_fixture():
    """Declared M14-06 legacy data clone, no schema change or repair."""
    from app.services.port_time import strict_port_timezone
    with SessionLocal() as db:
        if db.get(Port,701) is None or db.get(ShippingCompany,801) is None:
            raise HTTPException(400,'Approved D shared clone required')
        # SQL deliberately preserves conflicting historical name/key metadata;
        # ORM normalization would silently repair the scenario under review.
        db.execute(text("UPDATE ports SET name='QA Vizag' WHERE id=702"))
        db.execute(text("UPDATE port_rules SET timezone='QA/Unknown' WHERE port_name IN ('port_qa_london','port_qalondon')"))
        db.execute(text("UPDATE port_geography SET evidence_reference='' WHERE port_id=703"))
        db.commit()
        return {'fixture_only':True,'schema_changed':False,'repair_performed':False,
                'aliases':{v:strict_port_timezone(db,port_name=v) for v in ['QA Vizag','port_qa_vizag','Port of QA Vizag','QA London']},
                'stable_id_zone':strict_port_timezone(db,port_id=701)}

class WelfareScaleFixture(BaseModel):
    vessels:int

@app.post('/__fixture/batchd/welfare-scale')
def welfare_scale_fixture(body:WelfareScaleFixture):
    """M13-08 benchmark prerequisites only, not native survey submission proof."""
    from app.db.models.welfare_feedback import WelfareFeedback
    if body.vessels not in (1,2,25,100):raise HTTPException(400,'Declared scale only')
    with SessionLocal() as db:
        if db.get(ShippingCompany,801) is None:raise HTTPException(400,'Approved D clone required')
        template=db.query(VesselRoleClaim).filter_by(company_id=801).first()
        if template is None:raise HTTPException(400,'Approved claim template required')
        role=template.role;ids=[];cohorts=[]
        # Remove inherited sample entitlement from this declared isolated scale.
        # No product revocation behavior is credited by this prerequisite.
        for old in db.query(VesselRoleClaim).filter_by(company_id=801):
            old.status='REVOKED';old.revoked_at=datetime.now(timezone.utc)
        for i in range(body.vessels):
            digits=str(880000+i);imo=digits+str(sum(int(d)*(7-j) for j,d in enumerate(digits))%10)
            vessel=Vessel(name=f'QA SCALE {i:03d}',imo_number=imo,vessel_type='Bulk Carrier',agent_id=None)
            db.add(vessel);db.flush()
            call=VesselCall(vessel_id=vessel.id,vessel_name=vessel.name,imo_number=imo,port_id=701,port_name='port_qa_vizag',port_timezone='Asia/Kolkata',started_at=datetime(2026,6,1,tzinfo=timezone.utc),ended_at=datetime(2026,6,14,tzinfo=timezone.utc),status='SAILED')
            db.add(call);db.flush();ids.append(vessel.id)
            db.add(VesselRoleClaim(company_id=801,vessel_id=vessel.id,imo_number=imo,role=role,status='APPROVED',effective_start=datetime(2026,5,1,tzinfo=timezone.utc),effective_end=datetime(2026,7,1,tzinfo=timezone.utc),evidence_reference='QA scale declared prerequisite'))
            members=[]
            for peer in range((4 if i==0 else 5) if body.vessels==2 else 5):
                user=User(email=f'qa.scale.{i}.{peer}@example.com',name=f'QA Scale {i} {peer}',role='crew',hashed_password=get_password_hash('fixture-only-secret') if body.vessels==2 else 'unused-fixture-account-no-login')
                db.add(user);db.flush();profile=CrewProfile(user_id=user.id,full_name=user.name,passport_number=f'QASC{i:03d}{peer}',nationality='IN',rank='AB')
                db.add(profile);db.flush();assignment=CrewAssignment(vessel_call_id=call.id,crew_profile_id=profile.id,crew_name=user.name,started_at=datetime(2026,6,1,tzinfo=timezone.utc),ended_at=datetime(2026,6,14,tzinfo=timezone.utc))
                db.add(assignment);db.flush();members.append({'actor':f'qa.scale.{i}.{peer}','assignment_id':assignment.id})
                if body.vessels!=2:db.add(WelfareFeedback(user_id=user.id,assignment_id=assignment.id,vessel_call_id=call.id,vessel_id=vessel.id,port_id=701,experience_at=datetime(2026,6,10,8,tzinfo=timezone.utc),answers={'went_ashore':'YES','difficulty':'NONE','satisfaction':4},message='QA SCALE PRIVATE MARKER'))
            cohorts.append({'vessel_id':vessel.id,'call_id':call.id,'members':members})
        db.commit();return {'fixture_only':True,'vessel_ids':ids,'surveys_per_vessel':0 if body.vessels==2 else 5,'cohorts':cohorts,'role':role,'native_submission_claim':False}

# Read-only trace wrappers count calls without changing arguments, results or SQL.
import functools,hashlib,re
from sqlalchemy import event as sa_event
from app.api.v1 import routes_welfare as _qa_welfare
_scale_trace={'armed':False,'publication_calls':0,'sql_fingerprints':{}}
_native_publication=_qa_welfare.survey_publication_ids
@functools.wraps(_native_publication)
def _observe_publication(*args,**kwargs):
    if _scale_trace['armed']:_scale_trace['publication_calls']+=1
    return _native_publication(*args,**kwargs)
_qa_welfare.survey_publication_ids=_observe_publication
@sa_event.listens_for(engine,'before_cursor_execute')
def _observe_scale_sql(connection,cursor,statement,parameters,context,executemany):
    if _scale_trace['armed']:
        digest=hashlib.sha256(re.sub(r'\s+',' ',statement).strip().encode()).hexdigest()
        counts=_scale_trace['sql_fingerprints'];counts[digest]=counts.get(digest,0)+1
@app.post('/__fixture/batchd/query-trace')
def arm_scale_trace():
    _scale_trace.update(armed=True,publication_calls=0,sql_fingerprints={});return {'fixture_only':True,'parameters_recorded':False}
@app.get('/__fixture/batchd/query-trace')
def read_scale_trace():
    _scale_trace['armed']=False;return dict(_scale_trace,total_sql=sum(_scale_trace['sql_fingerprints'].values()),observer_only=True)

class DstFixture(BaseModel):
    assignment_id:int|None=None
@app.post('/__fixture/batchd/dst')
def dst_fixture(body:DstFixture):
    """Declared London 24h transfer price and reviewer tenure; not test outcomes."""
    from datetime import timedelta
    from app.db.models.pricing_controls import PricingRideType,PricingVehicleCategory,PricingRule
    with SessionLocal() as db:
        port=db.get(Port,703)
        if port is None or port.name!='QA London':raise HTTPException(400,'Approved D London required')
        if body.assignment_id is None:
            # A temporal clone can move before the shared fixture's June login.
            # Clear only synthetic pre-clone attempt stamps; native auth stays mounted.
            for user in db.query(User):
                user.last_auth_attempt_at=None;user.auth_locked_until=None;user.failed_auth_attempts=0
        port.crew_visible=True
        db.flush()
        rule=db.query(PortRule).filter_by(port_name='port_qa_london').one()
        rule.opening_time='00:00';rule.closing_time='00:00';rule.timezone='Europe/London'
        agent=db.query(AgentProfile).join(User).filter(User.email=='agent@example.com').one()
        agent.assigned_port=port.code;agent.location='QA London'
        driver=db.query(Driver).filter_by(vehicle_number='FIXTURE').one()
        driver.vehicle_type='ac';driver.vehicle_name='QA Sedan';driver.status='Available'
        provider=db.get(AggregatorProfile,driver.aggregator_id)
        provider.operating_port_id=703;provider.provider_type='partnered_driver';provider.status='Active'
        ride=db.query(PricingRideType).filter_by(code='coordinated_transfer').first()
        if ride is None:
            ride=PricingRideType(code='coordinated_transfer',name='QA Transfer',pricing_mode='distance',supports_duration=False,is_active=True);db.add(ride);db.flush()
        vehicle=db.query(PricingVehicleCategory).filter_by(port_id=703,code='ac').first()
        if vehicle is None:
            vehicle=PricingVehicleCategory(port_id=703,code='ac',name='QA Sedan',seating_capacity=4,is_active=True);db.add(vehicle);db.flush()
        if not db.query(PricingRule).filter_by(port_id=703,ride_type_id=ride.id,vehicle_category_id=vehicle.id).first():
            db.add(PricingRule(port_id=703,ride_type_id=ride.id,vehicle_category_id=vehicle.id,provider_type='partner_drivers',base_fare=500,minimum_fare=500,price_per_km=0,price_per_minute=0,platform_commission_pct=0,adjustments=[],is_active=True,is_archived=False,version=1,created_by='QA D DST prerequisite'))
        if body.assignment_id is not None:
            a=db.get(CrewAssignment,body.assignment_id);call=db.get(VesselCall,a.vessel_call_id)
            for claim in db.query(VesselRoleClaim).filter_by(company_id=801):
                claim.vessel_id=call.vessel_id;claim.imo_number=call.imo_number
                claim.effective_start=datetime.now(timezone.utc)-timedelta(days=10);claim.effective_end=datetime.now(timezone.utc)+timedelta(days=10)
        db.commit();return {'fixture_only':True,'port_id':703,'schedule':'00:00-00:00','timezone':'Europe/London'}

class CompanyActors(BaseModel):
    intake:bool=False
    role:Literal['shipping_company','crew']='shipping_company'
@app.post('/__fixture/batchd/company-actors')
def company_actors(body:CompanyActors):
    from pathlib import Path
    import hashlib
    with SessionLocal() as db:
        if db.get(ShippingCompany,802) is None:raise HTTPException(400,'Approved fresh D fixture required')
        u=User(email='qa.d.u@example.com',name='QA D Unaffiliated U',role=body.role,hashed_password=get_password_hash('fixture-only-secret'))
        db.add(u);db.flush()
        if body.role=='crew':
            db.add(CrewProfile(user_id=u.id,full_name=u.name,rank='AB',nationality='IN',passport_number='QA-D-SECOND-OWN-CREW'))
        if body.intake:
            company=db.get(ShippingCompany,801);company.legal_name='QA Independent Existing';company.normalized_name='QA INDEPENDENT EXISTING'
        evidence=Path('/tmp/heyports-qa-private/company-authority.txt');evidence.parent.mkdir(parents=True,exist_ok=True);evidence.write_text('Synthetic QA representative authority; no real identity documents.\n')
        db.commit();return {'fixture_only':True,'u_user_id':u.id,'u_email':u.email,'evidence_reference':str(evidence),'evidence_sha256':hashlib.sha256(evidence.read_bytes()).hexdigest(),'email_fixture_mapping':'Source .invalid placeholder mapped to reserved example.com, in-memory sink only.'}

class ReactivationFixture(BaseModel):
    race:bool=False
@app.post('/__fixture/batchd/reactivation')
def reactivation_fixture(body:ReactivationFixture):
    with SessionLocal() as db:
        if db.get(ShippingCompany,801) is None or db.get(User,9003) is not None:raise HTTPException(400,'Fresh approved D clone required')
        u=User(id=9003,email='qa.d.reactivate@example.com',name='QA Reactivation U',role='shipping_company',hashed_password=get_password_hash('fixture-only-secret'))
        u2=User(id=9004,email='qa.d.reactivate2@example.com',name='QA Reactivation U2',role='shipping_company',hashed_password=get_password_hash('fixture-only-secret'))
        db.add_all([u,u2]);db.flush()
        db.add_all([CompanyUserMembership(company_id=801,user_id=u.id,role='VIEWER',enabled=False),CompanyUserMembership(company_id=802,user_id=u.id,role='ANALYST',enabled=not body.race),CompanyUserMembership(company_id=801,user_id=u2.id,role='VIEWER',enabled=False)])
        db.execute(text("select setval(pg_get_serial_sequence('users','id'),9004,true)"));db.commit()
        return {'fixture_only':True,'u_id':9003,'u2_id':9004,'u_email':u.email,'race':body.race}

class CompanyBarrier(BaseModel):
    match:Literal['company_invitations','company_onboarding_drafts']
@app.post('/__fixture/batchd/company-barrier')
def company_barrier(body:CompanyBarrier):
    import threading
    from batchb_reverify_fixture import STATE
    STATE.update(gate={'match':'from '+body.match,'pids':[],'barrier':threading.Barrier(2)},events=[])
    return {'armed':True,'match':body.match,'application_locks_unchanged':True}

@app.get('/__fixture/batchd/company-observer')
def company_observer():
    from app.db.models.company_invitation import CompanyInvitation
    with SessionLocal() as db:
        return {'fixture_only':True,'invitations':[{'id':x.id,'company_id':x.company_id,'role':x.role,'digest':x.token_hash,'expires_at':x.expires_at,'created_at':x.created_at,'accepted_at':x.accepted_at} for x in db.query(CompanyInvitation)]}
