"""QA-only auth fixtures and SQL scheduling instrumentation for Batch B.

Inherits the guarded disposable database and transport sinks. Production route
handlers, authentication dependencies and schemas are not replaced.
"""
import threading
import time
from datetime import datetime, timezone, timedelta

from fastapi import HTTPException
from pydantic import BaseModel
from sqlalchemy import event, select, text
from batcha_reverify_fixture import app, SessionLocal, engine, outbox
from app.db.models.user import User
from app.db.models.driver import Driver
from app.db.models.crew_profile import CrewProfile
from app.db.models.email_verification import EmailVerification
from app.db.models.password_reset import PasswordReset
from app.services.auth import get_password_hash, verify_password
from app.services.auth_sessions import create_session
from app.api.v1 import registration

assert engine.url.host=='127.0.0.1' and engine.url.port==55957 and engine.url.database=='company_ops_fixture'
PASSWORD='fixture-only-secret'
STATE={'gate':None,'fault':None,'events':[]}
LOCK=threading.Lock()

def log(kind,**data):
    with LOCK: STATE['events'].append({'kind':kind,'monotonic_ns':time.monotonic_ns(),**data})

@event.listens_for(engine,'before_cursor_execute')
def before(conn,cursor,statement,parameters,context,executemany):
    sql=statement.lower().strip()
    pid=conn.connection.driver_connection.get_backend_pid()
    gate=STATE['gate']
    if gate and sql.startswith('select') and gate['match'] in sql and 'for update' in sql:
        with LOCK:
            take=pid not in gate['pids'] and len(gate['pids'])<2
            if take: gate['pids'].append(pid)
        if take:
            log('before-select',pid=pid,for_update='for update' in sql,match=gate['match'])
            try: gate['barrier'].wait(timeout=12);log('barrier-released',pid=pid)
            except threading.BrokenBarrierError: log('barrier-timeout',pid=pid)
    fault=STATE['fault']
    if fault and sql.startswith(fault):
        STATE['fault']=None
        log('one-shot-fault-before-execute',pid=pid,match=fault)
        raise RuntimeError('QA one-shot signup flush failure')

@event.listens_for(engine,'after_cursor_execute')
def after(conn,cursor,statement,parameters,context,executemany):
    sql=statement.lower().strip();gate=STATE['gate']
    if not gate or not sql.startswith('select') or gate['match'] not in sql or 'for update' in sql:return
    pid=conn.connection.driver_connection.get_backend_pid()
    with LOCK:
        take=pid not in gate['pids'] and len(gate['pids'])<2
        if take:gate['pids'].append(pid)
    if take:
        log('after-unlocked-select',pid=pid,match=gate['match'])
        try:gate['barrier'].wait(timeout=12);log('barrier-released',pid=pid)
        except threading.BrokenBarrierError:log('barrier-timeout',pid=pid)

@app.post('/__fixture/batchb/auth')
def auth_seed():
    STATE.update(gate=None,fault=None,events=[])
    with SessionLocal() as db:
        for index,email in enumerate(['collision@example.com','qa.auth.q@example.com']):
            user=User(email=email,name='QA Auth '+str(index),role='crew',mobile_number='55501010'+str(index),hashed_password=get_password_hash(PASSWORD))
            db.add(user);db.flush()
            db.add(CrewProfile(user_id=user.id,full_name=user.name,rank='AB',nationality='IN',passport_number='QA88770'+str(index),linkage_status='COMPLETE'))
        driver=db.query(Driver).filter_by(vehicle_number='FIXTURE').one()
        driver.email='collision@example.com';driver.hashed_password=get_password_hash('QA-Driver-Only-2027!');driver.is_temp_password=0;driver.status='Available'
        db.commit()
        return {'user_id':db.query(User).filter_by(email='collision@example.com').one().id,'q_id':db.query(User).filter_by(email='qa.auth.q@example.com').one().id,'driver_id':driver.id,'same_email_principals':True}

class Schedule(BaseModel):
    match:str
@app.post('/__fixture/batchb/barrier')
def schedule(body:Schedule):
    if body.match not in {'from email_verifications','from users','from password_resets','from driver_magic_links','from aggregator_profiles','from crew_assignments'}:raise HTTPException(400,'Unsupported isolated scheduling boundary')
    STATE['gate']={'match':body.match,'pids':[],'barrier':threading.Barrier(2)}
    return {'armed':True,'match':body.match,'placement':'before database SELECT; lock acquisition remains genuine','participants':2}

@app.get('/__fixture/batchb/schedule')
def schedule_state():
    gate=STATE['gate']
    return {'pids':gate['pids'] if gate else [],'events':STATE['events'],'fault_pending':STATE['fault']}

class Adjust(BaseModel):
    email:str
    kind:str
    attempts:int=0
    expires_at:datetime|None=None
