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
    if body.match not in {'from email_verifications','from users','from password_resets'}:raise HTTPException(400,'Unsupported auth scheduling boundary')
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
                'resets':[{'id':r.id,'user_id':r.user_id,'expires_at':r.expires_at} for r in db.query(PasswordReset)],
                'credentials':[{'id':r.id,'email':r.email,'original_password_valid':verify_password(PASSWORD,r.hashed_password),'changed_password_valid':verify_password('QA-Changed-Only-2027!',r.hashed_password),'reset_password_valid':verify_password('QA-Reset-Only-2027!',r.hashed_password)} for r in db.query(User).filter(User.email.in_(['collision@example.com','qa.auth.q@example.com']))]}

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
