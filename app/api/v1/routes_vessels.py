from app.services.agent_ports import agent_call_port_filter, require_agent_vessel_port, verified_agent_for_voyage
from app.services.call_actuals import CallActualIn, DepartureIn, record_actual
from app.services.collection_pages import page_all
from datetime import datetime, timedelta, timezone
from typing import List, Literal, Optional
from fastapi import APIRouter, Depends, HTTPException, status, UploadFile, File
from pydantic import BaseModel
from sqlalchemy import and_, func, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload
from app.db.session import get_db
from app.db.models.vessel import Vessel
from app.db.models.vessel_crew import VesselCrew
from app.db.models.crew_assignment import CrewAssignment
from app.services.assignment_ref import resolve_crew_identifier
from app.db.models.crew_profile import CrewProfile
from app.db.models.cab_booking import CabBooking
from app.db.models.shore_pass import ShorePass
from app.db.models.user import User
from app.api.v1.routes_auth import get_current_user
from app.services.crew_service import generate_hpid
from app.services.crew_reference import normalize_nationality, normalize_rank
from app.services.port_identity import canonical_port_key
from app.services.crew_identity import (
    CrewIdentityConflict,
    hpids_match,
    normalize_passport_number,
    validate_passport_number,
    normalized_passport_expression,
    normalized_person_name,
    resolve_verified_crew_profile,
    resolved_identity_decision,
    persist_identity_conflict,
)
import uuid

router = APIRouter()


def is_partnered_agency(agency_name: Optional[str]) -> bool:
    if not agency_name:
        return False
    clean = agency_name.strip().lower()
    return clean not in ["other", "others", "none", "n/a", "", "other agency"]

# --- Pydantic Schemas ---

class CrewMemberIn(BaseModel):
    name: str
    rank: str
    nationality: str
    passport_number: str
    # Accepted for backwards compatibility only. Mapping status is derived
    # from a verified CrewProfile match and this value is never trusted.
    status: Optional[str] = "Pending"
    shore_pass_eligible: Optional[bool] = False
    shore_pass_valid_upto: Optional[datetime] = None
    # The agent's explicit decision to add back someone who signed off from this call.
    rejoin: bool = False

class CrewMemberOut(BaseModel):
    # Assignment-only joins have no editable manifest row.
    id: Optional[int]
    assignment_id: Optional[int] = None
    name: str
    rank: str
    nationality: Optional[str] = None
    # Older manifest rows may have no assignment reference.
    reference: Optional[str] = None
    passport_number: Optional[str] = None
    expiry_date: Optional[datetime] = None
    status: str
    shore_pass_eligible: bool
    shore_pass_valid_upto: Optional[datetime] = None
    # Set by Add crew when this person was already on the active list.
    already_active: bool = False

    class Config:
        from_attributes = True

class EligibilityUpdateIn(BaseModel):
    shore_pass_eligible: bool

class CabBookingOut(BaseModel):
    id: int
    pickup_address: str
    drop_address: str
    status: str
    
    class Config:
        from_attributes = True

class CrewProfileOut(BaseModel):
    id: int
    name: str
    rank: str
    hp_id: Optional[str] = None
    status: str
    visits: List[str] = []
    bookings: List[CabBookingOut] = []

    class Config:
        from_attributes = True

class VesselIn(BaseModel):
    vessel_classification: Optional[Literal["COASTAL", "FOREIGN_GOING"]] = None
    expected_revision: Optional[datetime] = None
    correction_reason: Optional[str] = None
    evidence_reference: Optional[str] = None
    name: str
    imo_number: str
    vessel_type: str
    berth_assignment: Optional[str] = None
    flag: Optional[str] = None
    agency_name: Optional[str] = None
    # Accepted for backwards compatibility; roster operations own this value.
    crew_count: Optional[int] = None
    total_crew: Optional[int] = None
    eta: Optional[datetime] = None
    etd: Optional[datetime] = None
    status: Literal["Active"] = "Active"


class ClassifiedVesselCreate(VesselIn):
    vessel_classification: Literal["COASTAL", "FOREIGN_GOING"]


import csv
import io

class ManifestCrewRowOut(BaseModel):
    name: str
    rank: Optional[str] = None
    nationality: Optional[str] = None
    passport_number: Optional[str] = None
    shore_pass_eligible: bool = False
    shore_pass_valid_upto: Optional[datetime] = None


class ManifestPreviewOut(BaseModel):
    count: int
    source: str
    warnings: List[str] = []
    problems: List[str] = []
    crew: List[ManifestCrewRowOut] = []


class ManifestConfirmIn(BaseModel):
    crew: List[ManifestCrewRowOut]


def _agent_vessel_or_404(db: Session, vessel_id: int, current_user: User) -> Vessel:
    if current_user.role == "superadmin":
        vessel = db.query(Vessel).filter(Vessel.id == vessel_id).first()
    else:
        vessel = db.query(Vessel).filter(
            Vessel.id == vessel_id, Vessel.agent_id == current_user.id
        ).first()
    if not vessel:
        raise HTTPException(status_code=404, detail="Vessel not found")
    require_agent_vessel_port(db, current_user, vessel)
    return vessel


def _add_crew_conflict(detail: str) -> HTTPException:
    return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=detail)


def _resolve_profile_or_queue_conflict(
    db: Session,
    *,
    operation: str,
    vessel: Vessel,
    passport_number: str,
    nationality: str,
    name: str,
    rank: Optional[str],
    generated_hpid: str,
) -> Optional[CrewProfile]:
    try:
        return resolve_verified_crew_profile(
            db,
            passport_number=passport_number,
            nationality=nationality,
            crew_name=name,
            generated_hpid=generated_hpid,
        )
    except CrewIdentityConflict as exc:
        proposed_identity = {
            "name": name,
            "rank": rank,
            "nationality": nationality,
            "passport_number": passport_number,
            "generated_hpid": generated_hpid,
        }
        decided, profile = resolved_identity_decision(
            db,
            operation=operation,
            vessel_id=vessel.id,
            passport_number=passport_number,
            proposed_identity=proposed_identity,
        )
        if decided:
            return profile
        conflict = persist_identity_conflict(
            db,
            operation=operation,
            vessel_id=vessel.id,
            passport_number=passport_number,
            proposed_identity=proposed_identity,
            message=str(exc),
        )
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "message": str(exc),
                "identity_conflict_id": conflict.id,
                "status": conflict.status,
                "version": conflict.version,
            },
        ) from exc


def _existing_manifest_or_queue_conflict(
    db: Session,
    *,
    operation: str,
    vessel: Vessel,
    passport_number: str,
    generated_hpid: str,
    proposed_identity: dict,
) -> Optional[VesselCrew]:
    try:
        return _existing_manifest_for_add(
            db,
            vessel,
            passport_number=passport_number,
            generated_hpid=generated_hpid,
            nationality=proposed_identity.get("nationality"),
        )
    except HTTPException as exc:
        if exc.status_code != 409:
            raise
        message = str(exc.detail)
        conflict = persist_identity_conflict(
            db,
            operation=operation,
            vessel_id=vessel.id,
            passport_number=passport_number,
            proposed_identity=proposed_identity,
            message=message,
        )
        raise HTTPException(
            status_code=409,
            detail={
                "message": message,
                "identity_conflict_id": conflict.id,
                "status": conflict.status,
                "version": conflict.version,
            },
        ) from exc


def _same_manifest_identity(
    crew: VesselCrew,
    *,
    name: str,
    nationality: str,
    passport_number: str,
) -> bool:
    """Whether an existing manifest row is this same person.

    The name is not part of the answer. It is how somebody typed a person, not
    who they are, and treating a differently-spelled name as a different
    identity meant re-adding a crew member with their name corrected was
    refused as a conflict. `name` is still taken so the caller reads plainly and
    so the submitted spelling reaches the conflict record.
    """
    existing_nationality = normalize_nationality(crew.nationality, strict=False)
    return (
        existing_nationality == nationality
        and normalize_passport_number(crew.passport_number) == passport_number
    )


def _existing_manifest_for_add(
    db: Session,
    vessel: Vessel,
    *,
    passport_number: str,
    generated_hpid: str,
    nationality: Optional[str] = None,
) -> Optional[VesselCrew]:
    passport_matches = (
        db.query(VesselCrew)
        .filter(
            VesselCrew.vessel_id == vessel.id,
            normalized_passport_expression(VesselCrew.passport_number)
            == passport_number,
        )
        .order_by(VesselCrew.id)
        .all()
    )
    proposed_nationality = normalize_nationality(nationality, strict=False)
    if proposed_nationality:
        if any(normalize_nationality(row.nationality, strict=False) is None for row in passport_matches):
            raise _add_crew_conflict("Existing passport evidence lacks a verified nationality; identity review is required")
        passport_matches = [row for row in passport_matches
            if normalize_nationality(row.nationality, strict=False) == proposed_nationality]
    if len(passport_matches) > 1:
        raise _add_crew_conflict(
            "This passport already has duplicate entries on the vessel and "
            "requires Superadmin identity reconciliation"
        )

    # Compared on the canonical form rather than the literal string, so a
    # rendering difference does not read as a different person. The port
    # fragment is kept: an HPID is issued per port visit, so HP-X-IN-VIS and
    # HP-X-IN-KRI are two visits by one person and must not collapse. Done in
    # Python over one vessel's manifest, which is tens of rows, rather than as
    # SQL that would have to reimplement the same rules.
    hpid_matches = [
        row
        for row in db.query(VesselCrew)
        .filter(VesselCrew.vessel_id == vessel.id, VesselCrew.hp_id.isnot(None))
        .order_by(VesselCrew.id)
        .all()
        if hpids_match(row.hp_id, generated_hpid)
    ][:2]
    if len(hpid_matches) > 1:
        raise _add_crew_conflict(
            "This HPID already has duplicate entries on the vessel and "
            "requires Superadmin identity reconciliation"
        )

    passport_match = passport_matches[0] if passport_matches else None
    hpid_match = hpid_matches[0] if hpid_matches else None
    if passport_match and hpid_match and passport_match.id != hpid_match.id:
        raise _add_crew_conflict(
            "The passport and HPID refer to different vessel crew entries; "
            "Superadmin identity reconciliation is required"
        )
    if hpid_match and normalize_passport_number(hpid_match.passport_number) not in (
        None,
        passport_number,
    ):
        raise _add_crew_conflict(
            "The generated HPID already belongs to a different passport; "
            "Superadmin identity reconciliation is required"
        )
    return passport_match or hpid_match