@app.post('/__fixture/batchb/adjust')
def adjust(body:Adjust):
    if body.email not in {'collision@example.com','qa.auth.q@example.com'} and not body.email.startswith('qa.batchb.'):
        raise HTTPException(400,'Synthetic auth address only')
    with SessionLocal() as db:
        if body.kind=='registration':
            row=db.query(EmailVerification).filter_by(email=body.email).one();row.attempts=body.attempts
            if body.expires_at:row.expires_at=body.expires_at.replace(tzinfo=None)
        elif body.kind=='login':
            row=db.query(User).filter_by(email=body.email).one();row.failed_auth_attempts=body.attempts;row.auth_locked_until=None;row.last_auth_attempt_at=None
        elif body.kind=='reset':
            user=db.query(User).filter_by(email=body.email).one()
            row=db.query(PasswordReset).filter_by(user_id=user.id).one()
            if body.expires_at:row.expires_at=body.expires_at.replace(tzinfo=None)
        else:raise HTTPException(400,'Unknown fixture kind')
        db.commit()
        return {'fixture_only':True,'kind':body.kind,'attempts':body.attempts,'expires_at':body.expires_at}

@app.post('/__fixture/batchb/signup-fault')
def signup_fault():
    STATE['fault']='insert into crew_profiles'
    return {'armed':True,'before_execute':'insert into crew_profiles','one_shot':True}

@app.get('/__fixture/batchb/auth-state')
def auth_state():
    with SessionLocal() as db:
        return {'challenges':[{'id':r.id,'email':r.email,'attempts':r.attempts,'expires_at':r.expires_at,'verified':r.verified} for r in db.query(EmailVerification)],
                'resets':[{'id':r.id,'user_id':r.user_id,'driver_id':r.driver_id,'expires_at':r.expires_at,'storage_is_one_way_hash':bool(r.token and r.token.startswith(('$2a$','$2b$','$2y$')))} for r in db.query(PasswordReset)],
                'driver_credentials':[{'id':r.id,'usable_credential_present':bool(r.hashed_password),'enrollment_pending':r.is_temp_password==1} for r in db.query(Driver)],
                'credentials':[{'id':r.id,'email':r.email,'original_credential_matches':verify_password(PASSWORD,r.hashed_password),'changed_credential_matches':verify_password('QA-Changed-Only-2027!',r.hashed_password),'reset_credential_matches':verify_password('QA-Reset-Only-2027!',r.hashed_password)} for r in db.query(User).filter(User.email.in_(['collision@example.com','qa.auth.q@example.com']))]}

@app.post('/__fixture/batchb/expired-credential')
def expired_credential():
    from jose import jwt
    from app.core.config import settings
    with SessionLocal() as db:
        user=db.query(User).filter_by(email='collision@example.com').one()
        access,refresh=create_session(db,user,'user');db.commit()
        claims=jwt.get_unverified_claims(access);claims['exp']=datetime.now(timezone.utc)-timedelta(minutes=1)
        return {'access_token':jwt.encode(claims,settings.SECRET_KEY,algorithm=settings.ALGORITHM)}

MAIL_FAIL=False
AUTH_MAIL_LOG=[]
from app.services import email
def capture_mail(to,subject,body,**kwargs):
    outbox.append({'to':to,'subject':subject,'body':body})
    AUTH_MAIL_LOG.append({'to':to,'subject':subject,'body':body})
    log('mail-transport',to=to,success=not MAIL_FAIL)
    return not MAIL_FAIL
email.send_email=capture_mail

@app.get('/__fixture/batchb/outbox')
def all_auth_mail():return AUTH_MAIL_LOG

class MailMode(BaseModel):
    fail:bool=False
@app.post('/__fixture/batchb/mail-mode')
def mail_mode(body:MailMode):
    global MAIL_FAIL
    MAIL_FAIL=body.fail
    return {'synthetic_transport_failure':MAIL_FAIL}

# Production-mounted standalone review router; fixture observes genuine policy.
from app.api.v1 import routes_reviews
app.include_router(routes_reviews.router,prefix='/api/v1/reviews')

class Facilities(BaseModel):
    inactive:bool=False
