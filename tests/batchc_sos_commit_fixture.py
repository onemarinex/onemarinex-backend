"""One-shot QA rollback after native SOS objects flush,before native commit.

Existing fixed recording transports and all native business handlers are unchanged.
"""
from contextvars import ContextVar
from pydantic import BaseModel,Field
from fastapi import HTTPException
from sqlalchemy import event
from sqlalchemy.orm import Session
from app.db.session import engine,SessionLocal
assert engine.url.host=='127.0.0.1' and engine.url.port==55957 and engine.url.database=='company_ops_fixture'
TRIGGER=ContextVar('qa_batchc_own_sos_trigger',default=False);STATE={'armed':False,'fired':False,'valid':False,'flushed':{}}
class Arm(BaseModel):booking_pk:int=Field(gt=0)
def install(app):
    @app.middleware('http')
    async def own_trigger(request,call_next):
        token=TRIGGER.set(request.url.path=='/api/v1/crew/trigger-sos' and request.method=='POST')
        try:return await call_next(request)
        finally:TRIGGER.reset(token)
    @event.listens_for(Session,'before_commit')
    def fault(session):
        if not TRIGGER.get() or not STATE['armed']:return
        STATE['armed']=False;session.flush()
        from app.db.models.crew_sos import CrewSos,CrewSosTimelineEvent
        from app.db.models.notification import Notification
        from app.db.models.sos_delivery import SosDelivery
        case=session.query(CrewSos).filter_by(cab_booking_id=STATE['booking_pk']).one_or_none()
        counts={'case':int(case is not None),'timeline':session.query(CrewSosTimelineEvent).filter_by(sos_id=case.id).count() if case else 0,'feed':session.query(Notification).filter_by(sos_id=case.id).count() if case else 0,'intents':session.query(SosDelivery).filter_by(sos_id=case.id).count() if case else 0}
        STATE.update(fired=True,flushed=counts,valid=counts['case']==1 and counts['timeline']==1 and counts['feed']==1 and counts['intents']>0)
        raise RuntimeError('QA after original SOS/timeline/feed/intents flush before commit;transaction must rollback')
    @app.post('/__fixture/batchc/sos-commit-fault')
    def arm(body:Arm):
        from app.db.models.cab_booking import CabBooking
        from app.db.models.crew_sos import CrewSos
        with SessionLocal() as db:
            b=db.get(CabBooking,body.booking_pk)
            if b is None or getattr(b.status,'value',b.status)!='on_trip' or db.query(CrewSos).count():raise HTTPException(400,'Original active owned fixture and no existing SOS required')
        STATE.clear();STATE.update(booking_pk=body.booking_pk,armed=True,fired=False,valid=False,flushed={});return dict(STATE)
    @app.get('/__fixture/batchc/sos-commit-fault')
    def status():return dict(STATE)
