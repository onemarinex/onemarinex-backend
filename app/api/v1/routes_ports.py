from app.services.collection_pages import page_all
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session
from typing import List, Optional
import json

def safe_parse_json(val, default_val):
    if isinstance(val, list) or isinstance(val, dict):
        return val
    if isinstance(val, str):
        try:
            import json
            return json.loads(val)
        except Exception:
            pass
    return default_val

from pydantic import BaseModel, EmailStr, Field

from app.db.session import get_db
from app.db.models.user import User
from app.db.models.port import Port
from app.db.models.port_rule import PortRule
from app.db.models.port_service_request import PortServiceRequest
from app.api.v1.routes_auth import get_current_user, get_current_user_optional
from app.services.port_time import (
    minutes_from_hhmm,
    port_clock_snapshot,
    validate_timezone_name,
    strict_port_timezone,
)
from app.services.port_identity import canonical_port_key, matching_port_values

router = APIRouter()

def _clock_for_port(db, port_name):
    zone = strict_port_timezone(db, port_name=port_name)
    if not zone:
        raise HTTPException(409, "Configure this port's time zone before using its clock.")
    return port_clock_snapshot(port_name, zone)


class ServiceRequestIn(BaseModel):
    email: Optional[str] = None

class ServiceRequestOut(BaseModel):
    id: int
    port_code: str
    email: Optional[str]
    request_type: str

    class Config:
        from_attributes = True


class RuleItem(BaseModel):
    title: str = Field(min_length=1, max_length=160)
    description: str = Field(min_length=1, max_length=5000)
    icon_type: str # e.g., 'time', 'policy', 'doc', 'alert'

class PortRulesIn(BaseModel):
    rules: Optional[List[RuleItem]] = None
    opening_time: Optional[str] = None
    closing_time: Optional[str] = None
    working_days: Optional[List[str]] = None
    timezone: Optional[str] = None
    advance_booking_buffer_minutes: Optional[int] = None
    contact_email: Optional[EmailStr] = None
    helpline_number: Optional[str] = None

class PortRulesOut(BaseModel):
    port_name: str
    rules: List[RuleItem]
    port_rules: List[RuleItem] = Field(default_factory=list)
    opening_time: Optional[str] = None
    closing_time: Optional[str] = None
    working_days: Optional[List[str]] = None
    timezone: str
    server_time: str
    port_date: str
    port_time: str
    port_day: str
    advance_booking_buffer_minutes: Optional[int] = 30
    contact_email: Optional[str] = None
    helpline_number: Optional[str] = None

    class Config:
        from_attributes = True

class PortOut(BaseModel):
    id: int
    name: str
    code: str
    timezone: Optional[str] = None
    # PM-05: crew selectors show only ports the backend publishes to crew.
    crew_available: bool = False

    class Config:
        from_attributes = True


# PM-06: the one port crew could see before the registry had a publication flag.
LEGACY_CREW_PORT_KEY = "visakhapatnam"


def crew_available(port: Port, zone: Optional[str]) -> bool:
    """Active, crew-published and with a verified zone (PM-04/PM-06).

    shortcut: NULL crew_visible keeps the pre-registry Visakhapatnam-only
    exposure; drop the fallback once the owner materialises the flag.
    """
    visible = port.crew_visible
    if visible is None:
        visible = (port.canonical_key or canonical_port_key(port.name)) == LEGACY_CREW_PORT_KEY
    return bool(port.is_active and visible and zone)


def require_crew_port(db: Session, port_id: Optional[int] = None, port_value: Optional[str] = None) -> Port:
    """F06-05: crew-scoped catalogs need one crew-available port, never all ports.

    Missing context is 422, an unknown port 404 and a hidden, inactive or
    zone-less port 409, so a stale selector cannot fall back to another port.
    """
    port = None
    if port_id is not None:
        port = db.get(Port, port_id)
    elif port_value and port_value.strip():
        value = port_value.strip()
        port = db.get(Port, int(value)) if value.isdigit() else None
        if port is None:
            key = canonical_port_key(value)
            port = db.query(Port).filter(Port.canonical_key == key).first() if key else None
    else:
        raise HTTPException(status_code=422, detail="Select your current port first.")
    if port is None:
        raise HTTPException(status_code=404, detail="Port not found.")
    if not crew_available(port, strict_port_timezone(db, port_id=port.id)):
        raise HTTPException(status_code=409, detail="This port is not available to crew. Select your current port again.")
    return port


