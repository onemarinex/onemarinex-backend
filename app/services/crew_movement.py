"""Signing a crew member on and off through the transfer screen — HPID spec §8.

    "A joining crew member may not be in the original sailing manifest and may
    have no account. When agent selects SIGN ON... create or resolve a
    CrewAssignment for the correct active vessel call, generate a new opaque
    HPID, and leave crew_profile_id null until safely linked. If the person is
    already in the manifest for that call, REUSE that assignment; do not
    duplicate it."

Three rules carry the weight here.

**Resolve before creating.** A person can reach a call by three routes -- a
manifest row, an earlier sign-on, or a later one -- and each must land on the
same assignment and the same reference. Resolution is by normalised passport
on that call, which is also what the partial unique index enforces, so two
concurrent requests cannot produce two references for one person.

**Sign-off never mints anything.** It ends the assignment it was given and
keeps its reference: §5.1 is explicit that a closed assignment keeps its
identifier as a historical reference while its active privileges expire.

**A trip is not a movement.** §8: "Trip booked/completed is NOT automatically
confirmed sign-on/off. Require explicit movement confirmation for verified
company movement metrics." Nothing in this module is called from a booking;
an agent confirms the movement, and `signed_on_at` / `signed_off_at` record
that they did rather than inferring it from a cab ride.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db.models.crew_assignment import CrewAssignment
from app.db.models.vessel import Vessel
from app.services import assignment_source
from app.services.crew_roster import refresh_count
from app.services.assignment_ref import issue_assignment_ref
from app.services.crew_identity import (
    normalize_passport_number,
    validate_passport_number,
    CrewIdentityConflict,
    normalized_passport_expression,
)
from app.services.crew_reference import normalize_nationality
from app.services.historical_context import active_vessel_call


class MovementError(Exception):
    pass


def lock_membership(db, assignment):
    """Serialize changes in vessel, call, assignment order before updating counts."""
    from app.db.models.vessel_call import VesselCall
    from app.services.vessel_lifecycle import call_is_current

    call = assignment.vessel_call
    if call is None or call.vessel_id is None:
        raise MovementError("A current vessel call is required")
    db.query(Vessel.id).filter_by(id=call.vessel_id).with_for_update().one()
    call = db.query(VesselCall).filter_by(id=call.id).with_for_update().populate_existing().one()
    db.refresh(assignment, with_for_update=True)
    if assignment.vessel_call_id != call.id or not call_is_current(call):
        raise MovementError("A current vessel call is required")
    return call


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def assignment_on_call_for_passport(
    db: Session, *, vessel_call_id: int, passport_number: Optional[str], nationality: Optional[str] = None
) -> Optional[CrewAssignment]:
    """The open assignment on this call for this passport, if there is one.

    The resolution step §8 and H20 require. It deliberately looks at the whole
    call rather than at manifest rows, because a sign-on that preceded the
    manifest has no manifest row to be found by.
    """
    passport = normalize_passport_number(passport_number)
    if not passport:
        return None
    candidates = (
        db.query(CrewAssignment)
        .filter(
            CrewAssignment.vessel_call_id == vessel_call_id,
            CrewAssignment.ended_at.is_(None),
            normalized_passport_expression(CrewAssignment.passport_number) == passport,
        )
        .order_by(CrewAssignment.id)
        .all()
    )
    if nationality is None:
        return candidates[0] if len(candidates) == 1 else None
    proposed = normalize_nationality(nationality, strict=False)
    matches = [row for row in candidates if normalize_nationality(row.nationality, strict=False) == proposed]
    if len(matches) > 1 or any(normalize_nationality(row.nationality, strict=False) is None for row in candidates):
        raise MovementError("Passport evidence requires nationality reconciliation")
    return matches[0] if matches else None


def sign_on(
    db: Session,
    *,
    vessel: Vessel,
    crew_name: str,
    passport_number: str,
    nationality: Optional[str] = None,
    rank: Optional[str] = None,
    shore_pass_eligible: bool = False,
    actor=None,
    confirmed: bool = True,
) -> CrewAssignment:
    """Put a joining crew member on the vessel's active call.

    Returns the existing assignment when one already covers this person on
    this call -- from the manifest or from an earlier sign-on -- so H20's
    "resolve existing assignment; no duplicate HPID" holds whichever order the
    two arrive in.
    """
    if not (crew_name or "").strip():
        raise MovementError("A name is required to sign someone on")
    try:
        passport_number = validate_passport_number(passport_number)
        nationality = normalize_nationality(nationality, strict=True)
        if not nationality:
            raise ValueError("Nationality is required")
    except (CrewIdentityConflict, ValueError) as exc:
        raise MovementError(str(exc)) from exc

    db.query(Vessel.id).filter_by(id=vessel.id).with_for_update().one()
    call = active_vessel_call(db, vessel, create=True)
    if call is None:
        raise MovementError(
            "This vessel has no active port call to sign anyone on to"
        )

    # Serialize manifest/transfer confirmations on the immutable call.
    from app.db.models.vessel_call import VesselCall

    db.query(VesselCall).filter_by(id=call.id).with_for_update().one()
    existing = assignment_on_call_for_passport(
        db, vessel_call_id=call.id, passport_number=passport_number, nationality=nationality
    )
    if existing is not None:
        if existing.signed_off_at is not None:
            raise MovementError("A recorded departure with no closure requires review")
        supplied = normalize_nationality(nationality)
        recorded = normalize_nationality(existing.nationality)
        if supplied and recorded and supplied != recorded:
            raise MovementError(
                "Nationality conflicts with the existing call assignment; request identity review"
            )
        # Already here. Record the movement without touching the identifier.
        if confirmed and existing.movement_status == "INCOMING":
            existing.signed_on_at = _utcnow()
            _audit_movement(db, existing, actor, "SIGN_ON", existing.signed_on_at)
            refresh_count(db, vessel)
        db.flush()
        return existing

    from types import SimpleNamespace
    from app.services.historical_context import signed_off_assignment, unexpired_eligibility
    previous = signed_off_assignment(db, call.id, SimpleNamespace(
        id=None, passport_number=passport_number, nationality=nationality))

    assignment = CrewAssignment(
        vessel_call_id=call.id,
        # §8: left null until the person registers and is safely linked.
        crew_profile_id=_registered_profile_id(db, passport_number, nationality),
        vessel_crew_id=None,
        crew_name=crew_name.strip(),
        rank=rank,
        nationality=normalize_nationality(nationality) or nationality,
        hpid=None,
        public_ref=issue_assignment_ref(db),
        passport_number=normalize_passport_number(passport_number),
        # Founder rule (22 Dec 2026): a rejoin keeps eligibility whose validity has not expired.
        shore_pass_eligible=bool(shore_pass_eligible) or unexpired_eligibility(db, previous),
        source=assignment_source.SIGN_ON,
        started_at=_utcnow(),
        signed_on_at=_utcnow() if confirmed else None,
    )
    try:
        with db.begin_nested():
            db.add(assignment)
            db.flush()
    except IntegrityError:
        # Two agents signing the same person on at once. The partial unique
        # index on (call, normalised passport, nationality) refuses the second; §11.2 wants
        # one assignment and one reference, so reload rather than retry.
        found = assignment_on_call_for_passport(
            db, vessel_call_id=call.id, passport_number=passport_number, nationality=nationality
        )
        if found is None:
            raise
        return found
    if confirmed:
        _audit_movement(db, assignment, actor, "SIGN_ON", assignment.signed_on_at)
        refresh_count(db, vessel)
    return assignment


def _registered_profile_id(db, passport_number, nationality):
    from types import SimpleNamespace
    from app.services.historical_context import crew_profile_for_manifest

    profile = crew_profile_for_manifest(
        db, SimpleNamespace(passport_number=passport_number, nationality=nationality)
    )
    return profile.id if profile is not None else None


def _audit_movement(db, assignment, actor, action, moment):
    from app.db.models.agency_transfer import CrewMovementEvent

    db.add(
        CrewMovementEvent(
            assignment_id=assignment.id,
            actor_user_id=getattr(actor, "id", None),
            action=action,
            occurred_at=moment,
        )
    )


def sign_off(db: Session, *, assignment: CrewAssignment, actor=None) -> CrewAssignment:
    """End this assignment, keeping its reference.

    §5.1: "expires" means the permission ends, not that the historical
    identifier vanishes. Nothing here writes `public_ref`.
    """
    if assignment is None:
        raise MovementError("There is no assignment to sign off")
    if assignment.ended_at is not None:
        raise MovementError("This crew member is already signed off")
    call = lock_membership(db, assignment)
    if assignment.ended_at is not None:
        raise MovementError("This crew member is already signed off")
    if assignment.movement_status != "ONBOARD":
        raise MovementError("Only onboard crew can sign off")
    now = _utcnow()
    assignment.signed_off_at = now
    assignment.ended_at = now
    _audit_movement(db, assignment, actor, "SIGN_OFF", now)
    refresh_count(db, call.vessel)
    return assignment


def correct_mistaken_sign_off(db, *, assignment, expected_signed_off_at, reason, evidence_reference, actor):
    """Restore one mistaken closure while retaining its immutable movement evidence."""
    from app.db.models.agency_transfer import CrewMovementEvent
    from app.db.models.shipping_company import CompanyAuditEvent
    from app.services.vessel_lifecycle import call_is_current
    from sqlalchemy import and_, or_

    call = lock_membership(db, assignment)
    def instant(value):
        return value.replace(tzinfo=timezone.utc) if value and value.tzinfo is None else value
    closed = instant(assignment.signed_off_at)
    if not closed or closed != instant(expected_signed_off_at) or instant(assignment.ended_at) != closed:
        raise MovementError("Sign-off changed; refresh the crew list before correcting it")
    if not call_is_current(call):
        raise MovementError("Only a current call can receive a mistaken sign-off correction")
    if len((reason or "").strip()) < 10 or not (evidence_reference or "").strip():
        raise MovementError("Correction requires a reason and evidence reference")
    evidence = db.query(CrewMovementEvent).filter_by(assignment_id=assignment.id, action="SIGN_OFF").filter(
        CrewMovementEvent.occurred_at == assignment.signed_off_at).first()
    if evidence is None:
        raise MovementError("The original confirmed sign-off evidence is missing; request review")
    identity = [and_(normalized_passport_expression(CrewAssignment.passport_number) == normalize_passport_number(assignment.passport_number),
                     CrewAssignment.nationality == assignment.nationality)]
    if assignment.crew_profile_id:
        identity.append(CrewAssignment.crew_profile_id == assignment.crew_profile_id)
    if assignment.vessel_crew_id:
        identity.append(CrewAssignment.vessel_crew_id == assignment.vessel_crew_id)
    newer = db.query(CrewAssignment.id).filter(CrewAssignment.vessel_call_id == call.id,
        CrewAssignment.id != assignment.id, or_(*identity),
        or_(CrewAssignment.ended_at.is_(None), CrewAssignment.started_at >= assignment.signed_off_at)).first()
    if newer:
        raise MovementError("A later membership exists; use identity review instead of undoing this sign-off")
    before = {"signed_off_at": closed.isoformat(), "ended_at": closed.isoformat(),
              "public_ref": assignment.public_ref, "movement_event_id": evidence.id}
    assignment.signed_off_at = None
    assignment.ended_at = None
    db.add(CompanyAuditEvent(actor_user_id=actor.id, target_type="crew_assignment", target_id=assignment.id,
        action="MISTAKEN_SIGN_OFF_CORRECTED", before_state=before,
        after_state={"signed_off_at": None, "ended_at": None, "public_ref": assignment.public_ref},
        reason=reason.strip(), evidence_reference=evidence_reference.strip()))
    refresh_count(db, call.vessel)
    return assignment
