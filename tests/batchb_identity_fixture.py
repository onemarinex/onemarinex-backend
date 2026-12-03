"""Declared historical identity controls in the disposable QA database only."""
from datetime import datetime,timezone,timedelta
from pydantic import BaseModel
from fastapi import HTTPException
from app.db.session import SessionLocal,engine
import logging
assert engine.url.host=='127.0.0.1' and engine.url.port==55957 and engine.url.database=='company_ops_fixture'
class IdentitySetup(BaseModel):
    assignment_id:int
    mode:str
PROFILE_LOGS=[]
class ProfileObserver(logging.Handler):
    def emit(self,record):
        if record.name.startswith('app.'):
            PROFILE_LOGS.append({'logger':record.name,'level':record.levelname,'event':getattr(record,'event',None),'actor_id':getattr(record,'actor_id',None),'profile_id':getattr(record,'profile_id',None),'field_names':sorted(k for k in record.__dict__ if k not in logging.makeLogRecord({}).__dict__)})
logging.getLogger().addHandler(ProfileObserver())
def install(app):
    @app.get('/__fixture/batchb/reset-attempt-contract')
    def reset_contract():
        from app.services import attempt_limits
        from app.db.models.password_reset import PasswordReset
        from app.core.config import Settings
        import re
        fields=list(PasswordReset.__table__.columns.keys());configuration=[name for name in vars(Settings) if re.search(r'reset.*(attempt|limit|guess)|(attempt|limit|guess).*reset',name,re.I)]
        return {'runtime_L':attempt_limits.MAX_FAILED_ATTEMPTS,'policy_origin':'Native shared AUTH attempt-limit constant;QA does not alter it or approve a production value','reset_fields':fields,'challenge_attempt_fields':[name for name in fields if re.search(r'attempt|failure|budget|remaining',name,re.I)],'reset_limit_configuration_fields':configuration,'scope':'Names andnative scalar only;no challenges,codes,credentials or settings values exposed'}
    @app.post('/__fixture/batchb/arm-thread-diagnostic')
    def arm_threads():
        import faulthandler
        faulthandler.dump_traceback_later(15,repeat=False)
        return {'armed':True,'delay_seconds':15,'scope':'One timed function/line stack dump to captured stderr;no locals,parameters or application behavior changed'}
    @app.get('/__fixture/batchb/db-wait-observer')
    async def db_wait_observer():
        import psycopg2,re,sys,traceback,os
        with psycopg2.connect(host=engine.url.host,port=engine.url.port,dbname=engine.url.database,user=engine.url.username,password=engine.url.password,connect_timeout=5) as conn:
            with conn.cursor() as cursor:
                cursor.execute("SELECT pid,state,wait_event_type,wait_event,pg_blocking_pids(pid),query FROM pg_stat_activity WHERE datname=current_database() AND pid<>pg_backend_pid() ORDER BY pid")
                sessions=[]
                for pid,state,wt,we,blockers,query in cursor.fetchall():
                    tables=re.findall(r'(?:from|update|into|join)\s+([a-z_][a-z_0-9]*)',query.lower())
                    sessions.append({'pid':pid,'state':state,'wait_type':wt,'wait_event':we,'blockers':blockers,'statement_kind':query.strip().split(' ',1)[0].upper(),'table_names':tables})
        stacks=[{'thread':tid,'frames':[{'file':os.path.basename(f.filename),'function':f.name,'line':f.lineno} for f in traceback.extract_stack(frame)[-12:]]} for tid,frame in sys._current_frames().items()]
        return {'pool_status':engine.pool.status(),'sessions':sessions,'threads':stacks,'scope':'Read-only isolated DB wait/thread diagnostics;no SQL parameters,request values,credentials or locals exposed'}
    from app.api.v1 import routes_restaurants
    if not any(getattr(r,'path',None)=='/api/v1/restaurants/' for r in app.routes):
        app.include_router(routes_restaurants.router,prefix='/api/v1/restaurants')
    # Match pinned app/main.py route composition;native handlers/dependencies intact.
    from app.api.v1 import routes_facilities,routes_hotels,routes_sightseeing
    for router,prefix in [(routes_facilities.router,'/api/v1/facilities'),(routes_hotels.router,'/api/v1/hotels'),(routes_sightseeing.router,'/api/v1/sightseeing')]:
        if not any(getattr(r,'path','').startswith(prefix+'/') for r in app.routes):
            app.include_router(router,prefix=prefix)
    @app.get('/__fixture/batchb/profile-audit-observer')
    def profile_audit():
        return {'records':PROFILE_LOGS,'scope':'Existing Python application logging only;payload values not captured. Compare full database snapshots separately.'}
    @app.post('/__fixture/batchb/identity-history')
    def identity_history(body:IdentitySetup):
        from app.db.models.crew_assignment import CrewAssignment
        from app.db.models.crew_profile import CrewProfile
        from app.db.models.user import User
        from app.services.assignment_ref import issue_assignment_ref
        with SessionLocal() as db:
            a=db.get(CrewAssignment,body.assignment_id)
            if not a or not a.crew_profile_id:raise HTTPException(400,'Real exact assignment required')
            p=db.get(CrewProfile,a.crew_profile_id)
            if body.mode=='profile':
                from app.services.auth import get_password_hash
                q=db.query(CrewProfile).join(User).filter(User.email=='qa.auth.q@example.com').one();q.nationality='PH';q.passport_number='QA772211'
                u=User(name='QA Profile Conflict R',email='qa.profile.r.marker@example.com',role='crew',hashed_password=get_password_hash('fixture-only-secret'));db.add(u);db.flush();r=CrewProfile(user_id=u.id,full_name=u.name,rank='AB',nationality='IN',passport_number='QA773311');db.add(r);db.commit();PROFILE_LOGS.clear();return {'q_id':q.id,'r_id':r.id,'profile_id':p.id,'current_ref':a.public_ref,'q_marker':'qa.auth.q@example.com','r_marker':u.email,'fixture_only':True}
            if body.mode=='null':
                p.hpid=None;a.hpid=None;db.commit();return {'mode':'null','fixture_only':True}
            if body.mode!='historical':raise HTTPException(400,'Bound mode required')
            marker='HP-QA-RESTRICTED-LEGACY-M0508';p.hpid=marker;a.hpid=marker
            q=db.query(CrewProfile).join(User).filter(User.email=='qa.auth.q@example.com').one()
            now=datetime.now(timezone.utc)
            old=CrewAssignment(vessel_call_id=a.vessel_call_id,crew_profile_id=p.id,crew_name=p.full_name,rank=p.rank,nationality=p.nationality,passport_number=p.passport_number,hpid=marker,public_ref=issue_assignment_ref(db),started_at=now-timedelta(days=5),ended_at=now-timedelta(days=4),signed_off_at=now-timedelta(days=4))
            foreign=CrewAssignment(vessel_call_id=a.vessel_call_id,crew_profile_id=q.id,crew_name=q.full_name,rank=q.rank,nationality=q.nationality,passport_number=q.passport_number,public_ref=issue_assignment_ref(db),started_at=now-timedelta(days=3),ended_at=now-timedelta(days=2),signed_off_at=now-timedelta(days=2))
            db.add_all([old,foreign]);db.commit()
            return {'current_id':a.id,'current_ref':a.public_ref,'historical_id':old.id,'historical_ref':old.public_ref,'foreign_id':foreign.id,'foreign_ref':foreign.public_ref,'marker':marker,'fixture_only':True,'scope':'Declared retained historical references;not issuance or rejoin evidence'}