def _open_assignment_of(db: Session, vessel: Vessel, crew: VesselCrew) -> Optional[CrewAssignment]:
    """The active membership behind a manifest row; a vessel between calls has none."""
    from app.services.historical_context import active_vessel_call

    call = active_vessel_call(db, vessel)
    if call is None:
        return None
    clauses = [CrewAssignment.vessel_crew_id == crew.id]
    if crew.hp_id and crew.hp_id.strip():
        # Older assignments predate vessel_crew_id being carried across.
        clauses.append(
            func.upper(func.trim(CrewAssignment.hpid)) == crew.hp_id.strip().upper()
        )
    return (
        db.query(CrewAssignment)
        .filter(
            CrewAssignment.vessel_call_id == call.id,
            CrewAssignment.ended_at.is_(None),
            or_(*clauses),
        )
        .order_by((CrewAssignment.vessel_crew_id == crew.id).desc())
        .first()
    )


def _sync_assignment_eligibility(db: Session, vessel: Vessel, crew: VesselCrew) -> bool:
    """Carry a manifest eligibility change onto the active crew assignment.

    Eligibility is stored twice: on the manifest row the vessel screen edits,
    and on the crew assignment that operational reports and the booking check
    read, so every edit must write both. Returns whether an assignment existed;
    without one, the next call's assignment is built from the manifest.
    """
    assignment = _open_assignment_of(db, vessel, crew)
    if assignment is None:
        return False
    assignment.shore_pass_eligible = bool(crew.shore_pass_eligible)
    return True


def _assignment_for_added_crew(
    db: Session,
    vessel: Vessel,
    crew: VesselCrew,
    *,
    profile: Optional[CrewProfile],
    rejoin: bool = False,
) -> CrewAssignment:
    """Return/create the one active membership for this person and call."""

    from app.services.crew_movement import assignment_on_call_for_passport
    from app.services.historical_context import (
        active_vessel_call,
        adoptable_for_manifest,
        assignment_for_manifest,
    )

    call = active_vessel_call(db, vessel)
    if call is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This vessel has no active call and crew cannot be added",
        )

    from app.db.models.vessel_call import VesselCall

    db.query(VesselCall).filter(VesselCall.id == call.id).with_for_update().populate_existing().one()
    manifest_assignment = (
        db.query(CrewAssignment)
        .filter(
            CrewAssignment.vessel_call_id == call.id,
            CrewAssignment.vessel_crew_id == crew.id,
            CrewAssignment.ended_at.is_(None),
        )
        .first()
    )
    if manifest_assignment is not None:
        if profile is not None:
            profile_collision = (
                db.query(CrewAssignment)
                .filter(
                    CrewAssignment.vessel_call_id == call.id,
                    CrewAssignment.crew_profile_id == profile.id,
                    CrewAssignment.ended_at.is_(None),
                    CrewAssignment.id != manifest_assignment.id,
                )
                .first()
            )
            if profile_collision is not None:
                raise _add_crew_conflict(
                    "This crew account is already assigned to the vessel call "
                    "through another manifest entry"
                )
            # A pending manifest can become mapped after the user registers.
            # Link the existing membership; do not create another assignment.
            manifest_assignment.crew_profile_id = profile.id
        return manifest_assignment

    # G01: a person signed on before the manifest row existed holds an open
    # assignment with no manifest row. Adopt that exact assignment (H20)
    # instead of refusing; anything else on this call is a real conflict.
    identity_assignment = (
        db.query(CrewAssignment)
        .filter(
            CrewAssignment.vessel_call_id == call.id,
            CrewAssignment.crew_profile_id == profile.id,
            CrewAssignment.ended_at.is_(None),
        )
        .first()
        if profile is not None
        else None
    )
    passport_holder = assignment_on_call_for_passport(
        db, vessel_call_id=call.id, passport_number=crew.passport_number, nationality=crew.nationality
    )
    held = [row for row in (identity_assignment, passport_holder) if row is not None]
    if any(not adoptable_for_manifest(row, crew, profile) for row in held) or (
        len({row.id for row in held}) > 1
    ):
        raise _add_crew_conflict(
            "This crew identity is already assigned to the vessel call through "
            "another manifest entry"
        )

    assignment = assignment_for_manifest(db, vessel, crew, profile=profile, rejoin=rejoin)
    if assignment is None:
        # The active call was resolved above, so only a confirmed sign-off is left.
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail={
            "code": "SIGNED_OFF_ON_CALL",
            "message": f"{crew.name} signed off from this port call. "
                       "Choose Add back to start a new assignment; the earlier sign-off stays in history.",
        })
    if held and assignment.id != held[0].id:  # Defensive: adopt exactly that row.
        raise _add_crew_conflict(
            "This crew identity is already assigned to the vessel call through "
            "another manifest entry"
        )
    return assignment


def _ensure_crew_shore_pass(
    db: Session,
    *,
    vessel: Vessel,
    assignment: CrewAssignment,
    profile: Optional[CrewProfile],
    port: Optional[str],
    agency_name: Optional[str],
) -> None:
    # A pass is against the assignment -- one person on one call. The profile
    # is the link to an account, and owner answer Q1 is explicit that there
    # may not be one: "an agent can upload the manifest and mark a crew member
    # eligible without that person having an account". This used to return
    # early on a missing profile, so exactly that person got no pass.
    if not is_partnered_agency(agency_name):
        return
    existing = db.query(ShorePass).filter(
        ShorePass.crew_assignment_id == assignment.id,
    ).first()
    if existing is not None:
        return

    call = assignment.vessel_call
    pass_port = call.port_name or port
    pass_vessel = call.vessel_name or vessel.name or "Vessel"
    port_code = (pass_port or "GEN").replace("port_", "")[:3].upper()
    vessel_code = pass_vessel.replace(" ", "")[:3].upper()
    port_display = (pass_port or "General").replace("port_", "").replace("_", " ").title()
    db.add(ShorePass(
        crew_profile_id=profile.id if profile else None,
        crew_assignment_id=assignment.id,
        vessel_call_id=assignment.vessel_call_id,
        agent_name=f"{port_display} Port Authority",
        shore_pass_id=f"SP-{port_code}-{vessel_code}-{uuid.uuid4().hex[:8].upper()}",
        port_name=pass_port,
        vessel_name=pass_vessel,
        is_verified=False,
        status="pending",
    ))


def _refresh_vessel_crew_count(db: Session, vessel: Vessel) -> int:
    """Refresh the legacy count cache from the authoritative current roster."""
    from app.services.crew_roster import refresh_count
    return refresh_count(db, vessel)