@app.post('/__fixture/batchb/facilities')
def facility_seed(body:Facilities):
    from app.db.models.port import Port
    from app.db.models.port_rule import PortRule
    from app.db.models.vendors import Vendors
    from app.db.models.venue_review import VenueReview
    from app.db.models.cab_booking import CabBooking,BookingStatus
    from app.db.models.vessel import Vessel
    from app.db.models.vessel_call import VesselCall
    from app.db.models.port_service_request import PortServiceRequest
    with SessionLocal() as db:
        vz=db.query(Port).filter_by(code='port_visakhapatnam').one()
        vz.is_active=True;vz.crew_visible=True
        mb=Port(name='Mumbai',code='port_mumbai',is_active=True,crew_visible=True)
        hidden=Port(name='QA Not Yet Live',code='qa_not_yet_live',is_active=False,crew_visible=False)
        db.add_all([mb,hidden]);db.flush()
        db.add(PortRule(port_name=mb.code,timezone='Asia/Kolkata'))
        shared=db.query(PortRule).filter(PortRule.port_name.in_([vz.name,vz.code])).first()
        shared.opening_time='08:00';shared.closing_time='22:00'
        from app.db.models.aggregator_profile import AggregatorProfile
        other=db.query(User).filter_by(email='otherprovider@example.com').one()
        db.query(AggregatorProfile).filter_by(user_id=other.id).update({'operating_port_id':mb.id})
        p=db.query(User).filter_by(email='collision@example.com').one()
        q=db.query(User).filter_by(email='qa.auth.q@example.com').one()
        p.name=None
        for user,port in [(p,vz),(q,mb)]:
            db.query(CrewProfile).filter_by(user_id=user.id).update({'current_port':port.name})
        def venue(port,name,status):
            v=Vendors(port_id=port.id,name=name,location_name='QA maritime facility',distance_from_port=1,rating=4,lat=17.74,lng=83.35,phone='5550101004',email='qa.venue@example.com',status=status,category='restaurant',images=[])
            db.add(v);db.flush();return v
        fx=venue(vz,'QA VZ Facility','Inactive' if body.inactive else 'Active')
        fy=venue(mb,'QA MB Facility','Active')
        off=venue(vz,'QA Inactive Facility','Inactive')
        db.add(VenueReview(venue_type='restaurant',venue_id=fx.id,user_id=p.id,rating=4,review_text='QA retained legacy review'))
        profile=db.query(CrewProfile).filter_by(user_id=p.id).one()
        driver=db.query(Driver).filter_by(vehicle_number='FIXTURE').one()
        vessel=db.query(Vessel).filter_by(name='Fixture MV').one()
        call=db.query(VesselCall).filter_by(vessel_id=vessel.id).one()
        booking=CabBooking(booking_id='QA-B-REVIEW',crew_id=profile.id,port_id=vz.id,port=vz.code,vessel_id=vessel.id,vessel_call_id=call.id,agency_id=call.agency_id,context_resolution='CONFIRMED_AGENCY',pickup_address='QA Gangway',pickup_lat=17.69,pickup_lng=83.29,drop_address=fx.name,drop_lat=17.74,drop_lng=83.35,vehicle_type='ac',vehicle_name='QA Sedan',estimated_price=2000,final_fare=2000,distance_km=6,status=BookingStatus.COMPLETED,assigned_driver_id=driver.id,provider_id=driver.aggregator_id,trip_started_at=datetime.now(timezone.utc)-timedelta(hours=5),trip_completed_at=datetime.now(timezone.utc),final_return_at=datetime.now(timezone.utc),final_return_latitude=17.69,final_return_longitude=83.29,num_passengers=1)
        db.add(booking);db.commit()
        return {'vz':{'id':vz.id,'code':vz.code},'mb':{'id':mb.id,'code':mb.code},'hidden':{'id':hidden.id,'code':hidden.code},'fx':fx.id,'fy':fy.id,'inactive':off.id,'booking_id':booking.booking_id,'driver_id':driver.id,'legacy_review_ids':[r.id for r in db.query(VenueReview)],'owner_profile_id':profile.id,'caller_port':vz.name}

class Interest(BaseModel):
    port_code:str
    count:int
@app.post('/__fixture/batchb/interest')
def interest_seed(body:Interest):
    from app.db.models.port_service_request import PortServiceRequest
    from app.services.port_identity import canonical_port_code
    if body.port_code not in {canonical_port_code('QA Not Yet Live'),'port_visakhapatnam'} or body.count not in {0,20}:raise HTTPException(400,'Bound synthetic count/port only')
    with SessionLocal() as db:
        db.query(PortServiceRequest).filter_by(port_code=body.port_code).delete()
        for i in range(body.count):db.add(PortServiceRequest(port_code=body.port_code,email=f'qa.interest{i}@example.com',request_type='service_request'))
        db.commit();return {'actual_rows':body.count,'port_code':body.port_code}

from app.api.v1 import routes_payments
app.include_router(routes_payments.router,prefix='/api/v1/crew/payments')
from app.services import payments
PAYMENT_CALLS=[]
def fake_order(*args,**kwargs):
    PAYMENT_CALLS.append({'operation':'create_order','amount':args[0] if args else None})
    return {'order_id':'order_qa_adapter','currency':'INR','amount_paise':200000,'key_id':'qa-disabled-adapter','mock':False}
def fake_verify(*args,**kwargs):
    PAYMENT_CALLS.append({'operation':'verify_payment_signature'})
    return False
payments.create_order=fake_order
payments.verify_payment_signature=fake_verify
@app.get('/__fixture/batchb/payment-adapter')
def payment_adapter():return {'calls':PAYMENT_CALLS,'transport':'synthetic no-egress adapter; genuine router guard retained'}

