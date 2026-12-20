"""HeyChat historical grants across transfers (M11-10) and per-principal
presence (M11-07). Reuses the synthetic world from test_chat_port_eligibility.

Transfers in this codebase end the old CrewAssignment and create a new row;
an assignment's call is never rewritten, so each served interval survives.
"""
import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch

from sqlalchemy.orm import Session

from app.api.v1 import routes_chat
from app.db.models.crew_assignment import CrewAssignment
from app.db.models.chat import ChatMessage
from app.services.chat_eligibility import ChatAccess
from test_chat_port_eligibility import NOW, T0, _client, _history, world  # noqa: F401


def test_transfer_to_other_port_and_back_keeps_previously_authorized_history(world):
    engine, ids, tokens = world
    client = _client(engine)
    with Session(engine) as db:
        db.get(CrewAssignment, 2).ended_at = NOW - timedelta(hours=3)  # leaves port 301
        db.delete(db.get(CrewAssignment, 3))  # synthetic fixture: drop the self-selected 302 row
        db.flush()
        db.add(CrewAssignment(id=7, vessel_call_id=4, crew_profile_id=1, crew_name="Crew 1",
                              source="SIGN_ON", created_at=NOW - timedelta(hours=3),
                              signed_on_at=NOW - timedelta(hours=3),
                              started_at=NOW - timedelta(hours=3), chat_binding_at=NOW - timedelta(hours=3)))
        db.add(ChatMessage(port_id=301, user_id=2, message="while_away", created_at=NOW - timedelta(hours=2)))
        db.commit()
    assert _history(client, tokens[1], 301).status_code == 403  # no current grant at 301
    # At 302 only the new interval is visible: the older 302 post predates it.
    assert _history(client, tokens[1], 302).json() == []

    with Session(engine) as db:  # transferred back to 301
        db.get(CrewAssignment, 7).ended_at = NOW - timedelta(hours=1)
        db.add(CrewAssignment(id=8, vessel_call_id=3, crew_profile_id=1, crew_name="Crew 1",
                              source="SIGN_ON", created_at=NOW - timedelta(hours=1),
                              signed_on_at=NOW - timedelta(hours=1),
                              started_at=NOW - timedelta(hours=1), chat_binding_at=NOW - timedelta(hours=1)))
        db.commit()
    rows = [row["message"] for row in _history(client, tokens[1], 301).json()]
    # Both earlier authorized intervals return; pre-join and gap posts stay hidden (INFERRED rule).
    assert rows == ["in1", "in2"]


def test_user_stays_online_until_last_socket_closes():
    manager = routes_chat.ConnectionManager()

    def socket():
        item = MagicMock()
        item.accept = AsyncMock()
        item.send_text = AsyncMock()
        return item

    a, b = socket(), socket()
    with patch.object(manager, "_authorized", AsyncMock(return_value=ChatAccess((), True))):
        asyncio.run(manager.connect(a, 9, 1, "t"))
        asyncio.run(manager.connect(b, 9, 1, "t"))
        assert manager.get_online_count(9) == 1
        manager.disconnect(a, 9, 1)
        assert manager.get_online_count(9) == 1
        manager.disconnect(b, 9, 1)
        assert manager.get_online_count(9) == 0