def _save_manifest_rows(db: Session, vessel: Vessel, rows, port: Optional[str]) -> int:
    """Upsert parsed manifest rows onto a vessel's crew list.

    Kept separate from parsing so the agent can review what was read before any
    of it is written. Matching is on passport number or generated HPID, so
    Re-upload is idempotent only for an identical verified identity. Identity
    corrections and reused passports are reconciliation work and are never
    silently overwritten by a bulk import.
    """
    # Serialize every confirm/upload for this vessel before checking for
    # existing manifests or assignments. The database indexes remain the final
    # boundary, while this lock makes concurrent retries deterministic instead
    # of letting one fail after partially building related rows.
    vessel = (
        db.query(Vessel)
        .filter(Vessel.id == vessel.id)
        .with_for_update()
        .one()
    )
    # Validate and resolve the *entire* batch before mutating any manifest,
    # assignment or shore-pass row. Persisting a later identity conflict uses
    # its own commit so the queue item survives the HTTP 409; without this
    # two-phase structure that commit could accidentally make earlier rows in
    # the failed upload permanent.
    prepared = []
    # Rows are resolved against the database before anything is written, so two
    # rows carrying one passport would each look unseen and both be saved. The
    # file itself has to be checked for that.
    seen_passports: dict[tuple[str, str], str] = {}
    for row in rows:
        name = (row.name or "").strip()
        if not name:
            continue
        # The same check registration applies. Until this was shared, the
        # manifest was the wider door: it accepted anything non-empty, so
        # placeholders the sign-up form rejects arrived here instead, and then
        # propagated into generated HPIDs and into the uniqueness rules that
        # assume a passport identifies a person.
        try:
            passport_number = validate_passport_number(row.passport_number)
        except CrewIdentityConflict as exc:
            raise HTTPException(
                status_code=422,
                detail=f"Crew member {name}: {exc}",
            ) from exc

        rank = normalize_rank(row.rank)
        try:
            nationality = normalize_nationality(row.nationality, strict=bool(row.nationality))
        except ValueError as exc:
            raise HTTPException(
                status_code=422,
                detail=f"Crew member {name}: {exc}",
            ) from exc

        if nationality is None:
            raise HTTPException(
                status_code=422,
                detail=f"Crew member {name}: Nationality is required",
            )
        first = seen_passports.get((passport_number, nationality))
        if first is not None:
            also = f" (listed as {first})" if first != name else ""
            raise HTTPException(
                status_code=422,
                detail=(
                    f"Crew member {name}: this passport appears more than once "
                    f"in the upload{also}. Correct the file and upload it again"
                ),
            )
        seen_passports[(passport_number, nationality)] = name
        generated_hpid = generate_hpid(passport_number, nationality, port)
        profile = _resolve_profile_or_queue_conflict(
            db,
            operation="BULK_MANIFEST",
            vessel=vessel,
            passport_number=passport_number,
            nationality=nationality,
            name=name,
            rank=rank,
            generated_hpid=generated_hpid,
        )

        proposed_identity = {
            "name": name,
            "rank": rank,
            "nationality": nationality,
            "passport_number": passport_number,
            "generated_hpid": generated_hpid,
        }
        crew = _existing_manifest_or_queue_conflict(
            db,
            operation="BULK_MANIFEST",
            vessel=vessel,
            passport_number=passport_number,
            generated_hpid=generated_hpid,
            proposed_identity=proposed_identity,
        )

        if crew is not None and not _same_manifest_identity(
            crew,
            name=name,
            nationality=nationality,
            passport_number=passport_number,
        ):
            message = (
                f"Crew member {name}: This passport is already on the vessel "
                "with different identity details; reconcile it before upload"
            )
            conflict = persist_identity_conflict(
                db,
                operation="BULK_MANIFEST",
                vessel_id=vessel.id,
                passport_number=passport_number,
                proposed_identity=proposed_identity,
                message=message,
            )
            raise HTTPException(status_code=409, detail={
                "message": message,
                "identity_conflict_id": conflict.id,
                "status": conflict.status,
                "version": conflict.version,
            })

        prepared.append({
            "row": row,
            "name": name,
            "rank": rank,
            "nationality": nationality,
            "passport_number": passport_number,
            "generated_hpid": generated_hpid,
            "profile": profile,
            "crew": crew,
        })

    saved = 0
    for item in prepared:
        row = item["row"]
        name = item["name"]
        rank = item["rank"]
        nationality = item["nationality"]
        passport_number = item["passport_number"]
        generated_hpid = item["generated_hpid"]
        profile = item["profile"]
        crew = item["crew"]

        # The shore-pass expiry belongs to the vessel, so uploaded crew inherit
        # it rather than carrying whatever the spreadsheet happened to contain.
        valid_upto = vessel.shore_pass_valid_upto or row.shore_pass_valid_upto

        if not crew:
            crew = VesselCrew(
                vessel_id=vessel.id,
                name=name,
                rank=rank or "",
                nationality=nationality,
                hp_id=(profile.hpid if profile and profile.hpid else generated_hpid),
                passport_number=passport_number,
                status="Mapped" if profile else "Pending",
                shore_pass_eligible=row.shore_pass_eligible,
                shore_pass_valid_upto=valid_upto,
            )
            db.add(crew)
        else:
            crew.rank = rank or crew.rank
            crew.status = "Mapped" if profile else "Pending"
            crew.shore_pass_eligible = row.shore_pass_eligible
            if valid_upto:
                crew.shore_pass_valid_upto = valid_upto

        db.flush()
        assignment = _assignment_for_added_crew(
            db, vessel, crew, profile=profile
        )
        assignment.shore_pass_eligible = bool(crew.shore_pass_eligible)
        agency_name = vessel.agency_name
        if not agency_name and vessel.agent and getattr(vessel.agent, "agent_profile", None):
            agency_name = vessel.agent.agent_profile.agency_name
        _ensure_crew_shore_pass(
            db,
            vessel=vessel,
            assignment=assignment,
            profile=profile,
            port=port,
            agency_name=agency_name,
        )
        saved += 1

    _refresh_vessel_crew_count(db, vessel)
    db.commit()
    return saved