@app.post('/__fixture/batchb/booking-guards')
def booking_guards():
    import secrets
    from app.db.models.cab_booking import CabBooking
    from app.db.models.payment import Payment
    from app.db.models.booking_invitation import BookingInvitation
    from app.db.models.driver_magic_link import DriverMagicLink,DriverMagicLinkReachEvent
    from app.db.models.aggregator_profile import AggregatorProfile
    PAYMENT_CALLS.clear()
    with SessionLocal() as db:
        p=db.query(User).filter_by(email='collision@example.com').one()
        q=db.query(User).filter_by(email='qa.auth.q@example.com').one()
        owner=db.query(CrewProfile).filter_by(user_id=p.id).one()
        invitee=db.query(CrewProfile).filter_by(user_id=q.id).one()
        r=User(email='qa.auth.r@example.com',name='QA foreign crew',role='crew',hashed_password=get_password_hash(PASSWORD))
        db.add(r);db.flush()
        foreign=CrewProfile(user_id=r.id,full_name='QA Foreign R',rank='AB',nationality='PH',passport_number='QA887799')
        db.add(foreign)
        provider_user=db.query(User).filter_by(email='otherprovider@example.com').one()
        provider=db.query(AggregatorProfile).filter_by(user_id=provider_user.id).one()
        other_driver=Driver(aggregator_id=provider.id,name='QA foreign driver',phone='5550101005',vehicle_number='QA-FOREIGN',rating=3.5)
        db.add(other_driver);db.flush()
        booking=db.query(CabBooking).filter_by(booking_id='QA-B-REVIEW').one()
        booking.quote_snapshot={'base_fare':2000,'quoted_price':2000,'included_minutes':300,'extra_hour_rate':100,'pricing_rule_version':1,'fixture_origin':'saved historical quotation'}
        db.add(BookingInvitation(booking_id=booking.id,invited_crew_id=invitee.id,invited_by_id=owner.id,status='active'))
        stops=[{'id':'pickup','name':'QA gangway','type':'pickup'},{'id':'f1','name':'QA reached facility','type':'facility'},{'id':'f2','name':'QA planned unvisited facility','type':'facility'},{'id':'f3','name':'QA manually added reached stop','type':'waypoint'},{'id':'trip_end','name':'QA return port','type':'port'}]
        link=DriverMagicLink(booking_id=booking.id,token=secrets.token_urlsafe(32),created_by_aggregator_id=booking.provider_id,itinerary_stops=stops,otp_verified_at=booking.trip_started_at,expires_at=datetime.now(timezone.utc)+timedelta(hours=1))
        db.add(link);db.flush()
        for stop_id in ['pickup','f1','f3','trip_end']:
            db.add(DriverMagicLinkReachEvent(magic_link_id=link.id,stop_id=stop_id,stop_name=next(s['name'] for s in stops if s['id']==stop_id),latitude=17.74,longitude=83.35,reached_at=datetime.now(timezone.utc)-timedelta(minutes=1)))
        records=[]
        for profile,order,status in [(owner,'order_qa_unpaid','created'),(invitee,'order_qa_foreign','created'),(owner,'order_qa_old_paid','paid')]:
            row=Payment(crew_id=profile.id,purpose='cab',reference=booking.booking_id,amount=2000,currency='INR',razorpay_order_id=order,status=status,is_mock=0,razorpay_payment_id='pay_qa_historical' if status=='paid' else None,paid_at=datetime.now(timezone.utc)-timedelta(days=1) if status=='paid' else None)
            db.add(row);db.flush();records.append({'id':row.id,'order_id':order,'status':status})
        db.commit()
        return {'booking_id':booking.booking_id,'booking_pk':booking.id,'driver_id':booking.assigned_driver_id,'foreign_driver_id':other_driver.id,'unpaid':records[0],'foreign_payment':records[1],'historical_paid':records[2],'invitee_profile_id':invitee.id,'foreign_profile_id':foreign.id,'reached_stops':['f1','f3'],'unreached_stop':'f2'}

# Capture the genuine structured registration logger at its transport boundary.
# This does not certify production log retention or a durable DB audit table.
import logging
REGISTRATION_AUDIT=[]
class RegistrationSink(logging.Handler):
    def emit(self,record):
        if record.msg in {'aggregator_created actor=%s aggregator=%s user=%s','aggregator_updated actor=%s aggregator=%s fields=%s'}:
            REGISTRATION_AUDIT.append({'event':str(record.msg).split(' actor=')[0],'actor_id':record.args[0],'aggregator_id':record.args[1],'fields':record.args[2] if 'updated' in str(record.msg) else None})
registration.logger.addHandler(RegistrationSink())
registration.logger.setLevel(logging.INFO)

class ProviderSecurity(BaseModel):
    empty_profiles:bool=False
