"""Founder mandate section11: planned incoming crew are not onboard members.
Reuses validated synthetic developer fixture; calls unchanged native handlers.
SQLite proves this predicate failure only, not PostgreSQL race/auth acceptance.
"""
import json,os
from pathlib import Path
from datetime import datetime,timedelta,timezone
from fastapi import HTTPException
from app.api.v1 import routes_agency_transfers as routes
from app.db.models.crew_assignment import CrewAssignment
from app.db.models.agency_transfer import AgencyTransfer,CrewMovementEvent
from test_crew_management_workflows import context

def save(name,data):
 root=Path(os.environ['QA_EVIDENCE_DIR']);root.mkdir(parents=True,exist_ok=True)
 data.update(executed_utc=datetime.now(timezone.utc).isoformat(),backend_pin='3555f0ead190425cd22e9be897d484915ae40286',source='Founder execution mandate section11.3/11.4',scope='Synthetic SQLite native handler invocation; fixture actor, not HTTP authentication/concurrency proof')
 (root/(name+'.json')).write_text(json.dumps(data,indent=2,default=str),encoding='utf-8')

def incoming(db,actor,vessel):
 return routes.prepare_passenger(routes.PrepareIn(vessel_id=vessel.id,crew_name='QA Planned Incoming',passport_number='P7654321',nationality='IN',rank='able_seaman'),db=db,actor=actor)

def test_planned_incoming_cannot_be_formally_signed_off(context):
 db,actor,_,_,vessel,call,_=context;a=incoming(db,actor,vessel);row=db.get(CrewAssignment,a.assignment_id)
 before={'id':row.id,'source':row.source,'signed_on_at':row.signed_on_at,'ended_at':row.ended_at,'vessel_crew_id':row.vessel_crew_id,'events':db.query(CrewMovementEvent).count()}
 status=200;detail=None
 try:result=routes.confirm_movement(row.id,routes.ConfirmIn(action='SIGN_OFF'),db=db,actor=actor)
 except HTTPException as e:status=e.status_code;detail=e.detail
 db.refresh(row);after={'signed_off_at':row.signed_off_at,'ended_at':row.ended_at,'events':db.query(CrewMovementEvent).count()}
 passed=status in (403,409,422) and after['ended_at'] is None and after['events']==before['events']
 save('CM-ELIG-01',{'case_ids':['M04-10'],'expected':'Reject planned-only passenger sign-off; zero membership/movement writes','before':before,'actual_status':status,'detail':detail,'after':after,'passed':passed})
 assert passed,'Planned incoming passenger must not be treated as eligible onboard sign-off'

def test_planned_incoming_cannot_be_transfer_crew(context):
 db,actor,_,provider,vessel,call,_=context;a=incoming(db,actor,vessel);row=db.get(CrewAssignment,a.assignment_id)
 before={'id':row.id,'source':row.source,'signed_on_at':row.signed_on_at,'vessel_crew_id':row.vessel_crew_id,'transfer_count':db.query(AgencyTransfer).count(),'event_count':db.query(CrewMovementEvent).count()}
 body=routes.TransferIn(vessel_call_id=call.id,provider_id=provider.id,assignment_ids=[row.id],passenger_kind='CREW',movement_type='TRANSFER',pickup='QA Port gate',destination='QA Airport',travel_at=datetime.now(timezone.utc)+timedelta(hours=1),client_request_id='qa-planned-transfer-20261217')
 status=201;result=None
 try:result=routes.create(body,db=db,actor=actor)
 except HTTPException as e:status=e.status_code;result={'detail':e.detail}
 after={'transfer_count':db.query(AgencyTransfer).count(),'event_count':db.query(CrewMovementEvent).count()}
 passed=status in (403,409,422) and after['transfer_count']==before['transfer_count']
 save('CM-ELIG-02',{'case_ids':['M04-09'],'expected':'Crew Transfer permits eligible onboard members; reject planned-only incoming passenger without writes','before':before,'request':body.model_dump(mode='json'),'actual_status':status,'actual':result,'after':after,'passed':passed})
 assert passed,'Transport-only Crew Transfer must reject planned incoming non-members'
