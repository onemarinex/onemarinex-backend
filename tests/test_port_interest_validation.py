"""F06-07 / M06-08 / M06-15: port interest names a registry port, a repeat by
the same email is the original request, and the display stays 100 + rows."""
import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

import app.db.base  # noqa: F401
from app.api.v1.routes_ports import (ServiceRequestIn, get_service_request_count,
                                     notify_me_port, request_port_service)
from app.db.models.port import Port
from app.db.models.port_service_request import PortServiceRequest


@pytest.fixture
def db():
    engine = create_engine("sqlite:///:memory:")
    for model in (Port, PortServiceRequest):
        model.__table__.create(engine)
    with Session(engine) as session:
        session.add(Port(name="Port Hidden Z", code="port_hidden_z", is_active=False))
        session.commit()
        yield session
    engine.dispose()


def test_unknown_port_writes_nothing(db):
    for call in (request_port_service, notify_me_port):
        with pytest.raises(HTTPException) as error:
            call("port_nowhere_u", ServiceRequestIn(email="a@example.test"), db)
        assert error.value.status_code == 404
    assert db.query(PortServiceRequest).count() == 0


def test_hidden_port_counts_and_duplicates_replay(db):
    assert get_service_request_count("port_hidden_z", db)["count"] == 100
    first = request_port_service("port_hidden_z", ServiceRequestIn(email="A@example.test"), db)
    again = request_port_service("port_hidden_z", ServiceRequestIn(email="a@example.test"), db)
    assert again.id == first.id
    notify_me_port("port_hidden_z", ServiceRequestIn(email="a@example.test"), db)
    notify_me_port("port_hidden_z", ServiceRequestIn(email="a@example.test"), db)
    request_port_service("port_hidden_z", ServiceRequestIn(), db)  # anonymous: not deduplicable
    assert db.query(PortServiceRequest).count() == 3
    assert get_service_request_count("port_hidden_z", db)["count"] == 103  # PD-03 formula unchanged