def _rule_candidates(db: Session, value: str) -> list[str]:
    return matching_port_values(db.query(Port).all(), value)


def _validate_support_number(value: Optional[str]) -> Optional[str]:
    cleaned = str(value or "").strip()
    if not cleaned:
        return None
    compact = "".join(ch for ch in cleaned if ch.isdigit())
    known_placeholders = {
        "9118004251234",
        "919876542064",
        "9198765403251",
        "919876543251",
    }
    if compact in known_placeholders or "HEYPORTS" in cleaned.upper():
        raise HTTPException(status_code=422, detail="Replace the placeholder with a verified support number")
    if len(compact) < 7 or len(compact) > 15:
        raise HTTPException(status_code=422, detail="Support number must contain 7 to 15 digits")
    return cleaned


@router.get("/quality-report")
def port_quality_report(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    if current_user.role != "superadmin":
        raise HTTPException(status_code=403, detail="Superadmin access required")
    ports = db.query(Port).all()
    rules = db.query(PortRule).all()
    groups = {}
    for port in ports:
        for key in {port.canonical_key, canonical_port_key(port.code), canonical_port_key(port.name)}:
            if key:
                groups.setdefault(key, {})[port.id] = port
    duplicates = {tuple(sorted(group)): list(group.values()) for group in groups.values() if len(group) > 1}
    missing_contacts = []
    for port in ports:
        if not port.is_active:
            continue
        candidates = matching_port_values(ports, port.code)
        rule = next((item for item in rules if item.port_name in candidates), None)
        if not rule or not rule.helpline_number or not rule.contact_email:
            missing_contacts.append({
                "port_id": port.id,
                "name": port.name,
                "missing_helpline": not bool(rule and rule.helpline_number),
                "missing_email": not bool(rule and rule.contact_email),
            })
    return {
        "missing_support_contacts": missing_contacts,
        "duplicate_port_groups": [
            [{"id": p.id, "name": p.name, "code": p.code} for p in group]
            for group in duplicates.values()
        ],
        "unknown_timezones": [
            {"port_id": port.id, "name": port.name, "code": port.code,
             "quality": "TIMEZONE_UNVERIFIED"}
            for port in ports if strict_port_timezone(db, port_id=port.id) is None
        ],
    }

@router.get("/", response_model=List[PortOut])
def get_ports(db: Session = Depends(get_db)):
    """Get list of active ports"""
    ports = page_all(
        db.query(Port).filter(Port.is_active == True),
        collection="routes_ports.get_ports.0",
        label="Ports",
    )
    output = []
    for port in ports:
        zone = strict_port_timezone(db, port_id=port.id)
        output.append({"id": port.id, "name": port.name, "code": port.code,
                       "timezone": zone, "crew_available": crew_available(port, zone)})
    return output


class RegistryPortIn(BaseModel):
    model_config = {"str_strip_whitespace": True}
    name: str = Field(min_length=2, max_length=255)
    timezone: str = Field(min_length=1, max_length=64)
    country_code: str = Field(pattern="^[A-Z]{2}$")
    evidence_reference: str = Field(min_length=5, max_length=255)
    is_active: bool = False


class RegistryPortPatch(BaseModel):
    model_config = {"str_strip_whitespace": True}
    evidence_reference: str = Field(min_length=5, max_length=255)
    name: Optional[str] = Field(default=None, min_length=2, max_length=255)
    timezone: Optional[str] = Field(default=None, min_length=1, max_length=64)
    country_code: Optional[str] = Field(default=None, pattern="^[A-Z]{2}$")
    is_active: Optional[bool] = None
    crew_visible: Optional[bool] = None


def _require_superadmin(user: User) -> None:
    if user.role != "superadmin":
        raise HTTPException(status_code=403, detail="Superadmin access required")


def _port_rule(db: Session, port: Port) -> Optional[PortRule]:
    return db.query(PortRule).filter(
        PortRule.port_name.in_(matching_port_values(db.query(Port).all(), port.code))
    ).first()


def _registry_row(db: Session, port: Port) -> dict:
    from app.db.models.port_geography import PortGeography

    zone = strict_port_timezone(db, port_id=port.id)
    rule = _port_rule(db, port)
    geography = db.get(PortGeography, port.id)
    return {
        "id": port.id, "name": port.name, "code": port.code,
        "is_active": bool(port.is_active), "crew_visible": port.crew_visible,
        "crew_available": crew_available(port, zone), "timezone": zone,
        "configured_timezone": rule.timezone if rule else None,
        "country_code": geography.country_code if geography else None,
    }


def _record_port_change(db: Session, port: Port, actor: User, action: str, before, after, evidence: str) -> None:
    from app.db.models.shipping_company import CompanyAuditEvent

    db.add(CompanyAuditEvent(actor_user_id=actor.id, target_type="port", target_id=port.id,
                             action=action, before_state=before, after_state=after,
                             evidence_reference=evidence))


def _apply_zone_and_country(db: Session, port: Port, actor: User, timezone, country_code, evidence) -> None:
    from app.db.models.port_geography import PortGeography

    if timezone is not None:
        try:
            timezone = validate_timezone_name(timezone)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc))
        aliases = db.query(PortRule).filter(PortRule.port_name.in_(_rule_candidates(db, port.code))).all()
        rule = aliases[0] if aliases else None
        if rule is None:
            db.add(PortRule(port_name=port.code, rules=[], timezone=timezone))
        else:
            for alias in aliases:
                alias.timezone = timezone
    if country_code is not None:
        geography = db.get(PortGeography, port.id)
        if geography is None:
            geography = PortGeography(port_id=port.id)
            db.add(geography)
        geography.country_code = country_code
        geography.evidence_reference = evidence
        geography.updated_by_user_id = actor.id


