"""Native full-app boot/admission probe. Run only in guarded disposable PG clone."""
import datetime,json,os,sys,threading,concurrent.futures,hashlib
from sqlalchemy import text,inspect
from app.db.session import engine,SessionLocal
assert engine.url.host=='127.0.0.1' and engine.url.port==55957 and engine.url.database.startswith('qa_d_guard_')
from app.db.fleet_schema import fleet_guards_ready,ensure_fleet_schema
from fastapi.testclient import TestClient
result={'mode':sys.argv[1],'native_application':'app.main:app','booted':False}

def catalog():
 with engine.connect() as c:
  return {'ready':fleet_guards_ready(c),'constraints':[dict(x) for x in c.execute(text("SELECT conname,pg_get_constraintdef(oid) AS definition,convalidated FROM pg_constraint WHERE conrelid='vessel_role_claims'::regclass AND contype='x' ORDER BY conname")).mappings()],'triggers':[dict(x) for x in c.execute(text("SELECT tgname,pg_get_triggerdef(oid) AS definition,tgenabled FROM pg_trigger WHERE tgrelid='vessel_role_claims'::regclass AND NOT tgisinternal ORDER BY tgname")).mappings()]}
def snapshot():
 with engine.connect() as c:
  out={};available=set(inspect(c).get_table_names())
  for table in ['ports','shipping_companies','vessels','vessel_calls','crew_assignments','vessel_role_claims','company_management_reports','company_audit_events','company_fleet_imports']:
   if table not in available:continue
   rows=c.execute(text('SELECT row_to_json(t) FROM '+table+' t ORDER BY id')).scalars().all();out[table]={'count':len(rows),'sha256':hashlib.sha256(json.dumps(rows,sort_keys=True,default=str).encode()).hexdigest()}
  return out
