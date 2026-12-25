"""Account and driver rules added 25 Dec 2026: password rule, first passwords, suspended providers,
reset-code limits, phone clean-up, welfare accounts by invitation, and one trip per driver."""
from datetime import datetime, timedelta, timezone
import hashlib
import json

import pytest
from fastapi import BackgroundTasks, HTTPException, Response
from sqlalchemy import text
from pydantic import TypeAdapter, ValidationError

from app.api.v1 import routes_auth, routes_welfare_onboarding
from app.db.models.agency_transfer import AgencyTransfer
from app.db.models.aggregator_profile import AggregatorProfile
from app.db.models.cab_booking import BookingStatus, CabBooking
from app.db.models.driver import Driver
from app.db.models.password_reset import PasswordReset
from app.db.models.user import User
from app.db.models.welfare_organization import (WelfareInvitation, WelfareMembership, WelfareOnboardingDraft,
    WelfareOrganization)
from app.services.auth import NewPassword, get_password_hash, verify_password
from app.services.auth_sessions import create_session, resolve_session
from app.services.booking_service import _release_driver, start_trip
from app.services.phone_numbers import clean_phone, phone_taken
from test_aggregator_provisioning_boundary import NEW_AGG, _auth, env  # noqa: F401
from test_supplies_admin_s03_s13 import env as supplies  # noqa: F401  (needs the PostgreSQL fixture)
from test_trip_lifecycle_guards import _assigned, db, world  # noqa: F401


@pytest.mark.parametrize("password, ok", [("1234567", False), ("12345678", True), ("a" * 72, True),
                                          ("a" * 73, False), ("é" * 37, False)])
def test_password_rule(password, ok):
    if ok:
        assert TypeAdapter(NewPassword).validate_python(password) == password
    else:
        with pytest.raises(ValidationError):
            TypeAdapter(NewPassword).validate_python(password)


def test_phone_is_cleaned_and_found_however_it_was_saved(db):
    assert clean_phone(" +91 98765-43210 ") == "+919876543210"
    for bad in ("hello", "", "12", "+91+98", "1" * 16):
        with pytest.raises(Exception):
            clean_phone(bad)
    db.add(User(email="spaced@example.test", hashed_password="x", role="crew", mobile_number="+91 98765 (43210)"))
    db.flush()
    assert phone_taken(db, "+919876543210") and not phone_taken(db, "+919876543211")


def test_a_password_the_admin_chose_only_opens_the_change_password_route(env):
    client, db, tokens = env
    assert client.post("/api/v1/registration/aggregator", json=NEW_AGG, headers=_auth(tokens["admin"])).status_code == 201
    user = db.query(User).filter(User.email == NEW_AGG["email"]).one()
    assert user.must_change_password
    token = "Bearer " + create_session(db, user, "user")[0]
    db.commit()
    with pytest.raises(HTTPException) as refused:
        routes_auth.get_current_user(db=db, authorization=token)
    assert refused.value.status_code == 403
    provisional = routes_auth.get_provisional_user(db=db, authorization=token)
    routes_auth.change_password(routes_auth.ChangePasswordIn(old_password=NEW_AGG["password"], new_password="my-own-one"),
                                current_user=provisional, db=db, authorization=token)
    assert routes_auth.get_current_user(db=db, authorization=token).id == user.id


@pytest.mark.parametrize("status, allowed", [("Active", True), ("Suspended", False), ("Inactive", False)])
def test_suspended_provider_cannot_sign_in_or_keep_a_session(env, status, allowed):
    _, db, tokens = env
    owner = db.get(User, 2)
    owner.hashed_password = get_password_hash("provider-pass")
    db.get(AggregatorProfile, 7).status = status
    db.commit()
    sign_in = lambda: routes_auth.login_unified(
        routes_auth.LoginIn(email=owner.email, password="provider-pass"), db=db)
    if allowed:
        assert sign_in()["access_token"]
        assert resolve_session(db, tokens["owner"][0], "user")
        return
    for attempt in (sign_in, lambda: resolve_session(db, tokens["owner"][0], "user")):
        with pytest.raises(HTTPException) as refused:
            attempt()
        assert (refused.value.status_code, refused.value.detail) == (403, "Provider account is not active")