@router.get("/registry")
def list_port_registry(db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    """Every port, including inactive, crew-hidden and no-call ports (PM-02)."""
    _require_superadmin(current_user)
    return [_registry_row(db, port) for port in db.query(Port).order_by(Port.name, Port.id).all()]


@router.post("/registry", status_code=201)
def create_registry_port(body: RegistryPortIn, db: Session = Depends(get_db),
                         current_user: User = Depends(get_current_user)):
    """A new port is crew-hidden until a Super Admin publishes it (PM-06)."""
    _require_superadmin(current_user)
    key = canonical_port_key(body.name)
    if not key:
        raise HTTPException(status_code=422, detail="Enter a port name with letters or digits.")
    if any(key in {other.canonical_key, canonical_port_key(other.code), canonical_port_key(other.name)}
           for other in db.query(Port)):
        raise HTTPException(status_code=409, detail="A port with this identity already exists.")
    port = Port(name=body.name, code=body.name, is_active=body.is_active, crew_visible=False)
    db.add(port)
    db.flush()
    _apply_zone_and_country(db, port, current_user, body.timezone, body.country_code, body.evidence_reference)
    db.flush()
    row = _registry_row(db, port)
    _record_port_change(db, port, current_user, "port_created", None, row, body.evidence_reference)
    db.commit()
    return row


@router.patch("/registry/{port_id}")
def update_registry_port(port_id: int, body: RegistryPortPatch, db: Session = Depends(get_db),
                         current_user: User = Depends(get_current_user)):
    """Edit, activate/deactivate and publish/hide by stable ID; nothing is deleted (PM-07)."""
    _require_superadmin(current_user)
    port = db.query(Port).filter(Port.id == port_id).with_for_update().first()
    if port is None:
        raise HTTPException(status_code=404, detail="Port not found.")
    before = _registry_row(db, port)
    if body.name is not None and body.name != port.name:
        if not canonical_port_key(body.name):
            raise HTTPException(status_code=422, detail="Enter a port name with letters or digits.")
        display_key = canonical_port_key(body.name)
        duplicate = any(display_key in {other.canonical_key, canonical_port_key(other.code), canonical_port_key(other.name)}
                        for other in db.query(Port).filter(Port.id != port.id))
        if duplicate:
            raise HTTPException(status_code=409, detail="A port with this display name already exists.")
        port.name = body.name
    if body.is_active is not None:
        port.is_active = body.is_active
    _apply_zone_and_country(db, port, current_user, body.timezone, body.country_code, body.evidence_reference)
    db.flush()
    if body.crew_visible is not None:
        if body.crew_visible and not (port.is_active and strict_port_timezone(db, port_id=port.id)):
            raise HTTPException(status_code=409, detail="Activate the port and record its time zone before publishing it to crew.")
        port.crew_visible = body.crew_visible
    db.flush()
    after = _registry_row(db, port)
    _record_port_change(db, port, current_user, "port_updated", before, after, body.evidence_reference)
    db.commit()
    return after

def _visible_rules(
    db: Session,
    viewer,
    port_rules: list,
    *,
    crew_assignment_id: Optional[int] = None,
    port_name: Optional[str] = None,
) -> list:
    """The rules this reader should see.

    Three different answers, because two different people own rules here:

    - an **agent** gets only their agency's, because this is also what the
      editor loads. Handing them the port's rules too would mean saving swept
      the superadmin's wording into their agency and showed it back as theirs.
    - **crew** get the port's rules *and* their agency's — both genuinely apply
      to them, and neither can overwrite the other.
    - anyone else, signed in or not, gets the port's rules alone.
    """
    if viewer is not None and viewer.role == "agent":
        return _agency_rules_for(db, viewer, port_name=port_name)
    return list(port_rules) + _agency_rules_for(
        db, viewer, crew_assignment_id=crew_assignment_id, port_name=port_name
    )


def _same_port(db: Session, left: Optional[str], right: Optional[str]) -> bool:
    if not left or not right:
        return False
    ports = db.query(Port).all()
    left_key, right_key = canonical_port_key(left), canonical_port_key(right)
    left_ids = {port.id for port in ports if left_key in {
        port.canonical_key, canonical_port_key(port.code), canonical_port_key(port.name)}}
    right_ids = {port.id for port in ports if right_key in {
        port.canonical_key, canonical_port_key(port.code), canonical_port_key(port.name)}}
    if left_ids or right_ids:
        return len(left_ids) == len(right_ids) == 1 and left_ids == right_ids
    return left_key == right_key


def _agency_rules_for(
    db: Session, viewer, *, crew_assignment_id: Optional[int] = None, port_name: Optional[str] = None
) -> list:
    """Rules authored by the agency responsible for `viewer`.

    Empty for everyone else — these belong to one agency, not to the port.
    """
    if viewer is None:
        return []

    if viewer.role == "agent":
        profile = getattr(viewer, "agent_profile", None)
        if profile is None or not _same_port(db, port_name, profile.assigned_port):
            return []
        return safe_parse_json(getattr(profile, "agency_rules", None), [])

    if viewer.role == "crew":
        from app.db.models.agent_profile import AgentProfile
        from app.db.models.crew_profile import CrewProfile
        from app.services.historical_context import (
            selected_assignment_for_profile,
        )

        crew = db.query(CrewProfile).filter(CrewProfile.user_id == viewer.id).first()
        if crew is None:
            return []
        try:
            assignment = selected_assignment_for_profile(
                db, crew, crew_assignment_id
            )
        except ValueError:
            return []
        call = assignment.vessel_call if assignment else None
        if call is None or call.agency_id is None or not _same_port(db, port_name, call.port_name):
            return []
        profile = db.query(AgentProfile).filter(
            AgentProfile.id == call.agency_id
        ).first()
        return safe_parse_json(profile.agency_rules, []) if profile else []

    return []


@router.get("/{port_name}/rules", response_model=PortRulesOut)
def get_port_rules(
    port_name: str,
    crew_assignment_id: Optional[int] = None,
    db: Session = Depends(get_db),
    viewer: Optional[User] = Depends(get_current_user_optional),
):
    port = (
        db.query(Port)
        .filter((Port.code == port_name) | (Port.name == port_name))
        .first()
    )
    candidates = _rule_candidates(db, port_name)
    rules = (
        db.query(PortRule)
        .filter(PortRule.port_name.in_(candidates))
        .first()
    )
    if not rules:
        canonical_port = port.code if port else port_name
        clock = _clock_for_port(db, canonical_port)
        return {
            "port_name": canonical_port,
            "rules": _visible_rules(
                db,
                viewer,
                [],
                crew_assignment_id=crew_assignment_id,
                port_name=canonical_port,
            ),
            "port_rules": [],
            "opening_time": None,
            "closing_time": None,
            "working_days": None,
            "timezone": clock["timezone"],
            "server_time": clock["server_time"].isoformat(),
            "port_date": clock["port_date"],
            "port_time": clock["port_time"],
            "port_day": clock["port_day"],
            "advance_booking_buffer_minutes": 30,
            "contact_email": None,
            "helpline_number": None,
        }
    working_days = rules.working_days
    if isinstance(working_days, str):
        try:
            parsed = json.loads(working_days)
            if isinstance(parsed, list):
                working_days = parsed
            else:
                working_days = [d.strip() for d in working_days.split(",") if d.strip()]
        except Exception:
            working_days = [d.strip() for d in working_days.split(",") if d.strip()]

    clock = _clock_for_port(db, rules.port_name)
    port_rule_items = safe_parse_json(rules.rules, [])
    return {
        "port_name": rules.port_name,
        "rules": _visible_rules(
            db,
            viewer,
            port_rule_items,
            crew_assignment_id=crew_assignment_id,
            port_name=rules.port_name,
        ),
        # Keep the port-wide rules separate so an agent can display them
        # without loading them into the agency-owned editor and saving them
        # back as agency rules.
        "port_rules": port_rule_items,
        "opening_time": rules.opening_time,
        "closing_time": rules.closing_time,
        "working_days": working_days,
        "timezone": clock["timezone"],
        "server_time": clock["server_time"].isoformat(),
        "port_date": clock["port_date"],
        "port_time": clock["port_time"],
        "port_day": clock["port_day"],
        "advance_booking_buffer_minutes": rules.advance_booking_buffer_minutes if hasattr(rules, 'advance_booking_buffer_minutes') else 30,
        "contact_email": rules.contact_email if hasattr(rules, 'contact_email') else None,
        "helpline_number": rules.helpline_number if hasattr(rules, 'helpline_number') else None,
    }

@router.post("/{port_name}/rules", response_model=PortRulesOut)
def update_port_rules(
    port_name: str,
    body: PortRulesIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    # M14-01: shared port configuration is Super Admin's; an agent writes only
    # its agency's profile. Aggregators have no write here.
    if current_user.role not in ["agent", "superadmin"]:
        raise HTTPException(status_code=403, detail="Only port operators can update port rules")

    # In a real scenario, we'd also check if the agent belongs to this port
    port = (
        db.query(Port)
        .filter((Port.code == port_name) | (Port.name == port_name))
        .first()
    )
    canonical_port_name = port.code if port else port_name

    is_agent = current_user.role == "agent"
    agent_support_number = None
    agent_rules = None
    if is_agent:
        assigned = (
            current_user.agent_profile.assigned_port
            if current_user.agent_profile else None
        )
        assigned_port = None
        if assigned:
            assigned_port = (
                db.query(Port)
                .filter((Port.code == assigned) | (Port.name == assigned))
                .first()
            )
        assigned_key = assigned_port.code if assigned_port else assigned
        if not assigned_key or canonical_port_key(canonical_port_name) != canonical_port_key(assigned_key):
            # Do not reveal whether a different port has configuration.
            raise HTTPException(status_code=404, detail="Port rules not found")

        allowed_agent_fields = {"rules", "helpline_number"}
        forbidden = set(body.model_fields_set) - allowed_agent_fields
        if forbidden:
            raise HTTPException(
                status_code=403,
                detail="Agents may update only the contact number and rules.",
            )

        # An agent's contact number is their agency's, not the port's.
        # port_rules.helpline_number is superadmin-owned and shared by every
        # agency berthed there, so one agent saving their number used to
        # replace the port helpline for all of them.
        if "helpline_number" in body.model_fields_set:
            profile = getattr(current_user, "agent_profile", None)
            if profile is None:
                raise HTTPException(status_code=403, detail="No agency profile on this account")
            profile.support_number = _validate_support_number(body.helpline_number)
            agent_support_number = profile.support_number

        # Rules the agent writes are their agency's, for the same reason. The
        # port holds one rules row shared by every agency berthed there, so an
        # agent saving guidance used to replace what all the others were showing
        # their crew.
        if "rules" in body.model_fields_set:
            profile = getattr(current_user, "agent_profile", None)
            if profile is None:
                raise HTTPException(status_code=403, detail="No agency profile on this account")
            profile.agency_rules = [
                {
                    "title": (rule.title or "").strip(),
                    "description": (rule.description or "").strip(),
                    "icon_type": (rule.icon_type or "time").strip() or "time",
                }
                for rule in (body.rules or [])
            ]
            agent_rules = profile.agency_rules

    port_rules = (
        db.query(PortRule)
        .filter(
            PortRule.port_name.in_(
                [item for item in [canonical_port_name, port_name, port.name if port else None] if item]
            )
        )
        .first()
    )

    shared_fields = tuple(PortRulesIn.model_fields)
    before_shared = {key: getattr(port_rules, key, None) for key in shared_fields} if port_rules else None

    update_data = body.model_dump(exclude_unset=True)
    if is_agent:
        # Both already went to the agency profile above; letting either through
        # here would write them onto the shared port row as well.
        update_data.pop("helpline_number", None)
        update_data.pop("rules", None)
    if "helpline_number" in update_data:
        update_data["helpline_number"] = _validate_support_number(update_data["helpline_number"])
    for field_name in ("opening_time", "closing_time"):
        configured_time = update_data.get(field_name)
        if configured_time:
            try:
                minutes_from_hhmm(configured_time)
            except ValueError as exc:
                raise HTTPException(
                    status_code=400,
                    detail=f"{field_name.replace('_', ' ').title()} must use HH:MM format",
                ) from exc
    # GAP-PM-04: a zone can be corrected but never cleared, and a new shared
    # row cannot be created without one.
    if "timezone" in update_data or (port_rules is None and not is_agent):
        try:
            update_data["timezone"] = validate_timezone_name(update_data.get("timezone") or "")
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
    
    if is_agent:
        # F14-01: profile-only writes never touch or create the shared row.
        pass
    elif port_rules:
        if "rules" in update_data and update_data["rules"] is not None:
            port_rules.rules = update_data["rules"]
            from sqlalchemy.orm.attributes import flag_modified
            flag_modified(port_rules, "rules")
        
        if "opening_time" in update_data:
            port_rules.opening_time = update_data["opening_time"]
        if "closing_time" in update_data:
            port_rules.closing_time = update_data["closing_time"]
        if "working_days" in update_data:
            port_rules.working_days = update_data["working_days"]
        if "timezone" in update_data:
            port_rules.timezone = update_data["timezone"]
        if "advance_booking_buffer_minutes" in update_data:
            port_rules.advance_booking_buffer_minutes = update_data["advance_booking_buffer_minutes"]
        if "contact_email" in update_data:
            port_rules.contact_email = update_data["contact_email"]
        if "helpline_number" in update_data:
            port_rules.helpline_number = update_data["helpline_number"]
    else:
        port_rules = PortRule(
            port_name=canonical_port_name,
            rules=update_data.get("rules") or [],
            opening_time=body.opening_time,
            closing_time=body.closing_time,
            working_days=body.working_days,
            timezone=update_data.get("timezone"),
            advance_booking_buffer_minutes=body.advance_booking_buffer_minutes if body.advance_booking_buffer_minutes is not None else 30,
            contact_email=update_data.get("contact_email"),
            helpline_number=update_data.get("helpline_number"),
        )
        db.add(port_rules)
    
    if not is_agent:
        if "timezone" in update_data:
            for alias in db.query(PortRule).filter(PortRule.port_name.in_(_rule_candidates(db, canonical_port_name))):
                alias.timezone = update_data["timezone"]
        if port is None:
            raise HTTPException(status_code=404, detail="Registered port not found")
        after_shared = {key: getattr(port_rules, key, None) for key in shared_fields}
        _record_port_change(db, port, current_user, "port_rules_updated",
                            before_shared, after_shared, "Port rules editor")

    try:
        db.commit()
        if port_rules is not None:
            db.refresh(port_rules)
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=str(e))

    if port_rules is None:
        # An agent saved agency-only fields at a port with no shared row yet.
        port_rules = PortRule(port_name=canonical_port_name, rules=[], advance_booking_buffer_minutes=30)
    working_days = port_rules.working_days
    if isinstance(working_days, str):
        try:
            parsed = json.loads(working_days)
            if isinstance(parsed, list):
                working_days = parsed
            else:
                working_days = [d.strip() for d in working_days.split(",") if d.strip()]
        except Exception:
            working_days = [d.strip() for d in working_days.split(",") if d.strip()]

    clock = _clock_for_port(db, port_rules.port_name)
    port_rule_items = safe_parse_json(port_rules.rules, [])
    response_rules = port_rule_items
    if is_agent:
        profile = getattr(current_user, "agent_profile", None)
        response_rules = (
            agent_rules
            if agent_rules is not None
            else safe_parse_json(getattr(profile, "agency_rules", None), [])
        )
    return {
        "port_name": port_rules.port_name,
        # An agent gets back the rules they just saved, not the port's. Echoing
        # the port row would make their own rules appear to vanish on save, the
        # way the contact number did.
        "rules": response_rules,
        "port_rules": port_rule_items,
        "opening_time": port_rules.opening_time,
        "closing_time": port_rules.closing_time,
        "working_days": working_days,
        "timezone": clock["timezone"],
        "server_time": clock["server_time"].isoformat(),
        "port_date": clock["port_date"],
        "port_time": clock["port_time"],
        "port_day": clock["port_day"],
        "advance_booking_buffer_minutes": port_rules.advance_booking_buffer_minutes,
        "contact_email": port_rules.contact_email,
        "helpline_number": (agent_support_number if is_agent
                            else port_rules.helpline_number),
    }


def _port_interest_replay(db: Session, port_code: str, email: Optional[str], request_type: str):
    """F06-07: a request must name a registry port (active or not yet live);
    a repeat by the same email for the same port is the original request.
    The displayed count formula (100 + rows) is unchanged (PD-03)."""
    from sqlalchemy import func

    key = canonical_port_key(port_code)
    if not key or db.query(Port.id).filter(Port.canonical_key == key).first() is None:
        raise HTTPException(status_code=404, detail="Unknown port")
    if not email:
        return None  # anonymous requests cannot be told apart
    return db.query(PortServiceRequest).filter(
        PortServiceRequest.port_code == port_code.lower(),
        func.lower(PortServiceRequest.email) == email.strip().lower(),
        PortServiceRequest.request_type == request_type,
    ).order_by(PortServiceRequest.id).first()


@router.post("/{port_code}/service-request", response_model=ServiceRequestOut)
def request_port_service(
    port_code: str,
    body: ServiceRequestIn,
    db: Session = Depends(get_db)
):
    """
    Submit a 'Request Heyport Service' for a port that is not yet active.
    No authentication required — open to all crew.
    """
    existing = _port_interest_replay(db, port_code, body.email or None, "service_request")
    if existing is not None:
        return existing
    entry = PortServiceRequest(
        port_code=port_code.lower(),
        email=body.email or None,
        request_type="service_request"
    )
    db.add(entry)
    try:
        db.commit()
        db.refresh(entry)
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=str(e))
    return entry


