"""QA-only loopback synthetic observer; genuine current pinned routes remain."""
from company_operations_browser_fixture import app, fixture, outbox
from app.db.session import engine, SessionLocal
from app.api.v1 import registration
import batcha_observer
assert engine.url.host=='127.0.0.1' and engine.url.port==55957 and engine.url.database=='company_ops_fixture'
app.include_router(registration.router,prefix='/api/v1/registration')
batcha_observer.install(app)
@app.get('/__fixture/reverify/contracts')
def contracts():
    return {'synthetic_only':True,'routes':[{'path':r.path,'methods':sorted(r.methods or [])} for r in app.routes if hasattr(r,'methods')], 'schema_setup':'Existing metadata/fleet fixture; this does not certify migration acceptance.'}

from app.db.models.agent_profile import AgentProfile
from app.db.models.port_rule import PortRule
from app.db.models.port import Port
from app.db.models.user import User
from test_company_operations_http import OperationsHTTP
@app.post('/__fixture/reverify/reset')
def reset_synthetic_only():
    assert engine.url.database=='company_ops_fixture' and engine.url.host=='127.0.0.1'
    reset=OperationsHTTP(); reset.setUp()
    reset.agency.assigned_port=reset.port.code
    reset.agency2.assigned_port=reset.port.code
    reset.db.add(PortRule(port_name=reset.port.name,timezone='Asia/Kolkata'))
    reset.db.commit()
    result={'agent_id':reset.agent.id,'agency_id':reset.agency.id,'company_id':reset.company.id,'port_id':reset.port.id,'port_name':reset.port.name}
    reset.tearDown();outbox.clear()
    return result