@router.post("/{vessel_id}/crew/manifest/preview", response_model=ManifestPreviewOut)
async def preview_crew_manifest(
    vessel_id: int,
    file: UploadFile = File(...),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Read a manifest and report what was found, without saving anything.

    The agent confirms the list before it reaches the crew record, so a misread
    file — especially a scanned PDF — is caught before it does any damage.
    """
    from app.services.crew_manifest import ManifestError, manifest_problems, parse_manifest

    vessel = _agent_vessel_or_404(db, vessel_id, current_user)
    data = await file.read()
    try:
        parsed = parse_manifest(data, file.filename or "")
    except ManifestError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    if not parsed.crew:
        raise HTTPException(status_code=400, detail="No crew members were found in that file.")

    return ManifestPreviewOut(
        count=len(parsed.crew),
        source=parsed.source,
        warnings=parsed.warnings,
        problems=manifest_problems(parsed.crew),
        crew=[ManifestCrewRowOut(**row.model_dump()) for row in parsed.crew],
    )


@router.post("/{vessel_id}/crew/manifest/confirm")
def confirm_crew_manifest(
    vessel_id: int,
    body: ManifestConfirmIn,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Save the crew the agent reviewed on the preview screen."""
    vessel = _agent_vessel_or_404(db, vessel_id, current_user)
    if not body.crew:
        raise HTTPException(status_code=400, detail="No crew members to save.")

    agent_profile = getattr(current_user, "agent_profile", None)
    port = agent_profile.assigned_port if agent_profile else None
    saved = _save_manifest_rows(db, vessel, body.crew, port)
    return {"message": f"Saved {saved} crew member{'' if saved == 1 else 's'}.", "saved": saved}


@router.post("/{vessel_id}/crew/upload")
async def upload_crew_manifest(
    vessel_id: int,
    file: UploadFile = File(...),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Parse and save in one step. Kept for callers that skip the preview."""
    from app.services.crew_manifest import ManifestError, parse_manifest

    vessel = _agent_vessel_or_404(db, vessel_id, current_user)
    data = await file.read()
    try:
        parsed = parse_manifest(data, file.filename or "")
    except ManifestError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    agent_profile = getattr(current_user, "agent_profile", None)
    port = agent_profile.assigned_port if agent_profile else None
    saved = _save_manifest_rows(db, vessel, parsed.crew, port)
    return {
        "message": f"Successfully parsed and loaded {saved} crew members.",
        "filename": file.filename,
    }


@router.get("/crew/{hp_id}/profile", response_model=CrewProfileOut)
def get_crew_profile(hp_id: str, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    # Accepts either identifier form; the scoping below is unchanged.
    hp_id = resolve_crew_identifier(db, hp_id)
    query = db.query(VesselCrew)
    is_superadmin = current_user.role == "superadmin"
    if current_user.role == "agent":
        query = query.join(Vessel, Vessel.id == VesselCrew.vessel_id).filter(
            Vessel.agent_id == current_user.id
        )
    elif not is_superadmin:
        raise HTTPException(status_code=403, detail="Agent access required")
    v_crew = query.filter(VesselCrew.hp_id == hp_id).first()
    if not v_crew:
        raise HTTPException(status_code=404, detail="Crew member not found")
    require_agent_vessel_port(db, current_user, db.get(Vessel, v_crew.vessel_id))

    c_profile = db.query(CrewProfile).filter(CrewProfile.hpid == hp_id).first()

    bookings = []
    visits = []
    if c_profile:
        # Appearing on this agent's current manifest authorises the crew member,
        # not the crew member's whole history. Without the scoping below an agent
        # reads another agency's pickup/drop addresses and port visits.
        booking_q = db.query(CabBooking).filter(CabBooking.crew_id == c_profile.id)
        pass_q = db.query(ShorePass).filter(ShorePass.crew_profile_id == c_profile.id)
        if not is_superadmin:
            from app.db.models.agent_profile import AgentProfile
            from app.db.models.vessel_call import VesselCall
            agency_id = db.query(AgentProfile.id).filter(
                AgentProfile.user_id == current_user.id
            ).scalar()
            # Same rule as _agent_incident_filter: match the immutable agency
            # stamp only. A null stamp is not necessarily missing data -- per the
            # owner decision on historical records it may legitimately mean an
            # unmanaged ("Other") vessel -- but either way the row is not this
            # agency's, so it stays superadmin-only until it is classified.
            booking_q = (
                booking_q.filter(CabBooking.agency_id == agency_id)
                if agency_id is not None
                else None
            )
            # shortcut: shore passes carry no immutable agency stamp, so they are
            # scoped through the pass's own vessel call; passes with no call are
            # excluded. Replace this with an agency stamp once the shore-pass
            # schema question is settled.
            pass_q = (
                pass_q.join(VesselCall, VesselCall.id == ShorePass.vessel_call_id)
                .join(Vessel, Vessel.id == VesselCall.vessel_id)
                .filter(Vessel.agent_id == current_user.id)
            )
        if booking_q is not None:
            bookings = page_all(
                booking_q.order_by(CabBooking.created_at.desc(), CabBooking.id.desc()),
                collection="routes_vessels.get_crew_profile.0",
                label="Crew profile",
            )
        shore_passes = page_all(
            pass_q.order_by(ShorePass.created_at.desc(), ShorePass.id.desc()),
            collection="routes_vessels.get_crew_profile.1",
            label="Crew profile",
        )
        visits = [sp.port_name for sp in shore_passes if sp.port_name]

    return {
        "id": v_crew.id,
        "name": v_crew.name,
        "rank": v_crew.rank,
        "hp_id": _roster_members(db, [v_crew])[0].reference,
        "status": v_crew.status,
        "visits": visits,
        "bookings": bookings
    }

class VesselOut(BaseModel):
    vessel_classification: Optional[str] = None
    edit_revision: Optional[datetime] = None
    id: int
    name: str
    imo_number: str
    vessel_type: str
    berth_assignment: Optional[str] = None
    flag: Optional[str] = None
    agency_name: Optional[str] = None
    agent_id: Optional[int] = None
    crew_count: Optional[int] = 0
    total_crew: Optional[int] = 0
    eligible_crew_count: Optional[int] = 0
    crew_ashore_count: Optional[int] = 0
    eta: Optional[datetime] = None
    etd: Optional[datetime] = None
    status: str
    open_call_id: Optional[int] = None
    actual_revision: int = 0
    # TZ-02: the latest call's port and its zone, so clients convert per record.
    port_name: Optional[str] = None
    call_port_timezone: Optional[str] = None
    actual_arrival: Optional[datetime] = None
    arrival_timezone: Optional[str] = None
    actual_departure: Optional[datetime] = None
    departure_timezone: Optional[str] = None
    agency_mapping_context: Optional[str] = None
    agency_mapping_call_id: Optional[int] = None
    # One expiry for the whole crew of this port call; crew may override.
    shore_pass_valid_upto: Optional[datetime] = None

    class Config:
        from_attributes = True


def vessel_out(vessel: Vessel) -> VesselOut:
    """Serialize lifecycle state from server time without writing during GET."""
    from app.services.vessel_lifecycle import effective_vessel_status, operational_call

    output = VesselOut.model_validate(vessel)
    status = effective_vessel_status(vessel)
    # An explicitly finished call must be discoverable in history even when
    # the canonical row's manual status has not yet been reconciled.
    last_call = operational_call(vessel)
    if status in {"Active", "Departing"} and last_call is not None and last_call.ended_at is not None:
        status = "Archived" if str(last_call.status).upper() == "ARCHIVED" else "Departed"
    agency_name = output.agency_name
    if not agency_name and vessel.agent and getattr(vessel.agent, "agent_profile", None):
        agency_name = vessel.agent.agent_profile.agency_name
    from sqlalchemy.orm import object_session
    from app.services.port_time import call_port_timezone

    session = object_session(vessel)
    return output.model_copy(
        update={
            "port_name": last_call.port_name if last_call else None,
            "call_port_timezone": call_port_timezone(session, last_call) if session else None,
            "agency_name": agency_name,
            "open_call_id": last_call.id if last_call and last_call.ended_at is None else None,
            "actual_revision": 1 if last_call and last_call.status == "ARRIVED" else 0,
            "crew_count": vessel.total_crew,
            "total_crew": vessel.total_crew,
            "status": status,
        }
    )

def vessel_rows_with_actuals(db: Session, vessels: list[Vessel]) -> list[VesselOut]:
    """Attach recorded evidence only from each displayed vessel's latest call."""
    from app.db.models.vessel_call import VesselCallActual
    from app.services.vessel_lifecycle import operational_call
    latest = {v.id: operational_call(v) for v in vessels}
    confirmed = [c.id for c in latest.values() if c and c.status in {"ARRIVED", "SAILED"}]
    recorded = {}
    if confirmed:
        for event in db.query(VesselCallActual).filter(VesselCallActual.call_id.in_(confirmed)):
            fields = recorded.setdefault(event.call_id, {})
            if event.event == "ATA":
                fields.update(actual_arrival=event.occurred_at, arrival_timezone=event.port_timezone)
            elif event.event == "ATD":
                fields.update(actual_departure=event.occurred_at, departure_timezone=event.port_timezone)
    output = []
    for vessel in vessels:
        serialized = vessel_out(vessel)
        call = latest[vessel.id]
        if call is not None and call.id in recorded:
            serialized = serialized.model_copy(update=recorded[call.id])
        output.append(serialized)
    return output


class VesselPublicOut(BaseModel):
    id: int
    name: str
    agency_name: Optional[str] = "Other"
    has_partnered_agency: bool = False
    # The port the vessel is currently calling at. Crew pick a vessel by name,
    # and two ships in different ports can share one, so the caller needs this
    # to tell them apart.
    port_code: Optional[str] = None
    port_name: Optional[str] = None
    # Active, Departing or Departed. Shown beside the name so a crew member
    # picking a ship that has sailed knows that is what they are picking.
    status: Optional[str] = None

    class Config:
        from_attributes = True

# --- Routes ---

def _vessel_by_imo(db: Session, imo_number):
    """The canonical vessel for an IMO, compared without spacing or case.

    Agents type the IMO by hand and it arrives as "9617741", "IMO 9617741" or
    " 9617741 ". Comparing raw strings would miss the match and let the unique
    constraint reject the insert instead.
    """
    # Called with a validated canonical IMO by all three creation paths.
    if db.get_bind().dialect.name == "postgresql":
        from app.services.company_fleet_identity import lock_identity
        lock_identity(db, imo_number)
    candidates = [imo_number, *(f"IMO{sep}{imo_number}" for sep in ("", "-", ":", "."))]
    stored = func.upper(Vessel.imo_number)
    for separator in (" ", "\t", "\r", "\n"):
        stored = func.replace(stored, separator, "")
    matches = db.query(Vessel).filter(stored.in_(candidates)).limit(2).all()
    if len(matches) > 1:
        raise HTTPException(409, "Multiple vessel records match this IMO. A master review is required.")
    return matches[0] if matches else None


def _check_edit_revision(vessel, expected):
    from app.services.vessel_lifecycle import _aware_utc

    previous = _aware_utc(vessel.edit_revision) if vessel.edit_revision else None
    if expected is not None and _aware_utc(expected) != previous:
        raise HTTPException(409, "The vessel has changed. Reload its details before saving.")
    now = datetime.now(timezone.utc)
    vessel.updated_at = max(now, previous + timedelta(microseconds=1)) if previous else now


def _canonical_master_imo(value, current: Optional[str] = None) -> str:
    """D01-R01/G05: master writes use the same 7-digit check-digit IMO as
    company declarations. An edit that resubmits a stored legacy value
    unchanged is allowed (LEGACY-IMO: no forced remediation of old rows)."""
    if current is not None and value == current:
        return current
    from app.services.company_fleet_declarations import imo

    try:
        return imo(value)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


def _start_return_call(db: Session, vessel: Vessel, body, *, agent_id, agency_name):
    """Open a fresh port call for a vessel that has sailed and come back.

    The vessel master keeps its identity — same row, same id, same history. The
    voyage details belong to the new call and are refreshed from the request.

    Overlapping open calls are refused. Two live calls for one hull would split
    its crew, trips and reports across both with nothing to say which is
    current, so an agent who submits twice is told what is already open rather
    than quietly given a duplicate.
    """
    from app.services.historical_context import active_vessel_call, raw_open_vessel_call

    vessel = db.query(Vessel).filter_by(id=vessel.id).with_for_update().populate_existing().one()
    open_call = raw_open_vessel_call(db, vessel)
    if open_call is not None:
        started = open_call.started_at.strftime("%d %b %Y") if open_call.started_at else "an earlier date"
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"{vessel.name} (IMO {vessel.imo_number}) already has an open "
                f"port call at {open_call.port_name or 'this port'} since "
                f"{started}. Close that call before starting another."
            ),
        )

    # The previous voyage's crew list does not come back with the ship.
    #
    # Opening a call materialises an assignment for every manifest row the
    # vessel holds, which is right for a reassignment — same voyage, new agency,
    # same people aboard — and wrong for a return visit weeks later, when the
    # crew have rotated. MV JIM MING 82 came back and its new call arrived
    # carrying everyone from the two before it.
    #
    # Detach the old manifest without deleting it: historical assignments keep
    # their original manifest IDs and the next call starts with an empty roster.
    departed_manifest = db.query(VesselCrew).filter(
        VesselCrew.vessel_id == vessel.id
    ).all()
    for row in departed_manifest:
        row.vessel_id = None
    db.flush()
    # And the count cached beside them. total_crew reads the roster when there
    # is one and falls back to this number when there is not, so a cleared
    # manifest left the returning vessel reporting the crew of the call before
    # it: MV JIM MING 82 was onboarded with the crew field at zero and its
    # management row still read 23.
    _refresh_vessel_crew_count(db, vessel)

    vessel.name = body.name or vessel.name
    vessel.vessel_type = body.vessel_type or vessel.vessel_type
    vessel.berth_assignment = body.berth_assignment
    vessel.flag = body.flag or vessel.flag
    if agency_name:
        vessel.agency_name = agency_name
    vessel.eta = body.eta
    vessel.etd = body.etd
    # Reopening is what makes a call creatable again: active_vessel_call
    # refuses to manufacture one for a departed or unassigned vessel.
    vessel.agent_id = agent_id
    # A returning port call needs a newly authorized pass validity.
    vessel.shore_pass_valid_upto = None
    vessel.status = "Active"
    db.flush()

    active_vessel_call(db, vessel, allow_new_call=True, scheduled=True,
                       vessel_classification=body.vessel_classification,
                       operational_port_id=getattr(body, "operational_port_id", None))
    db.commit()
    db.refresh(vessel)
    return vessel


def _refuse_agent_class_override(db, vessel, classification):
    """Founder decision 3.2: an agent never overrides a class Super Admin set or corrected.

    Agents still classify the vessels and calls they onboard themselves.
    """
    from app.db.models.vessel_call import VesselCall
    from app.db.models.pricing_controls import PricingAuditLog
    latest = (db.query(VesselCall)
              .filter(VesselCall.vessel_id == vessel.id, VesselCall.vessel_classification.isnot(None))
              .order_by(VesselCall.id.desc()).first())
    recorded = latest.vessel_classification if latest else None
    # Super Admin's classification (onboarding, classify or correct) is logged per call.
    by_admin = latest is not None and db.query(PricingAuditLog.id).filter(
        PricingAuditLog.entity_type == "vessel_call_classification",
        PricingAuditLog.entity_id == latest.id).first() is not None
    if by_admin and recorded != classification:
        label = "Coastal" if recorded == "COASTAL" else "Foreign-going"
        raise HTTPException(409, f"This vessel is classified {label}. Ask Super Admin to change its classification.")