def test_reset_codes_are_limited_without_saying_so(db, monkeypatch):
    monkeypatch.setattr(routes_auth, "mail_ready", lambda: True)
    user = User(email="crew@example.com", hashed_password="x", role="crew")
    db.add(user)
    db.commit()

    def ask(email="Crew@example.com"):
        tasks = BackgroundTasks()
        return routes_auth.forgot_password(routes_auth.ForgotPasswordIn(email=email), tasks, db=db), len(tasks.tasks)

    age = lambda **by: [setattr(r, "expires_at", r.expires_at - timedelta(**by)) for r in db.query(PasswordReset)] and db.commit()
    reply, sent = ask()
    assert sent == 1
    assert ask() == (reply, 0) == ask("nobody@example.com")  # too soon, and unknown: same answer
    for _ in range(routes_auth.RESET_CODES_PER_DAY - 1):
        age(seconds=61)
        assert ask()[1] == 1
    age(seconds=61)
    assert ask()[1] == 0
    age(days=1)
    assert ask()[1] == 1 and db.query(PasswordReset).count() == 1


def test_forgot_password_asks_the_drivers_provider(db, world, monkeypatch):
    monkeypatch.setattr(routes_auth, "mail_ready", lambda: False)
    driver, retired = db.query(Driver).order_by(Driver.id).limit(2)
    driver.email, retired.email, retired.status = "Driver@example.com", "old@example.com", "Retired"
    db.commit()
    for email in ("driver@example.com", "old@example.com"):
        with pytest.raises(HTTPException):  # email is down, the request still reaches the provider
            routes_auth.forgot_password(routes_auth.ForgotPasswordIn(email=email), BackgroundTasks(), db=db)
    db.expire_all()
    assert (driver.is_reset_requested, retired.is_reset_requested or 0) == (1, 0)


def _second(db, world, status):
    first = world.booking
    values = {c.name: getattr(first, c.name) for c in CabBooking.__table__.columns if c.name not in ("id", "booking_id")}
    other = CabBooking(**{**values, "booking_id": "CAB-TEST2", "status": status})
    db.add(other)
    db.commit()
    return other


def test_a_driver_runs_one_trip_at_a_time(db, world):
    driver = _assigned(db, world)
    other = _second(db, world, BookingStatus.DRIVER_ACCEPTED)
    start_trip(db, world.booking, driver, "4821")
    with pytest.raises(HTTPException) as refused:
        start_trip(db, other, driver, "4821")
    assert refused.value.status_code == 409 and other.status == BookingStatus.DRIVER_ACCEPTED
    world.booking.status = BookingStatus.COMPLETED
    db.commit()
    assert start_trip(db, other, driver, "4821").status == BookingStatus.ON_TRIP


def test_an_agency_transfer_and_a_cab_trip_cannot_overlap(db, world):
    driver = _assigned(db, world)
    transfer = AgencyTransfer(driver_id=driver.id, status="ON_TRIP", **{
        c.name: 1 for c in AgencyTransfer.__table__.columns
        if not c.nullable and c.default is None and c.server_default is None and not c.primary_key
        and c.name not in ("driver_id", "status") and c.type.python_type is int}, **{
        c.name: datetime.now(timezone.utc) if c.type.python_type is datetime else [] if c.type.python_type in (list, dict) else "x"
        for c in AgencyTransfer.__table__.columns
        if not c.nullable and c.default is None and c.server_default is None and not c.primary_key
        and c.name not in ("driver_id", "status") and c.type.python_type is not int})
    db.add(transfer)
    db.commit()
    with pytest.raises(HTTPException) as refused:
        start_trip(db, world.booking, driver, "4821")
    assert refused.value.status_code == 409
    # Finishing the transfer leaves the driver busy while the cab trip runs.
    world.booking.status, driver.status = BookingStatus.ON_TRIP, "Busy"
    db.commit()
    _release_driver(db, driver.id, transfer_id=transfer.id)
    assert driver.status == "Busy"
    world.booking.status = BookingStatus.COMPLETED
    db.commit()
    _release_driver(db, driver.id, transfer_id=transfer.id)
    assert driver.status == "Available"


