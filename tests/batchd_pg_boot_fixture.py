"""QA-only disposable clone executor; never imports app under another database."""
import hashlib,json,os,re,socket,subprocess,sys,tempfile,uuid
from pathlib import Path
from fastapi import HTTPException
from sqlalchemy import create_engine,text
from app.db.session import engine
assert engine.url.host=='127.0.0.1' and engine.url.port==55957 and engine.url.database=='company_ops_fixture'

def execute():
 if os.name!='posix' or {name for _,name in socket.if_nameindex()}!={'lo'}:raise HTTPException(400,'Isolated Linux loopback-only runner required')
 name='qa_d_guard_'+uuid.uuid4().hex[:12];assert re.fullmatch(r'qa_d_guard_[0-9a-f]{12}',name)
 root=Path(__file__).resolve().parents[1];pg=Path('/usr/lib/postgresql/16/bin');assert (pg/'pg_dump').is_file();created=False;clone=None;result={'execution_kind':'full native ASGI lifecycle in disposable cloned PG','clone_name':name,'source_database_mutated':False,'commands':[],'boots':[]}
 child_env={k:os.environ[k] for k in ['PATH','HOME','LD_PRELOAD','FAKETIME_TIMESTAMP_FILE','FAKETIME_NO_CACHE','FAKETIME_DONT_FAKE_MONOTONIC'] if k in os.environ};child_env.update(PYTHONPATH=str(root),DATABASE_URL=engine.url.set(database=name).render_as_string(hide_password=False),WHATSAPP_ENABLED='false',SMTP_HOST='',MANIFEST_PDF_PROCESSOR='off',APP_PUBLIC_BASE_URL='http://127.0.0.1:15173',PYTHONDONTWRITEBYTECODE='1')
 def command(args,env=None):
  r=subprocess.run([str(x) for x in args],capture_output=True,env=env or child_env,timeout=60);result['commands'].append({'command':str(args[0]),'returncode':r.returncode,'stderr_sha256':hashlib.sha256(r.stderr).hexdigest()});assert r.returncode==0,('clone utility',r.returncode);return r
 def admin(sql,params=None):
  with engine.connect().execution_options(isolation_level='AUTOCOMMIT') as c:return c.execute(text(sql),params or {})
 try:
  with tempfile.TemporaryDirectory(prefix='qa-d-pg-boot-') as temp:
   folder=Path(temp);dump=folder/'fixture.dump';command([pg/'pg_dump','--host','127.0.0.1','--port','55957','--username',engine.url.username,'--format','custom','--no-owner','--no-acl','--file',dump,'company_ops_fixture'])
   admin('CREATE DATABASE "'+name+'" TEMPLATE template0');created=True;command([pg/'pg_restore','--host','127.0.0.1','--port','55957','--username',engine.url.username,'--no-owner','--no-acl','--dbname',name,dump]);clone=create_engine(engine.url.set(database=name),pool_pre_ping=True)
   def boot(mode):
    r=subprocess.run([sys.executable,str(root/'tests/batchd_native_boot_probe.py'),mode],cwd=folder,env=child_env,capture_output=True,timeout=90);stdout=r.stdout.decode(errors='replace');marker=next((line.split('QA_NATIVE_BOOT_RESULT:',1)[1] for line in stdout.splitlines() if line.startswith('QA_NATIVE_BOOT_RESULT:')),None);item=json.loads(marker) if marker else {'missing_result':True,'returncode':r.returncode};item['log_sha256']=hashlib.sha256(r.stdout+r.stderr).hexdigest();item['lock_timeout_logged']='lock timeout' in (stdout+r.stderr.decode(errors='replace')).lower();result['boots'].append(item);return item
   baseline=boot('baseline')
   if not baseline.get('booted'):result['prerequisite']='Full native baseline unavailable; inspect exception_type/summary, no destructive clone fault executed';return result
   with clone.begin() as c:c.execute(text('ALTER TABLE vessel_role_claims DROP CONSTRAINT uq_vessel_role_claims_accepted_no_overlap'));c.execute(text('DROP TABLE IF EXISTS alembic_version'))
   with clone.connect() as lock:
    tx=lock.begin();lock.execute(text('LOCK TABLE vessel_role_claims IN ACCESS EXCLUSIVE MODE'));result['lock_pid']=lock.execute(text('select pg_backend_pid()')).scalar()
    try:failed=boot('held-required-DDL')
    finally:tx.rollback()
   with clone.connect() as c:result['failed_boot_left_unstamped']=not c.execute(text("SELECT to_regclass('alembic_version')")).scalar()
   recovery=boot('recovery')
   if recovery.get('booted'):boot('guards')
   return result
 finally:
  if clone:clone.dispose()
  if created:
   assert re.fullmatch(r'qa_d_guard_[0-9a-f]{12}',name) and name!='company_ops_fixture'
   admin('SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname=:name AND pid<>pg_backend_pid()',{'name':name});admin('DROP DATABASE "'+name+'"');result['owned_clone_dropped']=True
  else:result['owned_clone_dropped']=False

def install(app):
 @app.post('/__fixture/batchd/disposable-pg-readiness')
 def run():return execute()