@router.post("/", response_model=VesselOut, status_code=status.HTTP_201_CREATED)
def create_vessel(body: ClassifiedVesselCreate, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    if current_user.role not in ["agent", "superadmin"]:
        raise HTTPException(status_code=403, detail="Not authorized to create vessels")
    
    if current_user.role == "agent":
        verified_agent_for_voyage(db, current_user.id)
    if body.vessel_classification not in ("COASTAL", "FOREIGN_GOING"):
        raise HTTPException(422, "Choose a vessel classification for this call.")
    resolved_agency = body.agency_name
    if not resolved_agency and current_user.role == "agent":
        if hasattr(current_user, "agent_profile") and current_user.agent_profile:
            resolved_agency = current_user.agent_profile.agency_name

    # A ship that comes back is the same ship. IMO identifies one canonical
    # vessel for its lifetime, so a return visit reuses that record and opens a
    # new port call against it — it does not create a second vessel, which the
    # unique IMO constraint would refuse anyway with a message that told the
    # agent nothing about why.
    body.imo_number = _canonical_master_imo(body.imo_number)
    returning = _vessel_by_imo(db, body.imo_number)
    if returning is not None:
        if current_user.role == "agent":
            _refuse_agent_class_override(db, returning, body.vessel_classification)
        return _start_return_call(
            db, returning, body,
            agent_id=current_user.id, agency_name=resolved_agency,
        )

    vessel = Vessel(
        agent_id=current_user.id,
        name=body.name,
        imo_number=body.imo_number,
        vessel_type=body.vessel_type,
        berth_assignment=body.berth_assignment,
        flag=body.flag,
        agency_name=resolved_agency,
        crew_count=0,
        eta=body.eta,
        etd=body.etd,
        status="Active"
    )
    db.add(vessel)
    try:
        db.flush()
        from app.services.historical_context import active_vessel_call

        active_vessel_call(db, vessel, scheduled=True, vessel_classification=body.vessel_classification)
        db.commit()
        db.refresh(vessel)
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=400, detail="Vessel IMO possibly already exists")
    
    if not vessel.agency_name and vessel.agent and hasattr(vessel.agent, "agent_profile") and vessel.agent.agent_profile:
        vessel.agency_name = vessel.agent.agent_profile.agency_name
    
    return vessel


def _correct_vessel_imo(db, vessel, proposed, body, actor):
    if proposed == vessel.imo_number:
        return
    from app.db.models.shipping_company import VesselRoleClaim, CompanyAuditEvent
    from app.services.company_fleet_identity import canonical_imo, lock_identity
    from app.services.company_fleet_declarations import imo
    try:
        original_key = imo(str(vessel.imo_number or "").strip().upper().removeprefix("IMO").lstrip(" -"))
    except ValueError:
        original_key = None
    # Use the same identity lock as claim admission before checking dependencies.
    for key in sorted({key for key in (original_key, proposed) if key}):
        lock_identity(db, key)
    dependent = db.query(VesselRoleClaim.id).filter(
        VesselRoleClaim.status.in_(["APPROVED", "AUTO_ACCEPTED", "REVOKED", "CORRECTED"]),
        or_(VesselRoleClaim.vessel_id == vessel.id,
            canonical_imo(func.regexp_replace(VesselRoleClaim.imo_number, "^IMO[ -]*", "", "i")) == original_key if original_key else False),
    ).first()
    if actor.role == "agent" and dependent:
        raise HTTPException(status_code=409, detail="Company-linked vessel identity requires Super Admin correction")
    if actor.role == "superadmin":
        reason = (body.correction_reason or "").strip()
        evidence = (body.evidence_reference or "").strip()
        if len(reason) < 10 or not evidence:
            raise HTTPException(status_code=422, detail="IMO correction requires a reason and evidence reference")
        db.add(CompanyAuditEvent(actor_user_id=actor.id, target_type="vessel", target_id=vessel.id,
            action="VESSEL_IMO_CORRECTED", before_state={"imo_number": vessel.imo_number},
            after_state={"imo_number": proposed}, reason=reason, evidence_reference=evidence))
    vessel.imo_number = proposed

@router.patch("/{vessel_id}", response_model=VesselOut)
def update_vessel(vessel_id: int, body: VesselIn, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    if current_user.role not in {"agent", "superadmin"}:
        raise HTTPException(status_code=403, detail="Only agents or superadmins can edit vessels")
    if getattr(body, "vessel_classification", None) is not None or "vessel_classification" in getattr(body, "model_fields_set", set()):
        raise HTTPException(403, "Use the dedicated Super Admin classification action.")
    vessel = db.query(Vessel).filter(Vessel.id == vessel_id).with_for_update().populate_existing().first()
    if not vessel:
        raise HTTPException(status_code=404, detail="Vessel not found")
    require_agent_vessel_port(db, current_user, vessel)
    
    if current_user.role == "agent" and vessel.agent_id != current_user.id:
        raise HTTPException(status_code=403, detail="Not authorized to edit this vessel")
        
    _check_edit_revision(vessel, body.expected_revision)
    proposed_imo = _canonical_master_imo(body.imo_number, vessel.imo_number)
    _correct_vessel_imo(db, vessel, proposed_imo, body, current_user)
    vessel.name = body.name
    vessel.vessel_type = body.vessel_type
    vessel.berth_assignment = body.berth_assignment
    vessel.flag = body.flag
    if body.agency_name is not None:
        vessel.agency_name = body.agency_name
    
    vessel.eta = body.eta
    vessel.etd = body.etd
    from app.services.historical_context import refresh_active_vessel_call

    refresh_active_vessel_call(db, vessel)
        
    try:
        db.commit()
        db.refresh(vessel)
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=400, detail="Vessel IMO possibly already exists")
        
    if not vessel.agency_name and vessel.agent and hasattr(vessel.agent, "agent_profile") and vessel.agent.agent_profile:
        vessel.agency_name = vessel.agent.agent_profile.agency_name

    return vessel