@app.post('/__fixture/batchb/provider-security')
def provider_security(body:ProviderSecurity):
    from app.db.models.aggregator_profile import AggregatorProfile
    from app.db.models.agent_profile import AgentProfile
    from app.db.models.port import Port
    from app.db.models.cab_booking import CabBooking,BookingStatus
    from app.db.models.vessel_call import VesselCall
    REGISTRATION_AUDIT.clear()
    with SessionLocal() as db:
        vz=db.query(Port).filter_by(code='port_visakhapatnam').one();vz.crew_visible=True;vz.is_active=True
        mb=Port(name='Mumbai',code='port_mumbai',is_active=True,crew_visible=True);db.add(mb);db.flush()
        agent3=User(email='agent3@example.com',name='QA agency3 actor',role='agent',hashed_password=get_password_hash(PASSWORD));db.add(agent3);db.flush()
        agency3=AgentProfile(user_id=agent3.id,agency_name='QA agency3',location='Visakhapatnam',assigned_port=vz.code,status='Active',agent_identifier='AG-QA-003');db.add(agency3);db.flush()
        agency1=db.query(AgentProfile).join(User).filter(User.email=='agent@example.com').one()
        agency2=db.query(AgentProfile).join(User).filter(User.email=='otheragent@example.com').one()
        if body.empty_profiles:
            db.query(Driver).delete();db.query(AggregatorProfile).delete();db.commit()
            return {'port_id':vz.id,'mb_port_id':mb.id,'agency_ids':[agency1.id,agency2.id,agency3.id],'profiles_at_start':0}
        provider=db.query(AggregatorProfile).join(User).filter(User.email=='provider@example.com').one()
        foreign=db.query(AggregatorProfile).join(User).filter(User.email=='otherprovider@example.com').one()
        driver=db.query(Driver).filter_by(vehicle_number='FIXTURE').one();driver.email='provider@example.com';driver.hashed_password=get_password_hash('QA-Driver-Only-2027!');driver.is_temp_password=0;driver.status='Available'
        call=db.query(VesselCall).first();owner=db.query(CrewProfile).join(User).filter(User.email=='collision@example.com').one()
        booking=CabBooking(booking_id='QA-B-PROVIDER-OWNED',crew_id=owner.id,port_id=vz.id,port=vz.code,vessel_id=call.vessel_id,vessel_call_id=call.id,agency_id=call.agency_id,context_resolution='CONFIRMED_AGENCY',pickup_address='QA Gangway',pickup_lat=17.69,pickup_lng=83.29,drop_address='QA City',drop_lat=17.74,drop_lng=83.35,vehicle_type='ac',vehicle_name='QA Sedan',estimated_price=2000,distance_km=6,status=BookingStatus.PROVIDER_ACCEPTED,provider_id=provider.id,aggregator_id=provider.id,num_passengers=1)
        db.add(booking);db.commit()
        return {'port_id':vz.id,'mb_port_id':mb.id,'agency_ids':[agency1.id,agency2.id,agency3.id],'provider_id':provider.id,'foreign_provider_id':foreign.id,'driver_id':driver.id,'booking_id':booking.booking_id,'profiles_at_start':2}

@app.get('/__fixture/batchb/provider-contract')
def provider_contract():
    from app.db.models.aggregator_profile import AggregatorProfile
    return {'create_fields':list(registration.AggregatorRegistrationIn.model_fields),'update_fields':list(registration.AggregatorUpdate.model_fields),'profile_columns':list(AggregatorProfile.__table__.columns.keys()),'profile_relationships':list(AggregatorProfile.__mapper__.relationships.keys()),'registration_log_events':REGISTRATION_AUDIT,'audit_capture_scope':'QA logging handler captures genuine field-name-only audit events; production retention not established'}

@app.post('/__fixture/batchb/london')
def london_prerequisite():
    from app.db.models.port import Port
    from app.db.models.port_rule import PortRule
    from app.db.models.agent_profile import AgentProfile
    from app.db.models.aggregator_profile import AggregatorProfile
    with SessionLocal() as db:
        port=Port(name='London',code='port_london',is_active=True,crew_visible=True)
        db.add(port);db.flush()
        db.add(PortRule(port_name=port.code,timezone='Europe/London',opening_time='00:00',closing_time='23:59'))
        agent=db.query(AgentProfile).join(User).filter(User.email=='agent@example.com').one()
        agent.assigned_port=port.code;agent.location=port.name
        provider=db.query(AggregatorProfile).join(User).filter(User.email=='provider@example.com').one()
        provider.operating_port_id=port.id
        db.commit();return {'port_id':port.id,'timezone':'Europe/London'}

class ActiveTrip(BaseModel):
    vessel_id:int
    started_at:datetime
    assigned:bool=False

