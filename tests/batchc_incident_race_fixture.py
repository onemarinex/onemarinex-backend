"""Native ASGI requests in separate event-loop threads for blocking async SQL handlers.
No handler, dependency, role, SQL result or authorization is replaced.
"""
import asyncio, threading, time
from contextvars import ContextVar
from typing import Literal
import httpx
from fastapi import HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import event, text
from app.db.session import engine
assert engine.url.host=='127.0.0.1' and engine.url.port==55957 and engine.url.database=='company_ops_fixture'
ROLE=ContextVar('batchc_incident_writer',default=None)
STATE={'gate':None}
class Race(BaseModel):
    incident_id:int=Field(gt=0)
    winner:Literal['agent','superadmin']
    agent_token:str
    admin_token:str

def install(app):
    @app.middleware('http')
    async def label(request, call_next):
        g=STATE['gate'];role=None
        if g and request.method=='PATCH' and request.url.path==f"/api/v1/incidents/{g['id']}/status":role=request.headers.get('X-QA-Schedule-Label')
        token=ROLE.set(role)
        try:return await call_next(request)
        finally:ROLE.reset(token)
    @event.listens_for(engine,'before_cursor_execute')
    def before(conn,cursor,statement,parameters,context,executemany):
        g=STATE['gate'];r=ROLE.get();sql=statement.lower()
        if not g or r not in {'agent','superadmin'} or not sql.lstrip().startswith('select') or 'from incidents' not in sql or 'for update' not in sql:return
        pid=cursor.connection.get_backend_pid()
        with g['mutex']:
            if r in g['pids']:return
            g['pids'][r]=pid;g['events'].append({'kind':'native-for-update-after-authorization-read','role':r,'pid':pid});g[r].set()
        if not g['agent'].wait(15) or not g['superadmin'].wait(15):g['invalid']=True;raise RuntimeError('QA native authorization scheduling timeout')
        if r!=g['winner'] and not g['locked'].wait(15):g['invalid']=True;raise RuntimeError('QA winner lock timeout')
    @event.listens_for(engine,'after_cursor_execute')
    def after(conn,cursor,statement,parameters,context,executemany):
        g=STATE['gate'];r=ROLE.get();sql=statement.lower()
        if not g or r!=g['winner'] or not sql.lstrip().startswith('select') or 'from incidents' not in sql or 'for update' not in sql or g['locked'].is_set():return
        g['locked'].set();loser='agent' if r=='superadmin' else 'superadmin'
        for _ in range(100):
            with engine.connect() as observer:
                wait=observer.execute(text("SELECT wait_event_type, wait_event FROM pg_stat_activity WHERE pid=:pid"),{'pid':g['pids'][loser]}).mappings().one()
            if wait['wait_event_type']=='Lock':
                with g['mutex']:g['events'].append({'kind':'actual-postgresql-waiter-observed','pid':g['pids'][loser],**dict(wait)})
                return
            time.sleep(0.05)
        g['invalid']=True;raise RuntimeError('QA did not observe genuine PostgreSQL row-lock contention')
    @app.post('/__fixture/batchc/incident-terminal-race')
    async def run(body:Race):
        g={'id':body.incident_id,'winner':body.winner,'agent':threading.Event(),'superadmin':threading.Event(),'locked':threading.Event(),'mutex':threading.RLock(),'pids':{},'events':[],'invalid':False};STATE['gate']=g
        async def native(role, token):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app,raise_app_exceptions=False),base_url='http://127.0.0.1:18080') as client:
                response=await client.patch(f'/api/v1/incidents/{body.incident_id}/status',headers={'Authorization':'Bearer '+token,'X-QA-Schedule-Label':role},json={'status':'RESOLVED' if role=='agent' else 'CANCELLED'})
                try:data=response.json()
                except Exception:data={'non_json_status':response.status_code}
                return {'actor':role,'status':response.status_code,'body':data}
        def independent(role, token):return asyncio.run(native(role,token))
        try:
            responses=await asyncio.gather(asyncio.to_thread(independent,'agent',body.agent_token),asyncio.to_thread(independent,'superadmin',body.admin_token))
            return {'transport':'original FastAPI ASGI app and authentication in separate event-loop threads; native blocking SQL unchanged','responses':responses,'pids':g['pids'],'events':g['events'],'invalid':g['invalid'],'schedule_labels_do_not_affect_authentication':True}
        finally:STATE['gate']=None
