"""TZ-01/TZ-04: read APIs carry each record's own port zone (additive field only)."""
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

import app.db.base  # noqa: F401
from app.api.v1.routes_sos import list_sos_requests
from app.db.models.cab_booking import CabBooking
from app.db.models.crew_sos import CrewSos
from app.db.models.port import Port
from app.db.models.port_geography import PortGeography
from app.db.models.port_rule import PortRule
from app.services.booking_service import _booking_port_timezone

ADMIN = SimpleNamespace(id=7, role="superadmin")


@pytest.fixture
def db():
    engine = create_engine("sqlite:///:memory:")
    for model in (Port, PortRule, PortGeography, CrewSos):
        model.__table__.create(engine)
    with Session(engine) as session:
        session.add_all([
            Port(id=1, name="Port of Visakhapatnam", code="port_visakhapatnam", canonical_key="visakhapatnam"),
            Port(id=2, name="Jebel Ali", code="port_jebel_ali", canonical_key="jebelali"),
            CrewSos(id=1, status="ACTIVE", port_id=1, port_name="Port of Visakhapatnam"),
            CrewSos(id=2, status="ACTIVE", port_id=2, port_name="Jebel Ali"),
            CrewSos(id=3, status="ACTIVE", port_name="Unknown Harbour"),
        ])
        session.commit()
        yield session
    engine.dispose()


def test_sos_admin_rows_carry_their_own_port_zone(db):
    rows = {row["id"]: row["port_timezone"] for row in list_sos_requests(db=db, current_user=ADMIN)}
    # An unknown port stays unknown rather than borrowing another port's clock.
    assert rows == {1: "Asia/Kolkata", 2: "Asia/Dubai", 3: None}


def test_booking_serializer_zone_follows_the_booking_port(db):
    vizag, dubai, none = CabBooking(port="Port of Visakhapatnam", quote_snapshot={"port_timezone": "Asia/Kolkata"}), CabBooking(port="Jebel Ali", quote_snapshot={"port_timezone": "Asia/Dubai"}), CabBooking(port=None)
    with db.no_autoflush:  # Attached but never flushed: no row is written.
        db.add_all([vizag, dubai, none])
        assert [_booking_port_timezone(b) for b in (vizag, dubai, none)] == ["Asia/Kolkata", "Asia/Dubai", None]
    db.expunge_all()
