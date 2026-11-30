"""Stored-order payment verification and saved-fare lock (F07-02, F07-08, F07-09; PD-10 deferred).

No payment provider is called: the signature check is a mocked boundary and
SQLite in-memory holds only synthetic rows.
"""
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

import app.db.base  # noqa: F401
from app.api.v1 import routes_payments
from app.api.v1.routes_crew import BookingFareUpdateIn, update_booking_fare
from app.db.base import Base
from app.db.models.cab_booking import BookingStatus, CabBooking, VehicleType
from app.db.models.crew_profile import CrewProfile
from app.db.models.payment import Payment
from app.db.models.user import User
from app.services import payments


@pytest.fixture
def db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        owner = User(id=1, email="owner@example.test", hashed_password="x", role="crew")
        other = User(id=2, email="other@example.test", hashed_password="x", role="crew")
        session.add_all([owner, other])
        session.flush()
        session.add_all([
            CrewProfile(id=1, user_id=1, full_name="Owner", rank="Officer", nationality="IN"),
            CrewProfile(id=2, user_id=2, full_name="Other", rank="Officer", nationality="IN"),
            Payment(id=10, crew_id=1, purpose="cab", amount=250, currency="INR",
                    razorpay_order_id="order_STORED", status="created", is_mock=0),
            Payment(id=11, crew_id=1, purpose="cab", amount=250, currency="INR",
                    razorpay_order_id="order_mock_abc", status="created", is_mock=1),
        ])
        session.commit()
        yield session
    engine.dispose()


@pytest.fixture
def signature_ok(monkeypatch):
    calls = []

    def fake(order_id, payment_id, signature):
        calls.append(order_id)
        return signature == "good"

    monkeypatch.setattr(payments, "verify_payment_signature", fake)
    return calls


def _verify(db, user_id, **body):
    data = {"payment_id": 10, "razorpay_order_id": "order_STORED", "razorpay_payment_id": "pay_1",
            "razorpay_signature": "good", **body}
    user = db.get(User, user_id)
    return routes_payments.verify(routes_payments.VerifyIn(**data), db=db, user=user)


def test_router_is_disabled_under_pd10():
    app = FastAPI()
    app.include_router(routes_payments.router, prefix="/p")
    client = TestClient(app)
    assert client.post("/p/verify", json={}).status_code == 503
    assert client.post("/p/order", json={"amount": 1}).status_code == 503


def test_verification_uses_the_stored_order_not_the_callers(db, signature_ok):
    with pytest.raises(HTTPException) as error:
        _verify(db, 1, razorpay_order_id="order_ATTACKER")
    assert error.value.status_code == 400
    assert signature_ok == []  # never asked to authenticate a caller-chosen order
    assert db.get(Payment, 10).status == "created"


def test_mock_order_cannot_become_paid(db, signature_ok):
    with pytest.raises(HTTPException):
        _verify(db, 1, payment_id=11, razorpay_order_id="order_mock_abc")
    assert db.get(Payment, 11).status == "created"


def test_other_crew_cannot_verify_owners_payment(db, signature_ok):
    with pytest.raises(HTTPException) as error:
        _verify(db, 2)
    assert error.value.status_code == 404


def test_bad_signature_does_not_downgrade_or_mark_paid(db, signature_ok):
    with pytest.raises(HTTPException):
        _verify(db, 1, razorpay_signature="bad")
    assert db.get(Payment, 10).status == "created"


def test_good_signature_on_stored_order_is_paid_once(db, signature_ok):
    assert _verify(db, 1).status == "paid"
    assert signature_ok == ["order_STORED"]
    row = db.get(Payment, 10)
    assert (row.amount, row.currency) == (250, "INR")  # stored values, untouched by the callback
    assert _verify(db, 1).status == "paid"  # same callback replays
    with pytest.raises(HTTPException) as error:
        _verify(db, 1, razorpay_payment_id="pay_2")
    assert error.value.status_code == 409


def test_unconfigured_gateway_and_mock_prefix_never_verify(monkeypatch):
    monkeypatch.setattr(payments, "RAZORPAY_KEY_ID", "")
    monkeypatch.setattr(payments, "RAZORPAY_KEY_SECRET", "")
    assert payments.verify_payment_signature("order_x", "pay", "sig") is False
    monkeypatch.setattr(payments, "RAZORPAY_KEY_ID", "k")
    monkeypatch.setattr(payments, "RAZORPAY_KEY_SECRET", "s")
    assert payments.verify_payment_signature("order_mock_1", "pay", "sig") is False
    monkeypatch.setattr(payments, "RAZORPAY_WEBHOOK_SECRET", "")
    assert payments.verify_webhook(b"{}", "sig") is False