@router.post("/{port_code}/notify-me", response_model=ServiceRequestOut)
def notify_me_port(
    port_code: str,
    body: ServiceRequestIn,
    db: Session = Depends(get_db)
):
    """
    Subscribe to launch notification for a port.
    No authentication required — open to all crew.
    """
    if not body.email:
        raise HTTPException(status_code=422, detail="Email is required for notifications.")
    existing = _port_interest_replay(db, port_code, body.email, "notify_me")
    if existing is not None:
        return existing
    entry = PortServiceRequest(
        port_code=port_code.lower(),
        email=body.email,
        request_type="notify_me"
    )
    db.add(entry)
    try:
        db.commit()
        db.refresh(entry)
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=str(e))
    return entry


@router.get("/{port_code}/service-request/count")
def get_service_request_count(
    port_code: str,
    db: Session = Depends(get_db)
):
    """
    Get the total number of service requests and notify-me requests for a port.
    Returns 100 + actual count as per social proof requirement.
    """
    from sqlalchemy import func
    count = db.query(func.count(PortServiceRequest.id)).filter(
        PortServiceRequest.port_code == port_code.lower()
    ).scalar()
    
    return {
        "port_code": port_code,
        "count": 100 + (count or 0)
    }


class FacilityScanIn(BaseModel):
    scanned_data: str
    event_key: Optional[str] = Field(default=None, min_length=1, max_length=64)

