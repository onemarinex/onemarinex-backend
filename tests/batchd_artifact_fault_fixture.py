"""QA-only artifact fault boundaries; native scope, serializers and audits remain."""
import copy,functools
from contextvars import ContextVar
from fastapi import HTTPException,Request
from pydantic import BaseModel
from typing import Literal
from sqlalchemy import event
from sqlalchemy.orm import Session
from app.db.session import SessionLocal,engine
from app.api.v1 import routes_company_reports as reports,routes_company_disclosure as disclosure
from app.db.models.company_disclosure import CompanyManagementReport
from app.db.models.crew_sos import CrewSosNote
from app.db.models.cab_booking import CabBooking
from app.db.models.vessel_call import VesselCall
assert engine.url.host=='127.0.0.1' and engine.url.port==55957 and engine.url.database=='company_ops_fixture'
STATE={'mode':None,'commits':0,'events':[]};CONTEXT=ContextVar('qa_artifact_request',default={})
def fail(mode):
    if STATE['mode']!=mode:return
    STATE['mode']=None;STATE['events'].append({'boundary':mode,'commits_before_fault':STATE['commits'],**CONTEXT.get()});raise RuntimeError('QA controlled artifact boundary failure')
@event.listens_for(Session,'after_commit')
def observe_commit(session):
    if STATE['mode']:STATE['commits']+=1
native_pdf=reports.render_report;native_disclosure=disclosure.render;native_writer=reports.csv.writer
@functools.wraps(native_pdf)
def report_pdf(*a,**kw):fail('report-pdf');return native_pdf(*a,**kw)
@functools.wraps(native_disclosure)
def disclosure_pdf(*a,**kw):fail('disclosure-pdf');return native_disclosure(*a,**kw)
class Writer:
    def __init__(self,writer):self.writer=writer
    def writerow(self,*a,**kw):return self.writer.writerow(*a,**kw)
    def writerows(self,*a,**kw):fail('report-csv-writerows');return self.writer.writerows(*a,**kw)
    def __getattr__(self,name):return getattr(self.writer,name)
def csv_writer(*a,**kw):fail('report-csv-constructor');return Writer(native_writer(*a,**kw))
reports.render_report=report_pdf;disclosure.render=disclosure_pdf;reports.csv.writer=csv_writer
@event.listens_for(Session,'before_commit')
def commit_boundary(session):
    mode=STATE['mode'];path=CONTEXT.get().get('path','')
    matched=(mode=='company-invite-commit' and path=='/api/v1/shipping-company/invitations') or (mode=='company-onboarding-commit' and path.startswith('/api/v1/superadmin/company-onboarding/') and path.endswith('/complete'))
    if matched:
        session.flush()
        fail(mode)

class Fault(BaseModel):mode:Literal['report-pdf','report-csv-constructor','report-csv-writerows','disclosure-pdf','company-invite-commit','company-onboarding-commit','off']
class Edit(BaseModel):
    action:Literal['note-correct','ride-correct','backdated-ride','report-corrupt','formula-call-name','correct-call-name']
    id:int
def install(app):
    @app.middleware('http')
    async def artifact_request_context(request:Request,call_next):
        token=CONTEXT.set({'path':request.url.path,'correlation_id':request.headers.get('x-qa-correlation-id')})
        try:return await call_next(request)
        finally:CONTEXT.reset(token)
    @app.post('/__fixture/batchd/artifact-fault')
    def arm(body:Fault):
        STATE.update(mode=None if body.mode=='off' else body.mode,commits=0,events=[]);return {'armed':body.mode,'native_scope_checks_unchanged':True}
    @app.get('/__fixture/batchd/artifact-fault')
    def observe():return STATE
    @app.post('/__fixture/batchd/reviewed-artifact-edit')
    def edit(body:Edit):
        with SessionLocal() as db:
            from app.db.models.shipping_company import ShippingCompany
            if db.get(ShippingCompany,801) is None:raise HTTPException(400,'Approved D disposable clone required')
            if body.action=='note-correct':
                row=db.get(CrewSosNote,body.id)
                if row is None or row.note!='QA ORIGINAL':raise HTTPException(400,'Exact synthetic note required')
                row.note='QA CORRECTED'
            elif body.action in ('ride-correct','backdated-ride'):
                row=db.get(CabBooking,body.id)
                if row is None or not row.booking_id.startswith('QA-'):raise HTTPException(400,'Exact synthetic ride required')
                if body.action=='ride-correct':row.drop_address='QA CORRECTED DESTINATION'
                else:
                    values={c.name:getattr(row,c.name) for c in CabBooking.__table__.columns if c.name not in ('id','booking_id','client_idempotency_key')}
                    row=CabBooking(**values,booking_id='QA-D-BACKDATED-R3',client_idempotency_key=None);row.pickup_address='QA BACKDATED PICKUP';row.drop_address='QA BACKDATED DESTINATION';db.add(row);db.flush()
            elif body.action=='report-corrupt':
                row=db.get(CompanyManagementReport,body.id)
                if row is None or row.company_id!=801:raise HTTPException(400,'Own synthetic report required')
                row.payload={**copy.deepcopy(row.payload),'qa_corruption_marker':'QA isolated digest mismatch'}
            else:
                row=db.get(VesselCall,body.id)
                if row is None:raise HTTPException(400,'Synthetic call required')
                row.vessel_name='=1+1 QA SOURCE' if body.action=='formula-call-name' else 'QA Corrected Source'
            db.commit();return {'fixture_only':True,'action':body.action,'id':row.id,'separate_committed_transaction':True,'business_workflow_claim':False}
