"""Start only through the guarded, loopback-only company fixture."""
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from company_operations_browser_fixture import app, fixture
from app.api.v1 import routes_sos, routes_chat, routes_chat_moderation
from app.db.models.chat import ChatMessage
from app.db.models.port import Port
from app.services.sos_delivery_worker import run_pending
from test_company_operations_http import FIXTURE_PASSWORD_HASH
from test_concurrent_assignment_e2e import _context, _crew, _trip

app.include_router(routes_sos.router, prefix="/api/v1/sos")
app.include_router(routes_chat.router, prefix="/api/v1/chat")
app.include_router(routes_chat_moderation.router, prefix="/api/v1/superadmin")
crew, profile = _crew(fixture.db, "Browser SOS Crew")
crew.email = "sos-browser@example.com"
crew.hashed_password = FIXTURE_PASSWORD_HASH
_, agency, _, _, assignment = _context(fixture.db, profile, "Browser Agency", "Browser Vessel")
port = fixture.db.query(Port).filter_by(name="Fixture port").one()
port_id = port.id
assignment.vessel_call.port_id = port_id
assignment.vessel_call.port_name = port.code
assignment.vessel_call.port_timezone = "Asia/Kolkata"
agency.assigned_port = port.code
_trip(fixture.db, profile, assignment)
for label, created in (
    ("Before chat access", datetime.now(timezone.utc) - timedelta(days=90)),
    ("After chat access", datetime.now(timezone.utc)),
):
    fixture.db.add(ChatMessage(port_id=port_id, user_id=crew.id, message=label, created_at=created))
fixture.db.commit()
fixture.db.close()


@app.post("/__fixture/process-sos")
def process_sos():
    with patch("app.services.email.send_sos_alert", return_value=True), patch("app.services.sos_delivery_worker.settings.WHATSAPP_ENABLED", False):
        run_pending()