class FacilityScanOut(BaseModel):
    id: int
    user_id: Optional[int]
    port_code: str
    scanned_data: str
    created_at: str

    class Config:
        from_attributes = True

@router.post("/{port_code}/facility-scan", response_model=FacilityScanOut)
def record_facility_scan(
    port_code: str,
    body: FacilityScanIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Record a facility QR scan for a crew member.

    PD-03 / F06-01: only the QR of an existing, active, registered facility at
    the crew member's own current port is recorded, as an interaction (not a
    GPS-verified visit, not crew movement). No geofence is imposed.
    """
    from urllib.parse import parse_qs, urlparse

    from sqlalchemy import func

    from app.db.models.crew_profile import CrewProfile
    from sqlalchemy.exc import IntegrityError
    from app.db.models.facility_scan import FacilityScan
    from app.db.models.hotels import Hotel
    from app.db.models.port import Port
    from app.db.models.vendors import Vendors
    from app.services.vendor_ranking import vendor_category_text

    if current_user.role != "crew":
        raise HTTPException(status_code=403, detail="Only crew can scan facility codes")

    key = canonical_port_key(port_code)
    port = db.query(Port).filter(Port.canonical_key == key, Port.is_active.is_(True)).first() if key else None
    if port is None:
        raise HTTPException(status_code=404, detail="Unknown port")
    profile = db.query(CrewProfile).filter(CrewProfile.user_id == current_user.id).first()
    if not profile or canonical_port_key(profile.current_port) != port.canonical_key:
        raise HTTPException(
            status_code=409,
            detail="You can only scan facilities at your current port. Select this port first.",
        )
    require_crew_port(db, port_id=port.id)

    # Registered facility QRs encode <frontend>/review?type=<category>&id=<id>.
    url = urlparse((body.scanned_data or "").strip())
    params = parse_qs(url.query)
    venue_type = (params.get("type") or [""])[0].lower()
    venue_id = (params.get("id") or [""])[0]
    facility = None
    if url.path.rstrip("/").endswith("/review") and venue_id.isdigit():
        if venue_type == "hotel":
            facility = db.query(Hotel).filter(Hotel.id == int(venue_id)).first()
        elif venue_type in ("restaurant", "pub", "sightseeing"):
            facility = db.query(Vendors).filter(
                Vendors.id == int(venue_id),
                vendor_category_text().ilike(venue_type),
                func.lower(Vendors.status) == "active",
            ).first()
    if facility is None:
        raise HTTPException(status_code=422, detail="This QR code is not a registered HeyPorts facility.")
    if facility.port_id != port.id:
        raise HTTPException(status_code=409, detail="This facility is registered at a different port.")

    target = f"{venue_type}:{facility.id}"
    scan = FacilityScan(
        event_key=body.event_key,
        user_id=current_user.id,
        port_code=port.code,
        scanned_data=target,
    )
    db.add(scan)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        if not body.event_key:
            raise
        scan = db.query(FacilityScan).filter_by(user_id=current_user.id, event_key=body.event_key).one_or_none()
        if scan is None:
            raise
        if scan.port_code != port.code or scan.scanned_data != target:
            raise HTTPException(409, "This scan event already belongs to a different facility.")
    
    # Format created_at to string for response model
    return {
        "id": scan.id,
        "user_id": scan.user_id,
        "port_code": scan.port_code,
        "scanned_data": scan.scanned_data,
        "created_at": scan.created_at.isoformat() if scan.created_at else ""
    }