def test_saved_fare_cannot_be_overwritten_by_crew(db):
    db.add(CabBooking(booking_id="CAB-FARE", crew_id=1, status=BookingStatus.COMPLETED,
                      pickup_address="Gate", pickup_lat=0, pickup_lng=0, drop_address="City",
                      drop_lat=0, drop_lng=0, vehicle_type=VehicleType.AC, vehicle_name="Cab",
                      estimated_price=250, distance_km=5))
    db.commit()
    with pytest.raises(HTTPException) as error:
        update_booking_fare("CAB-FARE", BookingFareUpdateIn(estimated_price=1), db=db,
                            current_user=SimpleNamespace(id=1, role="crew"))
    assert error.value.status_code == 409
    assert float(db.query(CabBooking).filter_by(booking_id="CAB-FARE").one().estimated_price) == 250


def test_booking_fare_resolver_takes_no_client_price():
    import inspect
    from app.api.v1.routes_crew import _resolve_server_side_fare
    assert "estimated_price" not in inspect.signature(_resolve_server_side_fare).parameters


@pytest.fixture
def provider(monkeypatch):
    calls = []

    def fake(amount, receipt, notes=None):
        calls.append((amount, notes))
        return {"order_id": "order_STUB", "amount_paise": int(round(amount * 100)),
                "currency": "INR", "key_id": "", "mock": True}

    monkeypatch.setattr(payments, "create_order", fake)
    return calls


def _booking(db, booking_id, crew_id, price):
    db.add(CabBooking(booking_id=booking_id, crew_id=crew_id, status=BookingStatus.COMPLETED,
                      pickup_address="Gate", pickup_lat=0, pickup_lng=0, drop_address="City",
                      drop_lat=0, drop_lng=0, vehicle_type=VehicleType.AC, vehicle_name="Cab",
                      estimated_price=price, distance_km=5))
    db.commit()


def _order(db, user_id, **body):
    return routes_payments.create_order(routes_payments.CreateOrderIn(**body), db=db, user=db.get(User, user_id))


def test_cab_order_charges_stored_fare_not_client_amount(db, provider):
    _booking(db, "CAB-OWN", 1, 250)
    out = _order(db, 1, amount=1, purpose="cab", reference="CAB-OWN")
    assert out.amount_paise == 25000
    assert provider[0][0] == 250
    row = db.get(Payment, out.payment_id)
    assert (float(row.amount), row.reference, row.purpose, row.crew_id) == (250, "CAB-OWN", "cab", 1)


@pytest.mark.parametrize("setup, body, status", [
    (None, {"purpose": "cab"}, 404),                                       # no booking link
    (("CAB-X", 1, 250), {"purpose": "cab", "reference": "CAB-MISSING"}, 404),
    (("CAB-OTHER", 2, 250), {"purpose": "cab", "reference": "CAB-OTHER"}, 404),  # another crew's
    (("CAB-ZERO", 1, 0), {"purpose": "cab", "reference": "CAB-ZERO"}, 409),
    (("CAB-B", 1, 250), {"amount": 250, "purpose": "bill", "reference": "CAB-B"}, 400),
    (("CAB-P", 1, 250), {"amount": 250, "purpose": "package", "reference": "CAB-P"}, 400),
    (("CAB-D", 1, 250), {"amount": 250, "reference": "CAB-D"}, 400),        # default purpose is bill
])
def test_order_rejections_make_no_provider_call_or_ledger_row(db, provider, setup, body, status):
    if setup:
        _booking(db, *setup)
    before = db.query(Payment).count()
    with pytest.raises(HTTPException) as error:
        _order(db, 1, **body)
    assert error.value.status_code == status
    assert provider == []
    assert db.query(Payment).count() == before


def test_non_crew_cannot_create_order(db, provider):
    db.get(User, 1).role = "agent"
    _booking(db, "CAB-ROLE", 1, 250)
    with pytest.raises(HTTPException) as error:
        _order(db, 1, purpose="cab", reference="CAB-ROLE")
    assert error.value.status_code == 403
    assert provider == []


def test_mounted_order_route_still_disabled_for_valid_cab_body(provider):
    app = FastAPI()
    app.include_router(routes_payments.router, prefix="/p")
    response = TestClient(app).post("/p/order", json={"purpose": "cab", "reference": "CAB-OWN"})
    assert response.status_code == 503
    assert provider == []
