"""Execute native no-write planning only. Apply/recovery is deliberately not invoked."""
import importlib.util,json,os,hashlib
from pathlib import Path
from datetime import datetime,timezone
from types import SimpleNamespace
from sqlalchemy import event,text
from test_port_registry_rollout import context as port_context,manifest
from test_crew_management_workflows import context as crew_context
from app.api.v1 import routes_agency_transfers as routes
from app.db.models.crew_assignment import CrewAssignment
from app.db.models.user import User

def module(name,file):
 spec=importlib.util.spec_from_file_location(name,Path(__file__).parents[1]/'scripts'/file);m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m);return m
def state(db,tables):
 return {t:[dict(x) for x in db.execute(text('SELECT * FROM '+t+' ORDER BY 1')).mappings()] for t in tables}
def record(id,data):
 p=Path(os.environ['QA_EVIDENCE_DIR']);p.mkdir(parents=True,exist_ok=True)
 data.update(case_id=id,backend_pin='3555f0ead190425cd22e9be897d484915ae40286',executed_utc=datetime.now(timezone.utc).isoformat(),scope='Native read-only planner on own synthetic SQLite; apply/migration/recovery not executed; no PostgreSQL acceptance inference')
 (p/(id+'-preview.json')).write_text(json.dumps(data,indent=2,default=str),encoding='utf-8')

def test_PM_T12_native_preview_zero_writes():
 m=module('qa_native_rollout','rollout_port_registry.py');gen=port_context.__wrapped__(SimpleNamespace(param='sqlite'));db,actor,ports,agency,call,report=next(gen)
 try:
  tables=['ports','port_rules','port_geography','vessel_calls','agent_profiles','report_snapshots','company_audit_events'];before=state(db,tables);writes=[]
  def sql(conn,cursor,statement,*args):
   if statement.lstrip().split()[0].upper() in ['INSERT','UPDATE','DELETE','ALTER','CREATE','DROP']:writes.append(statement)
  event.listen(db.get_bind(),'before_cursor_execute',sql)
  first=m.verified_rollout(db,manifest(db,ports),actor_user_id=actor.id,apply=False)
  second=m.verified_rollout(db,manifest(db,ports),actor_user_id=actor.id,apply=False)
  after=state(db,tables);passed=first==second and before==after and not writes
  record('PM-T12',{'passed':passed,'preview':first,'repeat_equal':first==second,'before':before,'after':after,'sql_writes':writes,'outstanding':['Apply twice in approved isolated PostgreSQL staging with reviewed manifest and named recovery operator; compare discovery, stable IDs/history/report hashes.'],'recovery_attempts':['Located and inspected native reviewed manifest adapter.','Executed two native previews on reusable synthetic fixture, instrumenting all SQL writes.'],'product_defect_demonstrated':False,'missing_prerequisite':'Named migration/recovery technical operator and approved isolated staging/recovery plan; no grant supplied.'})
  assert passed
 finally:gen.close()

def test_HP_T15_native_preview_exact_subset_zero_writes():
 m=module('qa_native_backfill','backfill_assignment_public_ref.py');gen=crew_context.__wrapped__();db,actor,_,_,vessel,call,_=next(gen)
 try:
  prepared=routes.prepare_passenger(routes.PrepareIn(vessel_id=vessel.id,crew_name='Verified QA Legacy',passport_number='P7654321',nationality='IN',rank='able_seaman'),db=db,actor=actor)
  row=db.get(CrewAssignment,prepared.assignment_id);row.public_ref=None
  excluded=CrewAssignment(vessel_call_id=call.id,crew_name='QA ambiguous legacy',source='MANIFEST',passport_number=None,nationality=None)
  admin=User(email='admin-preview@fixture.invalid',role='superadmin',hashed_password='x');db.add_all([excluded,admin]);db.commit()
  tables=['crew_assignments','crew_movement_events','vessel_calls','company_audit_events'];before=state(db,tables);writes=[]
  def sql(conn,cursor,statement,*args):
   if statement.lstrip().split()[0].upper() in ['INSERT','UPDATE','DELETE','ALTER','CREATE','DROP']:writes.append(statement)
  event.listen(db.get_bind(),'before_cursor_execute',sql)
  kw=dict(actor_user_id=admin.id,evidence_reference='QA reviewed exact subset',reason='Synthetic legacy identity reviewed for preview only',apply=False)
  first=m.verified_subset(db,[row.id],**kw);second=m.verified_subset(db,[row.id],**kw);after=state(db,tables)
  passed=first==[row.id] and second==first and before==after and not writes
  record('HP-T15',{'passed':passed,'explicit_subset':[row.id],'excluded_ambiguous_id':excluded.id,'preview':first,'before':before,'after':after,'sql_writes':writes,'outstanding':['Reviewed exact-subset application, idempotent rerun, retained historical booking/report hashes and new-assignment compatibility in approved isolated staging with designated technical recovery owner.'],'recovery_attempts':['Rejected obsolete endpoint-only absence inference: native CLI verified_subset now exists.','Invoked native apply=False twice with explicit IDs, attributed actor/evidence, and SQL-write instrumentation.'],'product_defect_demonstrated':False,'missing_prerequisite':'Named migration/recovery operator and approved isolated staging/recovery authorization, not supplied.'})
  assert passed
 finally:gen.close()