def test_an_invited_person_without_an_account_creates_one(db):
    now = datetime.now(timezone.utc)
    admin = User(email="admin@example.com", hashed_password="x", role="superadmin")
    db.add(admin)
    db.flush()
    organization = WelfareOrganization(legal_name="Mission", normalized_name="MISSION", status="ACTIVE",
                                       verified_at=now, verified_by_user_id=admin.id)
    db.add(organization)
    db.flush()
    db.add(WelfareOnboardingDraft(organization_id=organization.id, status="COMPLETED", payload={}, created_by_user_id=admin.id))
    raw = "t" * 40
    invitation = WelfareInvitation(organization_id=organization.id, email="new@example.com", role="VIEWER",
                                   token_hash=hashlib.sha256(raw.encode()).hexdigest(), invited_by_user_id=admin.id,
                                   expires_at=now + timedelta(hours=1))
    db.add(invitation)
    db.commit()
    assert routes_welfare_onboarding.invitation_summary(db, invitation, None)["account_exists"] is False

    def accept(actor=None, **body):
        return routes_welfare_onboarding.accept_invitation(
            routes_welfare_onboarding.AcceptInvitationIn(token=raw, **body), None, Response(), db=db, actor=actor)

    for actor, body, code in ((None, {}, 422), (None, {"name": " ", "password": "long-enough"}, 422),
                              (admin, {"name": "New", "password": "long-enough"}, 403)):
        with pytest.raises(HTTPException) as refused:
            accept(actor, **body)
        assert refused.value.status_code == code
        assert db.query(User).count() == 1
    assert accept(name=" New Person ", password="long-enough")["role"] == "VIEWER"
    user = db.query(User).filter(User.email == "new@example.com").one()
    assert (user.name, user.role) == ("New Person", "welfare") and verify_password("long-enough", user.hashed_password)
    assert db.query(WelfareMembership).filter_by(user_id=user.id, enabled=True).count() == 1
    with pytest.raises(HTTPException):
        accept(name="Again", password="long-enough")


def test_an_existing_account_must_sign_in_to_accept(db):
    now = datetime.now(timezone.utc)
    user = User(email="new@example.com", hashed_password="x", role="crew")
    db.add(user)
    db.flush()
    organization = WelfareOrganization(legal_name="Mission", normalized_name="MISSION", status="ACTIVE",
                                       verified_at=now, verified_by_user_id=user.id)
    db.add(organization)
    db.flush()
    raw = "t" * 40
    db.add(WelfareInvitation(organization_id=organization.id, email="new@example.com", role="VIEWER",
                             token_hash=hashlib.sha256(raw.encode()).hexdigest(), invited_by_user_id=user.id,
                             expires_at=now + timedelta(hours=1)))
    db.commit()
    with pytest.raises(HTTPException) as refused:
        routes_welfare_onboarding.accept_invitation(
            routes_welfare_onboarding.AcceptInvitationIn(token=raw, name="Thief", password="long-enough"),
            None, Response(), db=db, actor=None)
    assert refused.value.status_code == 403 and user.hashed_password == "x"


@pytest.mark.parametrize("count", [50, 51, 500, 501])
def test_vessel_order_export_covers_every_matching_order(supplies, count):
    from io import BytesIO

    from openpyxl import load_workbook

    env, keys = supplies, [f"HPX{supplies.pid}N{n:04d}" for n in range(count)]
    with env.engine.begin() as conn:
        for n, key in enumerate(keys):
            snapshot = dict(id=key, currency="USD", total=5, subtotal=5, fee=0, surcharge=0, urgent=False, customer="Crew",
                            items=[dict(name="Soap", pack="1", sku="S1", qty=1, price=5, unitPrice=5)],
                            voyage=dict(vessel="MV One" if n % 2 else "MV Two", imo="123", call=7, agency="A", port="P"))
            conn.execute(text("""INSERT INTO supplies_orders(id,port_id,user_id,snapshot,pricing,paid,otp_nonce,otp_verifier)
                VALUES (:id,:pid,:uid,CAST(:snap AS jsonb),'{"rate": 80}'::jsonb,false,'n',:id)"""),
                         dict(id=key, pid=env.pid, uid=env.crew, snap=json.dumps(snapshot)))
    try:
        def exported(**body):
            reply = env.a.post(f"/s/{env.pid}/vessel-orders.xlsx", json=body)
            assert reply.status_code == 200, reply.text
            cells = {str(c) for sheet in load_workbook(BytesIO(reply.content), read_only=True)
                     for row in sheet.iter_rows(values_only=True) for c in row}
            return {key for key in keys if key in cells}

        assert exported() == set(keys)
        assert exported(exclude=keys[:1]) == set(keys[1:])
        assert exported(vessel="mv one", status="Unpaid", call="7") == set(keys[1::2])
        for body, code in (({"status": "Paid"}, 422), ({"status": "nonsense"}, 422), ({"ids": ["none"]}, 409)):
            assert env.a.post(f"/s/{env.pid}/vessel-orders.xlsx", json=body).status_code == code
        listed = env.a.get("/s", params={"port": env.pid, "limit": 550}).json()
        assert len(listed["orders"]) == count and not listed["moreOrders"]
    finally:
        with env.engine.begin() as conn:
            conn.execute(text("DELETE FROM supplies_orders WHERE port_id=:p"), {"p": env.pid})
