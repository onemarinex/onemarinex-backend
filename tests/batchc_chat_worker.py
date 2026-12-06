"""QA-only second native chat worker; shares isolated DB, never resets fixtures."""
import os
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from app.db.session import engine
from app.db.base import Base
from app.api.v1.routes_chat import router
assert os.environ.get('COMPANY_OPS_BROWSER_FIXTURE')=='1'
assert engine.url.host=='127.0.0.1' and engine.url.port==55957 and engine.url.database=='company_ops_fixture'
app=FastAPI()
app.add_middleware(CORSMiddleware,allow_origins=['http://127.0.0.1:15173','http://localhost:15173'],allow_credentials=True,allow_methods=['*'],allow_headers=['*'])
app.include_router(router,prefix='/api/v1/chat')
@app.get('/__fixture/batchc/chat-worker-identity')
def identity():
    return {'process_id':os.getpid(),'database':'company_ops_fixture','database_host':'127.0.0.1','database_port':55957,'native_router':'app.api.v1.routes_chat','fixture_reset_on_import':False}