@app.post('/__fixture/batchb/active-trip')
def active_trip(body:ActiveTrip):
    """Seed a saved quote/state prerequisite; never certify booking submission/start."""
    from app.db.models.cab_booking import CabBooking,BookingStatus
    from app.db.models.driver_magic_link import DriverMagicLink,DriverMagicLinkReachEvent
    from app.db.models.booking_invitation import BookingInvitation
    from app.db.models.crew_assignment import CrewAssignment
    from app.db.models.vessel_call import VesselCall
    from app.db.models.port import Port
    with SessionLocal() as db:
        booking=db.query(CabBooking).filter_by(booking_id='QA-B-REVIEW').one()
        call=db.query(VesselCall).filter_by(vessel_id=body.vessel_id,ended_at=None).one()
        assignment=db.query(CrewAssignment).filter_by(vessel_call_id=call.id,crew_profile_id=booking.crew_id,ended_at=None).one()
        port=db.query(Port).filter_by(id=call.port_id).one()
        link=db.query(DriverMagicLink).filter_by(booking_id=booking.id).one()
        db.query(DriverMagicLinkReachEvent).filter_by(magic_link_id=link.id).delete()
        db.query(BookingInvitation).filter_by(booking_id=booking.id).delete()
        start=body.started_at.astimezone(timezone.utc)
        booking.vessel_id=body.vessel_id;booking.vessel_call_id=call.id;booking.crew_assignment_id=assignment.id
        booking.agency_id=call.agency_id;booking.port_id=port.id;booking.port=port.code
        booking.quote_snapshot={'trip_type':'package_trip','quoted_price':2000,'base_fare':2000,'included_minutes':300,'extra_hour_rate':100,'pricing_rule_version':1,'fixture_origin':'saved quotation prerequisite, not submission evidence'}
        booking.trip_type='package_trip';booking.final_fare=None;booking.final_return_at=None
        booking.final_return_latitude=None;booking.final_return_longitude=None
        booking.trip_completed_at=None;booking.completed_at=None;booking.created_at=start-timedelta(hours=1)
        booking.trip_started_at=None if body.assigned else start;booking.started_at=booking.trip_started_at
        booking.status=BookingStatus.DRIVER_ASSIGNED if body.assigned else BookingStatus.ON_TRIP
        booking.driver_id=booking.assigned_driver_id;booking.num_passengers=2;booking.crew_member_ids=None
        booking.otp='804216';booking.otp_failed_attempts=0;booking.otp_last_attempt_at=None;booking.otp_locked_until=None
        booking.assigned_driver.status='Available' if body.assigned else 'Busy'
        link.otp_verified_at=None if body.assigned else start
        link.expires_at=start+timedelta(hours=18);link.revoked_at=None
        link.itinerary_stops=[{'id':'pickup','name':'QA Gangway','type':'pickup','lat':17.69,'lng':83.29},{'id':'f1','name':'QA Planned Facility','type':'facility','lat':17.74,'lng':83.35},{'id':'trip_end','name':'Trip End (Port)','type':'trip_end','lat':17.69,'lng':83.29}]
        db.commit()
        return {'booking_id':booking.booking_id,'booking_pk':booking.id,'driver_id':booking.assigned_driver_id,'magic_link_id':link.id,'token':link.token,'otp':booking.otp,'started_at':start,'port_id':port.id,'assignment_id':assignment.id,'seed_limit':'Existing saved quotation and assigned/on-trip state only; actual API transitions tested separately'}


def _m0824_provider(db,email,company,provider_type='aggregator',status='Active',port_id=None,driver=None):
    """Create/refresh one synthetic provider with an on-duty matching driver."""
    from app.db.models.aggregator_profile import AggregatorProfile
    user=db.query(User).filter_by(email=email).first()
    if not user:
        user=User(email=email,name=company,role='aggregator',hashed_password=get_password_hash(PASSWORD))
        db.add(user);db.flush()
    profile=db.query(AggregatorProfile).filter_by(user_id=user.id).first()
    if not profile:
        profile=AggregatorProfile(user_id=user.id,company_name=company,provider_type=provider_type,operating_port_id=port_id,status=status)
        db.add(profile);db.flush()
    profile.company_name=company;profile.provider_type=provider_type
    profile.operating_port_id=port_id;profile.status=status
    row=db.query(Driver).filter_by(aggregator_id=profile.id).first()
    if not row:
        row=Driver(aggregator_id=profile.id,name=company+' driver',phone=driver or '5550824000',vehicle_number='QA-M0824-'+str(profile.id),vehicle_type='ac',status='Available')
        db.add(row);db.flush()
    row.vehicle_type='ac';row.status='Available'
    return user,profile,row