try:
 result['row_inventory_before']=snapshot()
 from app.main import app
 with TestClient(app) as client:
  result['row_inventory_after_boot']=snapshot()
  result.update(booted=True,health={'status':client.get('/health').status_code,'body':client.get('/health').json()},catalog=catalog())
  if sys.argv[1]=='registry-tail':
   login=client.post('/api/v1/auth/login',json={'email':'admin@example.com','password':'fixture-only-secret'});assert login.status_code==200,('own login',login.status_code)
   headers={'Authorization':'Bearer '+login.json()['access_token']};path='/api/v1/shipping-company/fleet/registry-entries'
   def entry():
    page=client.get(path,headers=headers);assert page.status_code==200;return next(x for x in page.json()['items'] if x['imo_number']=='1234567')
   def edit():
    e=entry();body={k:e[k] for k in ['revision','owner','commercial_manager','ism_manager','owner_start_date','owner_end_date','commercial_manager_start_date','commercial_manager_end_date','ism_manager_start_date','ism_manager_end_date']};body.update(action='UPDATE',change_kind='CORRECTION',reason='QA source-bound registry guard control');return client.patch(path+'/'+str(e['id']),json=body,headers=headers)
   positive=edit();assert positive.status_code==200,('valid native registry positive',positive.status_code,positive.text[:200]);result['registry_positive_before']=positive.status_code
   variants=[('missing-vessel','ALTER TABLE vessel_role_claims DROP CONSTRAINT uq_vessel_role_claims_accepted_no_overlap'),('missing-identity','ALTER TABLE vessel_role_claims DROP CONSTRAINT uq_fleet_identity_role_period'),('missing-trigger','DROP TRIGGER company_fleet_identity_guard ON vessel_role_claims'),('disabled-trigger','ALTER TABLE vessel_role_claims DISABLE TRIGGER company_fleet_identity_guard')];result['registry_variants']=[]
   for name,ddl in variants:
    before=snapshot()
    with engine.begin() as c:c.execute(text(ddl))
    broken=catalog();denied=edit();after=snapshot();result['registry_variants'].append({'variant':name,'native_ready':broken['ready'],'registry_edit_status':denied.status_code,'detail':denied.json(),'all_source_rows_unchanged':before==after})
    with engine.begin() as c:
     if name=='disabled-trigger':c.execute(text('ALTER TABLE vessel_role_claims ENABLE TRIGGER company_fleet_identity_guard'))
     ensure_fleet_schema(c)
   result.update(registry_positive_after=edit().status_code,catalog_after=catalog(),source_binding='Actual PATCH fleet/registry-entries route invokes native company_fleet_registry.apply_edit/require_fleet_constraint. Legacy period-group request route is distinct and was excluded.')
  if sys.argv[1]=='guards':
   calls=[];tokens={}
   def req(method,path,data=None,actor=None,files=None):
    r=client.request(method,path,json=data if files is None else None,files=files,headers={'Authorization':'Bearer '+tokens[actor]} if actor else {});calls.append({'method':method,'path':path,'status':r.status_code});return r
   for actor in ['admin','superadmin','cb']:
    r=req('POST','/api/v1/auth/login',{'email':actor+'@example.com','password':'fixture-only-secret'});assert r.status_code==200,('own login',actor,r.status_code);tokens[actor]=r.json()['access_token']
   decl={'imo_number':'1234567','vessel_name':'QA Vessel','owner':False,'commercial_manager':True,'ism_manager':False,'start_date':'2026-06-01T00:00:00Z','end_date':'2026-07-01T00:00:00Z'}
   entry=req('POST','/api/v1/shipping-company/fleet/entries',decl,'admin');assert entry.status_code==201,('valid declaration',entry.status_code);entry=entry.json()
   pending=req('POST','/api/v1/shipping-company/fleet/claims',{'vessel_id':entry['vessel_id'],'imo_number':'1234567','role':'REGISTERED_OWNER','effective_start':'2026-06-01T00:00:00Z','effective_end':'2026-07-01T00:00:00Z'},'admin');assert pending.status_code==201,('pending',pending.status_code);pending_id=pending.json()['id'];assert req('POST','/api/v1/superadmin/company-claims/'+str(pending_id)+'/review',{},'superadmin').status_code==200
   csv=b'IMO Number,Vessel Name,Owner,Commercial Manager,ISM Manager,Start Date,End Date\n1234567,QA Vessel,true,false,false,2026-07-01,2026-08-01\n';upload=req('POST','/api/v1/shipping-company/fleet/imports',actor='admin',files={'file':('QA-guard.csv',csv,'text/csv')});assert upload.status_code==201,('import',upload.status_code);draft=upload.json();assert req('POST','/api/v1/shipping-company/fleet/imports/'+str(draft['id'])+'/preview',{'mapping':draft['mapping']},'admin').status_code==200
   evidence={'reason':'QA guarded native clone approval','evidence_type':'QA authority','evidence_reference':'QA-D-PG-CLONE'}
   variants=[('missing-vessel',"ALTER TABLE vessel_role_claims DROP CONSTRAINT uq_vessel_role_claims_accepted_no_overlap"),('missing-identity',"ALTER TABLE vessel_role_claims DROP CONSTRAINT uq_fleet_identity_role_period"),('missing-trigger',"DROP TRIGGER company_fleet_identity_guard ON vessel_role_claims"),('disabled-trigger',"ALTER TABLE vessel_role_claims DISABLE TRIGGER company_fleet_identity_guard")];results=[]
   for name,ddl in variants:
    before=snapshot()
    with engine.begin() as c:c.execute(text(ddl))
    broken=catalog();edit={'action':'TYPO','revision':entry['revision'],'effective_date':'2026-06-01T00:00:00Z','end_date':'2026-07-01T00:00:00Z','reason':'QA valid corrected period with missing source guard'}
    responses=[req('POST','/api/v1/shipping-company/fleet/entries',decl,'admin'),req('POST','/api/v1/shipping-company/fleet/imports/'+str(draft['id'])+'/confirm',actor='admin'),req('POST','/api/v1/shipping-company/fleet/entries/'+str(entry['id'])+'/change',edit,'admin'),req('POST','/api/v1/superadmin/company-claims/'+str(pending_id)+'/approve',evidence,'superadmin')]
    after=snapshot();results.append({'variant':name,'native_ready':broken['ready'],'catalog':broken,'admission_statuses':[r.status_code for r in responses],'all_source_rows_unchanged':before==after,'health_after_runtime_fault':{'status':client.get('/health').status_code,'body':client.get('/health').json()}})
    with engine.begin() as c:
     if name=='disabled-trigger':c.execute(text('ALTER TABLE vessel_role_claims ENABLE TRIGGER company_fleet_identity_guard'))
     ensure_fleet_schema(c)
    assert catalog()['ready'],('restore',name)
   result['variants']=results
   barrier=threading.Barrier(2)
   def insert(co):
    with engine.connect() as c:
     tx=c.begin();pid=c.execute(text('select pg_backend_pid()')).scalar();c.execute(text("SET LOCAL statement_timeout='8s'"));barrier.wait(timeout=10)
     try:
      key=c.execute(text("INSERT INTO vessel_role_claims (company_id,vessel_id,imo_number,role,effective_start,effective_end,status) VALUES (:co,:v,'1234567','REGISTERED_OWNER','2026-09-01T00:00:00Z','2026-10-01T00:00:00Z','APPROVED') RETURNING id"),{'co':co,'v':entry['vessel_id']}).scalar();tx.commit();return {'company':co,'pid':pid,'committed':True,'id':key}
     except Exception as e:tx.rollback();return {'company':co,'pid':pid,'committed':False,'sqlstate':getattr(getattr(e,'orig',None),'pgcode',None),'exception_type':type(e).__name__}
   with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:direct=list(pool.map(insert,[801,802]))
   result['direct_exclusion_race']=direct
   winners=[x for x in direct if x['committed']]
   if len(winners)==1:
    actor='cb' if winners[0]['company']==801 else 'admin';adj=req('POST','/api/v1/shipping-company/fleet/claims',{'vessel_id':entry['vessel_id'],'imo_number':'1234567','role':'REGISTERED_OWNER','effective_start':'2026-10-01T00:00:00Z','effective_end':'2026-11-01T00:00:00Z'},actor);assert adj.status_code==201,('adjacent',adj.status_code);aid=adj.json()['id'];req('POST','/api/v1/superadmin/company-claims/'+str(aid)+'/review',{},'superadmin');approval=req('POST','/api/v1/superadmin/company-claims/'+str(aid)+'/approve',evidence,'superadmin');result['adjacent_native_approval']=approval.status_code
   result.update(catalog_after=catalog(),native_requests=calls)
except Exception as error:
 result.update(exception_type=type(error).__name__,exception_summary=str(error)[:1000],lock_timeout='lock timeout' in str(error).lower())
finally:
 engine.dispose();print('QA_NATIVE_BOOT_RESULT:'+json.dumps(result,default=str),flush=True)
