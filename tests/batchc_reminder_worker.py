"""QA-only native reminder threshold/TZ/race worker; transport remains disabled."""
import json,os,sys,time,threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from sqlalchemy import event
from app.db.session import engine,SessionLocal
from app.core.config import settings
from app.services.shore_pass_reminders import run_shore_pass_reminders
assert engine.url.host=='127.0.0.1' and engine.url.port==55957 and engine.url.database=='company_ops_fixture'
assert settings.WHATSAPP_ENABLED is False
at=datetime.fromisoformat(sys.argv[1].replace('Z','+00:00'));assert at.utcoffset() is not None
zone=sys.argv[2];assert zone in {'UTC','America/New_York'}
os.environ['TZ']=zone;time.tzset()
race=sys.argv[3]=='race';target=int(sys.argv[4]);barrier=threading.Barrier(2);lock=threading.Lock();pids=[]
def before(conn,cursor,statement,parameters,context,executemany):
 if not race or not statement.lower().lstrip().startswith('insert into shore_pass_reminders'):return
 if not isinstance(parameters,dict) or parameters.get('shore_pass_id')!=target:return
 pid=conn.connection.driver_connection.get_backend_pid()
 with lock:
  take=pid not in pids and len(pids)<2
  if take:pids.append(pid)
 if take:barrier.wait(timeout=12)
if race:event.listen(engine,'before_cursor_execute',before)
if race:
 with ThreadPoolExecutor(max_workers=2) as pool:
  futures=[pool.submit(run_shore_pass_reminders,now=at,session_factory=SessionLocal) for _ in range(2)]
  for f in futures:f.result(timeout=25)
 assert len(set(pids))==2,'Native insertion race did not have two independent PG sessions'
else:run_shore_pass_reminders(now=at,session_factory=SessionLocal)
print(json.dumps({'process_timezone':zone,'tzname':list(time.tzname),'now_utc':at.isoformat(),'native_worker_instances':2 if race else 1,'barrier':'before original reminder INSERT;SQL unchanged' if race else None,'target_pass_id':target,'postgres_pids':pids,'transport':'existing WHATSAPP_ENABLED=false;no sink configuration/failure/acceptance injected','business_function':'app.services.shore_pass_reminders.run_shore_pass_reminders'}))