@app.post('/__fixture/batchb/eligibility-audience')
def eligibility_audience():
    """Seed one crew-direct pending booking whose first broadcast froze P1+P2 only.

    P3 is initially inactive and P4 has a different provider type; neither was
    in the original audience. The genuine decline, accept, suspension and owner
    guard code paths stay mounted for the test to exercise.
    """
    from app.db.models.port import Port
    from app.db.models.port_rule import PortRule
    from app.db.models.cab_booking import CabBooking,BookingStatus,RideType,VehicleType
    from app.db.models.booking_timeline import BookingTimeline,TimelineEventType
    from app.db.models.vessel import Vessel
    from app.db.models.vessel_call import VesselCall
    with SessionLocal() as db:
        vz=db.query(Port).filter_by(code='port_visakhapatnam').one()
        if not db.query(PortRule).filter(PortRule.port_name.in_([vz.name,vz.code])).first():
            db.add(PortRule(port_name=vz.code,timezone='Asia/Kolkata'));db.flush()
        _,p1,d1=_m0824_provider(db,'provider@example.com','QA M08-24 P1',port_id=vz.id)
        _,p2,d2=_m0824_provider(db,'otherprovider@example.com','QA M08-24 P2',port_id=vz.id,driver='5550824002')
        _,p3,d3=_m0824_provider(db,'qa.m0824.p3@example.com','QA M08-24 P3',status='Inactive',port_id=vz.id,driver='5550824003')
        _,p4,d4=_m0824_provider(db,'qa.m0824.p4@example.com','QA M08-24 P4',provider_type='partnered_driver',port_id=vz.id,driver='5550824004')
        crew_user=db.query(User).filter_by(email='collision@example.com').one()
        crew=db.query(CrewProfile).filter_by(user_id=crew_user.id).one()
        vessel=db.query(Vessel).filter_by(name='Fixture MV').one()
        call=db.query(VesselCall).filter_by(vessel_id=vessel.id,ended_at=None).one()
        now=datetime.now(timezone.utc)
        booking=CabBooking(
            booking_id='QA-M0824-AUDIENCE',crew_id=crew.id,port_id=vz.id,port=vz.code,
            vessel_id=vessel.id,vessel_call_id=call.id,agency_id=call.agency_id,
            context_resolution='assignment',pickup_address='QA M08-24 Gangway',
            pickup_lat=17.69,pickup_lng=83.29,drop_address='QA M08-24 City',
            drop_lat=17.74,drop_lng=83.35,vehicle_type=VehicleType.AC,
            vehicle_name='QA Sedan',estimated_price=2000,distance_km=6,
            ride_type=RideType.GUARANTEED_COORDINATED_RIDE,trip_type='package_trip',
            num_passengers=1,status=BookingStatus.PENDING_PROVIDER_RESPONSE,
            quote_snapshot={'trip_type':'package_trip','quoted_price':2000,'base_fare':2000,'included_minutes':300,'extra_hour_rate':100,'pricing_rule_version':1,'fixture_origin':'frozen broadcast audience prerequisite'},
            created_at=now,
        )
        db.add(booking);db.flush()
        db.add(BookingTimeline(booking_id=booking.id,event_type=TimelineEventType.BOOKING_CREATED.value,actor_id=crew.id,actor_type='crew',event_time=now,event_metadata={'ride_type':RideType.GUARANTEED_COORDINATED_RIDE.value}))
        db.add(BookingTimeline(booking_id=booking.id,event_type=TimelineEventType.PROVIDER_NOTIFIED.value,actor_id=None,actor_type='system',event_time=now,event_metadata={'eligible_provider_count':2,'eligible_provider_ids':[p1.id,p2.id]}))
        db.commit()
        return {
            'booking_id':booking.booking_id,'booking_pk':booking.id,'crew_id':crew.id,
            'crew_user_id':crew_user.id,'port_id':vz.id,
            'p1_id':p1.id,'p2_id':p2.id,'p3_id':p3.id,'p4_id':p4.id,
            'driver_ids':[d1.id,d2.id,d3.id,d4.id],
            'frozen_audience':[p1.id,p2.id],
            'seed_limit':'Booking and first-broadcast audience are synthetic prerequisites; decline, suspension, accept and owner-guard transitions use the mounted genuine handlers',
        }


class UnfinishedGuard(BaseModel):
    crew_id:int
    excluding_id:int|None=None
@app.post('/__fixture/batchb/unfinished-guard')
def unfinished_guard(body:UnfinishedGuard):
    """Run the genuine unfinished-booking guard without creating a booking."""
    from app.services.booking_owner_guard import require_no_unfinished_booking
    with SessionLocal() as db:
        try:
            require_no_unfinished_booking(db,body.crew_id,excluding_id=body.excluding_id)
            blocked=False;detail=None
        except HTTPException as exc:
            blocked=True;detail=exc.detail
    return {'blocked':blocked,'detail':detail,'scope':'genuine booking_owner_guard on a read-only session','fixture_only':True}

class LegacyAuthors(BaseModel):
    count:int
    venue_id:int
@app.post('/__fixture/batchb/legacy-authors')
def legacy_authors(body:LegacyAuthors):
    from app.db.models.venue_review import VenueReview
    from app.db.models.vendors import Vendors
    if body.count not in {1,50}:raise HTTPException(400,'Bound synthetic author counts only')
    with SessionLocal() as db:
        venue=db.query(Vendors).filter_by(id=body.venue_id,name='QA VZ Facility').one()
        db.query(VenueReview).filter_by(venue_id=venue.id,venue_type='restaurant').delete()
        for i in range(body.count):
            email_address='secret-marker@example.com' if i==0 else f'qa.legacy.author{i}@example.com'
            u=User(email=email_address,name=None if i%2==0 else '',role='crew',hashed_password=get_password_hash(PASSWORD));db.add(u);db.flush()
            db.add(VenueReview(venue_type='restaurant',venue_id=venue.id,user_id=u.id,rating=4,review_text='QA retained legacy '+str(i)))
        db.commit();return {'count':body.count,'venue_id':venue.id,'null_or_empty_names':True,'historical_only':True}