@router.get("/", response_model=List[VesselOut])
def get_vessels(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    if current_user.role != "agent":
        raise HTTPException(status_code=403, detail="Only agents can access their vessels")

    vessels = page_all(
        db.query(Vessel).filter(Vessel.agent_id == current_user.id),
        collection="routes_vessels.get_vessels.0",
        label="Vessels",
    )
    entitled = []
    for vessel in vessels:
        try:
            require_agent_vessel_port(db, current_user, vessel)
            entitled.append(vessel)
        except HTTPException as exc:
            if exc.status_code != 403:
                raise
    return vessel_rows_with_actuals(db, entitled)

@router.get("/public", response_model=List[VesselPublicOut])
def get_public_vessels(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    port_code: Optional[str] = None,
    port_id: Optional[int] = None,
):
    from app.db.models.port import Port
    from app.db.models.vessel_call import VesselCall
    from app.services.vessel_lifecycle import effective_vessel_status

    selected_port = None
    if port_code is not None or port_id is not None:
        from app.api.v1.routes_ports import require_crew_port
        selected_port = require_crew_port(db, port_id=port_id, port_value=port_code)

    # Where each vessel is. A vessel row carries no port of its own: the port
    # belongs to the call. The open call wins; a departed vessel keeps the port
    # of its last call so its crew can still find it.
    #
    # port_id is the reliable side; port_name is the legacy free string written
    # before the foreign key existed, and matches ports.code for current rows.
    calls = (
        db.query(VesselCall.vessel_id, Port.id, Port.code, Port.name, VesselCall.port_name)
        .outerjoin(Port, Port.id == VesselCall.port_id)
        .order_by(VesselCall.ended_at.is_(None).asc(), VesselCall.started_at.asc(), VesselCall.id.asc())
        .all()
    )
    # Ascending, so the newest open call, or else the newest closed one, is written last and wins.
    port_of = {vessel_id: (port_pk, code or legacy_name, name or legacy_name)
               for vessel_id, port_pk, code, name, legacy_name in calls}

    # Every vessel the platform knows, whoever onboarded it and wherever it is.
    #
    # This used to answer with the caller's port only, and only ships still
    # alongside. Both filters were doing authorisation's job badly: crew could
    # not find their vessel if an agent had not onboarded it, or if it had just
    # departed, and were stuck with nothing to select.
    #
    # Choosing a vessel here has never granted anything — the shore leave card
    # and every booking resolve through the crew assignment — so the list can
    # be honest about what exists and let that decide.
    #
    # Archived is still excluded: it means removed from operations, not sailed.
    vessel_query = db.query(Vessel)
    if selected_port is None:
        vessels = page_all(
            vessel_query,
            collection="routes_vessels.get_public_vessels.1",
            label="Public vessels",
        )
    else:
        # One port's list is complete: paging before the port filter hid vessels from crew.
        port_keys = {selected_port.canonical_key, canonical_port_key(selected_port.code),
                     canonical_port_key(selected_port.name)}
        at_port = [vessel_id for vessel_id, (port_pk, code, _name) in port_of.items()
                   if port_pk == selected_port.id
                   or (port_pk is None and code and canonical_port_key(code) in port_keys)]
        vessels = (vessel_query.options(selectinload(Vessel.calls)).filter(Vessel.id.in_(at_port))
                   .order_by(Vessel.name.asc(), Vessel.id.desc()).all())
    out = []
    for v in vessels:
        status = effective_vessel_status(v)
        if status == "Archived":
            continue
        _port_pk, vessel_port_code, vessel_port_name = port_of.get(v.id, (None, None, None))
        agency = v.agency_name
        if not agency and v.agent and hasattr(v.agent, "agent_profile") and v.agent.agent_profile:
            agency = v.agent.agent_profile.agency_name
        if not agency:
            agency = "Other"

        has_partnered = is_partnered_agency(agency)
        out.append(VesselPublicOut(
            id=v.id,
            name=v.name,
            agency_name=agency,
            has_partnered_agency=has_partnered,
            port_code=vessel_port_code,
            port_name=vessel_port_name,
            status=status,
        ))
    return out


@router.get("/history/calls")
def get_agent_vessel_call_history(
    limit: int = 100,
    offset: int = 0,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Departed/archived calls remain visible after a vessel leaves the roster."""
    if current_user.role != "agent":
        raise HTTPException(status_code=403, detail="Only agents can access vessel history")
    if not 1 <= limit <= 500 or offset < 0:
        raise HTTPException(status_code=422, detail="Invalid history pagination")

    from app.db.models.agent_profile import AgentProfile
    from app.db.models.cab_booking import CabBooking
    from app.db.models.crew_sos import CrewSos
    from app.db.models.incident import Incident
    from app.db.models.report_snapshot import ReportSnapshot
    from app.db.models.vessel_call import VesselCall
    from app.services.vessel_lifecycle import effective_vessel_status

    agency_id = db.query(AgentProfile.id).filter(
        AgentProfile.user_id == current_user.id
    ).scalar()
    if agency_id is None:
        return []

    calls = (
        db.query(VesselCall)
        .outerjoin(Vessel, VesselCall.vessel_id == Vessel.id)
        .filter(
            VesselCall.agency_id == agency_id,
            agent_call_port_filter(db, current_user),
            or_(
                VesselCall.ended_at.isnot(None),
                VesselCall.status.in_(["DEPARTED", "ARCHIVED", "REASSIGNED"]),
                and_(VesselCall.status.notin_(("SCHEDULED", "ARRIVED")), Vessel.etd <= func.now()),
            ),
        )
        .order_by(
            VesselCall.ended_at.is_(None),
            VesselCall.ended_at.desc(),
            VesselCall.id.desc(),
        )
        .offset(offset)
        .limit(limit)
        .all()
    )
    call_ids = [call.id for call in calls]

    def _counts(model):
        if not call_ids:
            return {}
        return dict(
            db.query(model.vessel_call_id, func.count(model.id))
            .filter(model.vessel_call_id.in_(call_ids))
            .group_by(model.vessel_call_id)
            .all()
        )

    trip_counts = _counts(CabBooking)
    incident_counts = _counts(Incident)
    sos_counts = _counts(CrewSos)
    report_counts = _counts(ReportSnapshot)
    output = []
    from app.services.port_time import call_port_timezone
    for call in calls:
        call_status = call.status
        if (
            call.ended_at is None
            and call.vessel is not None
            and effective_vessel_status(call.vessel) == "Departed"
        ):
            call_status = "DEPARTED"
        output.append({
            "vessel_call_id": call.id,
            "vessel_id": call.vessel_id,
            "vessel_name": call.vessel_name,
            "vessel_classification": call.vessel_classification,
            "imo_number": call.imo_number,
            "flag": call.flag,
            "port_name": call.port_name,
            "port_timezone": call_port_timezone(db, call),
            "eta": call.eta,
            "etd": call.etd,
            "started_at": call.started_at,
            "ended_at": call.ended_at,
            "status": call_status,
            "trip_count": trip_counts.get(call.id, 0),
            "incident_count": incident_counts.get(call.id, 0),
            "sos_count": sos_counts.get(call.id, 0),
            "report_count": report_counts.get(call.id, 0),
        })
    return output

@router.get("/{vessel_id}", response_model=VesselOut)
def get_vessel_details(vessel_id: int, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    vessel = db.query(Vessel).filter(Vessel.id == vessel_id, Vessel.agent_id == current_user.id).first()
    if not vessel:
        raise HTTPException(status_code=404, detail="Vessel not found")
    require_agent_vessel_port(db, current_user, vessel)
    return vessel_out(vessel)

@router.get("/{vessel_id}/crew", response_model=List[CrewMemberOut])
def get_crew_manifest(vessel_id: int, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    query = db.query(Vessel).filter(Vessel.id == vessel_id)
    if current_user.role == "agent":
        query = query.filter(Vessel.agent_id == current_user.id)
    elif current_user.role != "superadmin":
        raise HTTPException(status_code=403, detail="Only agents or superadmins can view crew manifests")
    vessel = query.first()
    if not vessel:
        raise HTTPException(status_code=404, detail="Vessel not found")
    require_agent_vessel_port(db, current_user, vessel)

    from app.services.crew_roster import roster
    from app.services.vessel_lifecycle import operational_call

    current = roster(vessel)
    call = operational_call(vessel)
    if not call or call.ended_at is not None:
        return _roster_members(db, current.manifest)
    linked = {row.vessel_crew_id: row for row in current.assignments}
    result = []
    for member in current.manifest:
        assignment = linked.get(member.id)
        result.append(CrewMemberOut.model_validate(member).model_copy(update={
            "reference": assignment.public_ref if assignment else None,
            "assignment_id": assignment.id if assignment else None,
            **({"status": "Mapped" if assignment.crew_profile_id else "Pending"} if assignment else {}),
        }))
    for row in current.joins:
        result.append(CrewMemberOut(
            id=None, assignment_id=row.id, name=row.crew_name, rank=row.rank or "",
            nationality=row.nationality, reference=row.public_ref,
            passport_number=row.passport_number, shore_pass_eligible=row.shore_pass_eligible,
            status="Mapped" if row.crew_profile_id else "Pending",
        ))
    return result


def _roster_members(db: Session, manifest: list[VesselCrew]) -> list[CrewMemberOut]:
    # The reference lives on the assignment, not the manifest row. One query
    # for the whole roster rather than one per crew member.
    #
    # Deliberately not restricted to open assignments: this screen shows the
    # manifest of a port call that may already have ended, and the reference is
    # that call's identifier. Filtering on ended_at left a departed vessel's
    # roster with no references at all. Most recent assignment wins where a
    # manifest row has served more than one call.
    refs = {}
    for crew_id, ref in (
        db.query(CrewAssignment.vessel_crew_id, CrewAssignment.public_ref)
        .filter(CrewAssignment.vessel_crew_id.in_([c.id for c in manifest] or [0]))
        .order_by(CrewAssignment.id.desc())
        .all()
    ):
        refs.setdefault(crew_id, ref)
    return [
        CrewMemberOut.model_validate(crew).model_copy(
            update={"reference": refs.get(crew.id)}
        )
        for crew in manifest
    ]

@router.post("/{vessel_id}/crew", response_model=CrewMemberOut, status_code=status.HTTP_201_CREATED)
def add_crew_member(vessel_id: int, body: CrewMemberIn, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    # Serialise additions for one vessel. This makes retries deterministic and
    # closes the check-then-insert race even before the database uniqueness
    # indexes are applied by the release migration.
    vessel = (
        db.query(Vessel)
        .filter(Vessel.id == vessel_id, Vessel.agent_id == current_user.id)
        .with_for_update()
        .first()
    )
    if not vessel:
        raise HTTPException(status_code=404, detail="Vessel not found")
    require_agent_vessel_port(db, current_user, vessel)
    
    agent_profile = current_user.agent_profile
    port = agent_profile.assigned_port if agent_profile else None
    
    name = " ".join((body.name or "").strip().split())
    if not name:
        raise HTTPException(status_code=422, detail="Crew name is required")
    try:
        passport_number = validate_passport_number(body.passport_number)
    except CrewIdentityConflict as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    try:
        nationality = normalize_nationality(body.nationality, strict=True)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if nationality is None:  # Strict normalization is expected to return ISO-2.
        raise HTTPException(status_code=422, detail="Nationality is required")
    generated_hpid = generate_hpid(passport_number, nationality, port)
    profile = _resolve_profile_or_queue_conflict(
        db,
        operation="MANUAL_ADD",
        vessel=vessel,
        passport_number=passport_number,
        nationality=nationality,
        name=name,
        rank=normalize_rank(body.rank),
        generated_hpid=generated_hpid,
    )

    proposed_identity = {
        "name": name,
        "rank": normalize_rank(body.rank),
        "nationality": nationality,
        "passport_number": passport_number,
        "generated_hpid": generated_hpid,
    }
    crew = _existing_manifest_or_queue_conflict(
        db,
        operation="MANUAL_ADD",
        vessel=vessel,
        passport_number=passport_number,
        generated_hpid=generated_hpid,
        proposed_identity=proposed_identity,
    )
    from types import SimpleNamespace
    from app.services import crew_movement
    from app.services.historical_context import active_vessel_call, signed_off_assignment, unexpired_eligibility

    already_active, previous = False, None
    call = active_vessel_call(db, vessel)
    if call is not None:
        active = crew_movement.assignment_on_call_for_passport(
            db, vessel_call_id=call.id, passport_number=passport_number, nationality=nationality)
        already_active = active is not None and active.movement_status == "ONBOARD" and (
            crew is None or active.vessel_crew_id == crew.id)
        if active is None and body.rejoin:
            previous = signed_off_assignment(db, call.id, SimpleNamespace(
                id=crew.id if crew else None, passport_number=passport_number, nationality=nationality))
    # Read before the manifest row, which the old membership shares, is changed.
    inherited = unexpired_eligibility(db, previous)
    if crew is not None:
        if not _same_manifest_identity(
            crew,
            name=name,
            nationality=nationality,
            passport_number=passport_number,
        ):
            message = (
                "This passport is already on the vessel with different identity "
                "details; update the existing member or reconcile the identity"
            )
            conflict = persist_identity_conflict(
                db,
                operation="MANUAL_ADD",
                vessel_id=vessel.id,
                passport_number=passport_number,
                proposed_identity=proposed_identity,
                message=message,
            )
            raise HTTPException(status_code=409, detail={
                "message": message,
                "identity_conflict_id": conflict.id,
                "status": conflict.status,
                "version": conflict.version,
            })
        # Mapping is server-owned and may legitimately change from Pending to
        # Mapped after the crew member creates an account.
        crew.status = "Mapped" if profile else "Pending"
        if body.shore_pass_eligible is not None and "shore_pass_eligible" in body.model_fields_set:
            crew.shore_pass_eligible = body.shore_pass_eligible
        if body.shore_pass_valid_upto is not None:
            crew.shore_pass_valid_upto = body.shore_pass_valid_upto
    else:
        crew = VesselCrew(
            vessel_id=vessel.id,
            name=name,
            rank=normalize_rank(body.rank) or "other",
            nationality=nationality,
            # A registered account's stable HPID wins over a newly derived HPID.
            hp_id=(profile.hpid if profile and profile.hpid else generated_hpid),
            passport_number=passport_number,
            status="Mapped" if profile else "Pending",
            shore_pass_eligible=(
                body.shore_pass_eligible
                if body.shore_pass_eligible is not None
                else False
            ),
            shore_pass_valid_upto=body.shore_pass_valid_upto,
        )
        db.add(crew)
        db.flush()

    agency_name = vessel.agency_name
    if not agency_name and vessel.agent and hasattr(vessel.agent, "agent_profile") and vessel.agent.agent_profile:
        agency_name = vessel.agent.agent_profile.agency_name
    if previous is not None and "shore_pass_eligible" not in body.model_fields_set:
        crew.shore_pass_eligible = inherited
    assignment = _assignment_for_added_crew(db, vessel, crew, profile=profile, rejoin=previous is not None)
    if previous is not None:
        crew_movement._audit_movement(db, assignment, current_user, "SIGN_ON", assignment.signed_on_at)
    assignment.shore_pass_eligible = bool(crew.shore_pass_eligible)
    _ensure_crew_shore_pass(
        db,
        vessel=vessel,
        assignment=assignment,
        profile=profile,
        port=port,
        agency_name=agency_name,
    )

    _refresh_vessel_crew_count(db, vessel)
    db.commit()
    db.refresh(crew)
    return _roster_members(db, [crew])[0].model_copy(update={"already_active": already_active, "assignment_id": assignment.id})

@router.patch("/{vessel_id}/crew/{crew_id}/eligibility", response_model=CrewMemberOut)
def update_crew_eligibility(
    vessel_id: int, 
    crew_id: int, 
    body: EligibilityUpdateIn, 
    current_user: User = Depends(get_current_user), 
    db: Session = Depends(get_db)
):
    if current_user.role == "agent":
        vessel = db.query(Vessel).filter(Vessel.id == vessel_id, Vessel.agent_id == current_user.id).first()
        if not vessel:
            raise HTTPException(status_code=404, detail="Vessel not found or unauthorized")
    elif current_user.role == "superadmin":
        vessel = db.query(Vessel).filter(Vessel.id == vessel_id).first()
        if not vessel:
            raise HTTPException(status_code=404, detail="Vessel not found")
    else:
        raise HTTPException(status_code=403, detail="Only agents or superadmins can toggle eligibility")

    require_agent_vessel_port(db, current_user, vessel)
    crew = db.query(VesselCrew).filter(VesselCrew.id == crew_id, VesselCrew.vessel_id == vessel.id).first()
    if not crew:
        raise HTTPException(status_code=404, detail="Crew member not found on this vessel")
    
    crew.shore_pass_eligible = body.shore_pass_eligible
    _sync_assignment_eligibility(db, vessel, crew)
    db.commit()
    db.refresh(crew)
    return _roster_members(db, [crew])[0]

class ShorePassValidityIn(BaseModel):
    shore_pass_valid_upto: Optional[datetime] = None
    # False leaves crew who already have their own date untouched, so a
    # deliberate individual override is not silently undone.
    apply_to_all: bool = True


class ShorePassValidityOut(BaseModel):
    vessel_id: int
    shore_pass_valid_upto: Optional[datetime] = None
    crew_updated: int


class RosterUnlinkOut(BaseModel):
    action: str
    vessel_id: int
    crew_id: Optional[int] = None


@router.patch("/{vessel_id}/shore-pass-validity", response_model=ShorePassValidityOut)
def set_vessel_shore_pass_validity(
    vessel_id: int,
    body: ShorePassValidityIn,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Set one shore-pass expiry for the whole crew of this vessel.

    The date belongs to the port call, not to each person, so it is stored on
    the vessel and pushed down to the crew manifest. Individuals can still be
    given a different date afterwards through the per-crew endpoint; that
    override survives until the master date is applied again.
    """
    if current_user.role == "agent":
        vessel = db.query(Vessel).filter(
            Vessel.id == vessel_id, Vessel.agent_id == current_user.id
        ).first()
        if not vessel:
            raise HTTPException(status_code=404, detail="Vessel not found or unauthorized")
    elif current_user.role == "superadmin":
        vessel = db.query(Vessel).filter(Vessel.id == vessel_id).first()
        if not vessel:
            raise HTTPException(status_code=404, detail="Vessel not found")
    else:
        raise HTTPException(
            status_code=403,
            detail="Only agents or superadmins can set shore pass validity",
        )

    require_agent_vessel_port(db, current_user, vessel)
    vessel.shore_pass_valid_upto = body.shore_pass_valid_upto

    crew_query = db.query(VesselCrew).filter(VesselCrew.vessel_id == vessel.id)
    if not body.apply_to_all:
        crew_query = crew_query.filter(VesselCrew.shore_pass_valid_upto.is_(None))

    crew_updated = crew_query.update(
        {VesselCrew.shore_pass_valid_upto: body.shore_pass_valid_upto},
        synchronize_session=False,
    )
    db.commit()

    return ShorePassValidityOut(
        vessel_id=vessel.id,
        shore_pass_valid_upto=body.shore_pass_valid_upto,
        crew_updated=crew_updated or 0,
    )


class CrewMemberUpdate(BaseModel):
    name: Optional[str] = None
    rank: Optional[str] = None
    nationality: Optional[str] = None
    passport_number: Optional[str] = None
    shore_pass_eligible: Optional[bool] = None
    shore_pass_valid_upto: Optional[datetime] = None

def _editable_vessel(db: Session, vessel_id: int, user: User) -> Vessel:
    if user.role not in {"agent", "superadmin"}:
        raise HTTPException(status_code=403, detail="Only agents or superadmins can update crew members")
    query = db.query(Vessel).filter(Vessel.id == vessel_id)
    if user.role == "agent":
        query = query.filter(Vessel.agent_id == user.id)
    vessel = query.with_for_update().first()
    if not vessel:
        raise HTTPException(status_code=404, detail="Vessel not found or unauthorized")
    require_agent_vessel_port(db, user, vessel)
    return vessel


def _edit_crew(db: Session, vessel: Vessel, body: CrewMemberUpdate, actor: User,
               crew: Optional[VesselCrew], assignment: Optional[CrewAssignment]) -> None:
    """Apply one edit to a manifest row and its active membership together."""
    current = crew or assignment
    passport, nationality = current.passport_number, current.nationality
    if body.nationality is not None:
        try:
            nationality = normalize_nationality(body.nationality, strict=True)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
    if body.passport_number is not None and (
        normalize_passport_number(body.passport_number) != normalize_passport_number(passport)
    ):
        try:
            passport = validate_passport_number(body.passport_number)
        except CrewIdentityConflict as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
    # Compared with the membership too, so re-saving repairs a row an older edit left behind.
    changed = any(
        normalize_passport_number(row.passport_number) != normalize_passport_number(passport)
        or normalize_nationality(row.nationality, strict=False) != normalize_nationality(nationality, strict=False)
        for row in (crew, assignment) if row is not None
    )
    if changed:
        _correct_identity(db, vessel, crew, assignment, passport, nationality, body.name, actor)

    rows = [row for row in (crew, assignment) if row is not None]
    name = " ".join((body.name or "").split())
    for row in rows:
        if name:
            setattr(row, "name" if row is crew else "crew_name", name)
        if body.rank is not None:
            row.rank = normalize_rank(body.rank) or row.rank
        if body.shore_pass_eligible is not None:
            row.shore_pass_eligible = body.shore_pass_eligible
    if body.shore_pass_valid_upto is not None:
        if crew is None:
            raise HTTPException(422, "Set the vessel's shore-pass date; incoming crew get their own date after sign-on.")
        crew.shore_pass_valid_upto = body.shore_pass_valid_upto


def _correct_identity(db, vessel, crew, assignment, passport, nationality, name, actor) -> None:
    from app.db.models.shipping_company import CompanyAuditEvent
    from app.services.historical_context import active_vessel_call

    current = crew or assignment
    name = name or (crew.name if crew is not None else assignment.crew_name)
    key = normalize_passport_number(passport)
    if not key:
        raise HTTPException(422, "Enter the passport number")

    def same_person(row):
        return (row is not None and normalize_passport_number(row.passport_number) == key
                and normalize_nationality(row.nationality, strict=False) == normalize_nationality(nationality, strict=False))

    call = assignment.vessel_call if assignment is not None else active_vessel_call(db, vessel)
    call_rows = db.query(CrewAssignment).filter(CrewAssignment.vessel_call_id == call.id).all() if call else []
    other = [row for row in call_rows if row is not assignment and same_person(row)]
    if any(row.ended_at is None for row in other):
        raise _add_crew_conflict("This passport is already on this vessel's active crew list. No change was made.")
    if any(row.signed_off_at is not None for row in other):
        raise _add_crew_conflict(
            "This passport belongs to someone who signed off from this port call. "
            "Remove this entry, then add the correct passport and choose Add back.")
    if any(row is not crew and same_person(row) for row in db.query(VesselCrew).filter(VesselCrew.vessel_id == vessel.id)):
        raise _add_crew_conflict("Another entry on this vessel already has this passport. No change was made.")

    profile = _resolve_profile_or_queue_conflict(
        db, operation="CREW_EDIT", vessel=vessel, passport_number=key, nationality=nationality,
        name=name, rank=current.rank, generated_hpid=None,
    )
    linked = assignment.crew_profile_id if assignment is not None else None
    if linked is not None and (profile is None or profile.id != linked):
        message = ("This crew entry is linked to a registered HeyPorts account with a different passport. "
                   "It was sent to HeyPorts for review; no change was made.")
        persist_identity_conflict(
            db, operation="CREW_EDIT", vessel_id=vessel.id, passport_number=key, message=message,
            proposed_identity={"name": name, "rank": current.rank, "nationality": nationality, "passport_number": key})
        raise _add_crew_conflict(message)
    if profile is not None and any(
        row.ended_at is None and row.crew_profile_id == profile.id for row in call_rows if row is not assignment
    ):
        raise _add_crew_conflict("This crew account is already on this vessel's active crew list. No change was made.")

    before = {"passport_number": current.passport_number, "nationality": current.nationality, "crew_profile_id": linked}
    for row in (crew, assignment):
        if row is not None:
            row.passport_number, row.nationality = key, nationality
    if crew is not None:
        crew.status = "Mapped" if profile else "Pending"
    if assignment is not None and profile is not None:
        assignment.crew_profile_id = profile.id
        db.query(ShorePass).filter(
            ShorePass.crew_assignment_id == assignment.id, ShorePass.crew_profile_id.is_(None),
        ).update({ShorePass.crew_profile_id: profile.id}, synchronize_session="fetch")
    db.add(CompanyAuditEvent(
        actor_user_id=actor.id, action="CREW_IDENTITY_CORRECTED",
        target_type="crew_assignment" if assignment is not None else "vessel_crew",
        target_id=(assignment or crew).id, before_state=before, reason="Crew details edited in Vessel Management",
        after_state={"passport_number": key, "nationality": nationality,
                     "crew_profile_id": profile.id if profile else None}))


def _manifest_row_for_join(db: Session, vessel: Vessel, assignment: CrewAssignment) -> VesselCrew:
    """Give a signed-on person the manifest row Vessel Management edits.

    The row is linked to the existing membership, so the person, their reference
    and the crew count stay the same.
    """
    passport = normalize_passport_number(assignment.passport_number)
    nationality = normalize_nationality(assignment.nationality, strict=False)
    crew = next((row for row in db.query(VesselCrew).filter(VesselCrew.vessel_id == vessel.id)
                 if passport and normalize_passport_number(row.passport_number) == passport
                 and normalize_nationality(row.nationality, strict=False) == nationality), None)
    if crew is None:
        crew = VesselCrew(vessel_id=vessel.id, hp_id=assignment.hpid, passport_number=assignment.passport_number)
        db.add(crew)
    crew.name, crew.rank, crew.nationality = assignment.crew_name, assignment.rank or "other", assignment.nationality
    crew.shore_pass_eligible = bool(assignment.shore_pass_eligible)
    crew.status = "Mapped" if assignment.crew_profile_id else "Pending"
    db.flush()
    assignment.vessel_crew_id = crew.id
    db.flush()
    return crew


def _commit_crew_edit(db: Session) -> None:
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise _add_crew_conflict("This crew list changed while you were editing. Refresh and try again.") from exc


@router.patch("/{vessel_id}/crew/assignments/{assignment_id}", response_model=CrewMemberOut)
def update_assigned_crew(
    vessel_id: int,
    assignment_id: int,
    body: CrewMemberUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Edit crew who came through sign-on and have no manifest row yet."""
    from app.services.historical_context import active_vessel_call

    vessel = _editable_vessel(db, vessel_id, current_user)
    call = active_vessel_call(db, vessel, create=False)
    assignment = db.query(CrewAssignment).filter(
        CrewAssignment.id == assignment_id,
        CrewAssignment.vessel_call_id == (call.id if call else None),
        CrewAssignment.ended_at.is_(None),
    ).with_for_update().first()
    if assignment is None or assignment.movement_status not in {"INCOMING", "ONBOARD"}:
        raise HTTPException(status_code=404, detail="Crew member not found on this vessel's current port call")
    crew = assignment.vessel_crew
    if crew is None and assignment.movement_status == "ONBOARD":
        crew = _manifest_row_for_join(db, vessel, assignment)
    _edit_crew(db, vessel, body, current_user, crew, assignment)
    _refresh_vessel_crew_count(db, vessel)
    _commit_crew_edit(db)
    return CrewMemberOut(
        id=crew.id if crew else None, assignment_id=assignment.id, name=assignment.crew_name,
        rank=assignment.rank or "", nationality=assignment.nationality, reference=assignment.public_ref,
        passport_number=assignment.passport_number, shore_pass_eligible=assignment.shore_pass_eligible,
        shore_pass_valid_upto=crew.shore_pass_valid_upto if crew else None,
        status="Mapped" if assignment.crew_profile_id else "Pending",
    )


@router.patch("/{vessel_id}/crew/{crew_id}", response_model=CrewMemberOut)
def update_crew_member(
    vessel_id: int,
    crew_id: int,
    body: CrewMemberUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    vessel = _editable_vessel(db, vessel_id, current_user)
    crew = db.query(VesselCrew).filter(VesselCrew.id == crew_id, VesselCrew.vessel_id == vessel.id).first()
    if not crew:
        raise HTTPException(status_code=404, detail="Crew member not found on this vessel")
    assignment = _open_assignment_of(db, vessel, crew)
    _edit_crew(db, vessel, body, current_user, crew, assignment)
    _commit_crew_edit(db)
    db.refresh(crew)
    return _roster_members(db, [crew])[0].model_copy(update={"assignment_id": assignment.id if assignment else None})


@router.post("/{vessel_id}/departure")
def record_departure(vessel_id: int, body: DepartureIn, current_user: User = Depends(get_current_user),
                     db: Session = Depends(get_db)):
    """The vessel's own agent confirms it has sailed; this, not ETD, ends the port call."""
    from app.services.vessel_lifecycle import operational_call

    if current_user.role != "agent":
        raise HTTPException(status_code=403, detail="Only the vessel's agent can record departure here")
    call = operational_call(_agent_vessel_or_404(db, vessel_id, current_user))
    if call is None:
        raise HTTPException(status_code=409, detail="This vessel has no port call.")
    return record_actual(db, call.id, CallActualIn(event="ATD", **body.model_dump()), current_user)


@router.delete("/{vessel_id}/assignment", response_model=RosterUnlinkOut)
def unlink_vessel_from_agent(
    vessel_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Remove a vessel from an agent roster without deleting platform data."""
    if current_user.role != "agent":
        raise HTTPException(status_code=403, detail="Only agents can remove vessel assignments")

    vessel = db.query(Vessel).filter(
        Vessel.id == vessel_id,
        Vessel.agent_id == current_user.id,
    ).first()
    if not vessel:
        # Missing and somebody else's vessel are intentionally indistinguishable.
        raise HTTPException(status_code=404, detail="Vessel not found")
    require_agent_vessel_port(db, current_user, vessel)

    from app.db.models.agent_roster_event import AgentRosterEvent
    from app.services.historical_context import finish_vessel_call

    finish_vessel_call(db, vessel, status="ARCHIVED")
    db.add(AgentRosterEvent(
        actor_user_id=current_user.id,
        vessel_id=vessel.id,
        action="VESSEL_UNLINKED",
        subject_name=vessel.name,
    ))
    vessel.agent_id = None
    vessel.status = "Archived"
    db.commit()
    return RosterUnlinkOut(action="vessel_unlinked", vessel_id=vessel.id)


@router.delete("/{vessel_id}/crew/{crew_id}", response_model=RosterUnlinkOut)
def unlink_crew_from_vessel(
    vessel_id: int,
    crew_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Remove one manifest association while preserving account and history."""
    if current_user.role == "agent":
        vessel = (
            db.query(Vessel)
            .filter(Vessel.id == vessel_id, Vessel.agent_id == current_user.id)
            .with_for_update()
            .first()
        )
    elif current_user.role == "superadmin":
        vessel = (
            db.query(Vessel)
            .filter(Vessel.id == vessel_id)
            .with_for_update()
            .first()
        )
    else:
        raise HTTPException(
            status_code=403, detail="Only agents or superadmins can remove crew"
        )
    if not vessel:
        raise HTTPException(status_code=404, detail="Vessel not found")
    require_agent_vessel_port(db, current_user, vessel)

    crew = db.query(VesselCrew).filter(
        VesselCrew.id == crew_id,
        VesselCrew.vessel_id == vessel.id,
    ).first()
    if not crew:
        raise HTTPException(status_code=404, detail="Crew member not found")

    from app.db.models.agent_roster_event import AgentRosterEvent
    from app.services.historical_context import end_manifest_assignment

    db.add(AgentRosterEvent(
        actor_user_id=current_user.id,
        vessel_id=vessel.id,
        crew_manifest_id=crew.id,
        action="CREW_UNLINKED",
        subject_name=crew.name,
        subject_hpid=crew.hp_id,
    ))
    end_manifest_assignment(db, crew)
    crew.vessel_id = None
    _refresh_vessel_crew_count(db, vessel)
    db.commit()
    return RosterUnlinkOut(
        action="crew_unlinked", vessel_id=vessel.id, crew_id=crew_id
    )
