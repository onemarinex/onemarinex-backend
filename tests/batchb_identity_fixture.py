"""Declared historical identity controls in the disposable QA database only."""
from datetime import datetime,timezone,timedelta
from pydantic import BaseModel
from fastapi import HTTPException
from app.db.session import SessionLocal,engine
assert engine.url.host=='127.0.0.1' and engine.url.port==55957 and engine.url.database=='company_ops_fixture'
class IdentitySetup(BaseModel):
    assignment_id:int
    mode:str
def install(app):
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