from batchb_review_ui_fixture import install as install_review_ui
install_review_ui(app)

# Batch C M11-09 QA composition: exact native production router mount (app.main:1748).
from app.api.v1 import routes_chat_moderation
app.include_router(routes_chat_moderation.router,prefix="/api/v1/superadmin",tags=["chat-moderation"])

# Batch C M09-12: nonsecret persisted trip budget observer, no OTP/token material.
@app.get('/__fixture/batchc/ride-budget/{booking_pk}')
def batchc_ride_budget(booking_pk:int):
    from app.db.models.cab_booking import CabBooking
    with SessionLocal() as db:
        row=db.get(CabBooking,booking_pk)
        if row is None:raise HTTPException(404,'Synthetic booking not found')
        return {'booking_pk':row.id,'failed_count':row.otp_failed_attempts,'last_attempt_at':row.otp_last_attempt_at,'locked_until':row.otp_locked_until,'scope':'read-only nonsecret canonical trip attempt accounting;no code or token returned'}

# Read-only native legacy/confirmed call lifecycle evaluation for X03-01 fixtures.
@app.get('/__fixture/batchc/call-current/{call_id}')
def batchc_call_current(call_id:int):
    from app.db.models.vessel_call import VesselCall
    from app.services.vessel_lifecycle import call_is_current
    with SessionLocal() as db:
        row=db.get(VesselCall,call_id)
        if row is None:raise HTTPException(404,'Synthetic call not found')
        return {'call_id':row.id,'vessel_id':row.vessel_id,'status':row.status,'etd':row.etd,'ended_at':row.ended_at,'is_current':call_is_current(row),'api_utc':datetime.now(timezone.utc),'scope':'read-only native call_is_current,no lifecycle writes'}

class BatchCReminderRun(BaseModel):
    at_utc:datetime
    process_timezone:str='UTC'
    race:bool=False
    target_pass_id:int
@app.post('/__fixture/batchc/reminders/run')
def batchc_reminder_run(body:BatchCReminderRun):
    import subprocess,sys,json,os
    from pathlib import Path
    if body.process_timezone not in {'UTC','America/New_York'} or body.at_utc.utcoffset() is None:
        raise HTTPException(400,'Bound synthetic timezone and aware UTC clock required')
    args=[sys.executable,str(Path(__file__).with_name('batchc_reminder_worker.py')),body.at_utc.isoformat(),body.process_timezone,'race' if body.race else 'single',str(body.target_pass_id)]
    child=subprocess.run(args,env=os.environ.copy(),text=True,capture_output=True,timeout=40)
    if child.returncode:raise HTTPException(500,'Synthetic native reminder worker failed;no application verdict inferred')
    return json.loads(child.stdout.strip().splitlines()[-1])

# M09-11 declared saved lifecycle states, restricted to this synthetic case only.
class BatchCMagicLifecycle(BaseModel):
    booking_pk:int
    action:str
    expires_at:datetime|None=None
@app.post('/__fixture/batchc/magic-lifecycle')
def batchc_magic_lifecycle(body:BatchCMagicLifecycle):
    from app.db.models.cab_booking import CabBooking
    from app.db.models.driver_magic_link import DriverMagicLink
    from app.services.magic_link_service import revoke_magic_link
    with SessionLocal() as db:
        booking=db.get(CabBooking,body.booking_pk)
        if booking is None or booking.booking_id!='QA-C-M09-11':raise HTTPException(400,'Declared isolated lifecycle case only')
        link=db.query(DriverMagicLink).filter_by(booking_id=booking.id).one()
        if body.action=='saved-expiry':
            if body.expires_at is None or body.expires_at.utcoffset() is None:raise HTTPException(400,'Aware saved expiry required')
            link.expires_at=body.expires_at;db.commit()
        elif body.action=='native-revoke':revoke_magic_link(db,booking)
        else:raise HTTPException(400,'Unsupported fixed lifecycle operation')
        return {'saved_expiry':link.expires_at,'revoked':link.revoked_at is not None,'api_utc':datetime.now(timezone.utc),'scope':'Declared lifecycle state or genuine native revoke service;no replacement issuer,credential returned or business route added'}

@app.get('/__fixture/batchc/chat-worker-identity')
def batchc_chat_worker_identity():
    import os
    return {'process_id':os.getpid(),'database':'company_ops_fixture','database_host':'127.0.0.1','database_port':55957,'native_router':'app.api.v1.routes_chat','fixture_reset_on_import':True}

from batchc_storage_fixture import install as install_batchc_storage
install_batchc_storage(app)

from batchc_transfer_fixture import install as install_batchc_transfer
install_batchc_transfer(app)
