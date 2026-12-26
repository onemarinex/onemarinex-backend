"""Super Admin institutional facility registry; no crew discovery or attendance."""
from __future__ import annotations
from datetime import date, datetime, timezone
from ipaddress import ip_address
from typing import Annotated, Literal, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, HttpUrl, field_validator, model_validator
from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.api.v1.routes_welfare_onboarding import superadmin
from app.db.models.port import Port
from app.db.models.user import User
from app.db.models.welfare_facility import (WelfareFacility, WelfareFacilityAudit, WelfareFacilityEvidence,
    WelfareFacilityPortLink, WelfareFacilityService, WelfareFacilityOperator)
from app.db.session import get_db

router = APIRouter()


def public_image_url(value: str) -> str:
    if not isinstance(value, str) or len(value) > 2048 or any(char.isspace() for char in value):
        raise ValueError("Use a public HTTPS image URL.")
    url = HttpUrl(value)
    host = (url.host or "").strip("[]").rstrip(".")
    if (url.scheme != "https" or url.username is not None or url.password is not None
            or not value.lower().startswith("https://") or "\\" in value or len(str(url)) > 2048):
        raise ValueError("Use a public HTTPS image URL without credentials.")
    try:
        address = ip_address(host)
    except ValueError:
        # .invalid also covers the reserved catalog-upload pseudo-host; only gallery() may admit those.
        if "." not in host or host.endswith((".localhost", ".local", ".internal", ".invalid", ".home.arpa")):
            raise ValueError("Use a public image host.")
    else:
        if not address.is_global:
            raise ValueError("Use a public image host.")
    return str(url)


class PortLinkIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    port_id: int = Field(gt=0)
    terminal: str = Field(default="", max_length=255)
    access_notes: Optional[str] = Field(default=None, max_length=4000)
    entrance_location: Optional[str] = Field(default=None, max_length=4000)


class FacilityIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, allow_inf_nan=False)
    canonical_name: str = Field(min_length=1, max_length=255)
    aliases: list[Annotated[str, Field(min_length=1, max_length=255)]] = Field(default_factory=list, max_length=30)
    public_image_urls: list[str] = Field(default_factory=list, max_length=12)
    facility_type: str = Field(min_length=1, max_length=120)
    description: Optional[str] = Field(default=None, max_length=8000)
    address: Optional[str] = Field(default=None, max_length=4000)
    latitude: Optional[float] = Field(default=None, ge=-90, le=90)
    longitude: Optional[float] = Field(default=None, ge=-180, le=180)
    operational_state: Literal["UNKNOWN", "OPERATIONAL", "TEMPORARILY_CLOSED", "UNDER_DEVELOPMENT"] = "UNKNOWN"
    owner_id: Optional[int] = Field(default=None, gt=0)
    operator_id: Optional[int] = Field(default=None, gt=0)
    port_links: list[PortLinkIn] = Field(default_factory=list, max_length=100)

    @field_validator("public_image_urls")
    @classmethod
    def validate_public_images(cls, values):
        return list(dict.fromkeys(public_image_url(value) for value in values))

    @model_validator(mode="after")
    def check_links_and_coordinates(self):
        if (self.latitude is None) != (self.longitude is None):
            raise ValueError("Latitude and longitude must be supplied together.")
        names = [self.canonical_name.casefold(), *(alias.casefold() for alias in self.aliases)]
        if len(names) != len(set(names)):
            raise ValueError("Facility names and aliases must be distinct.")
        keys = [(link.port_id, link.terminal.casefold()) for link in self.port_links]
        if len(keys) != len(set(keys)):
            raise ValueError("Duplicate port and terminal association.")
        return self


class OperatorIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=255)
    contact_name: Optional[str] = Field(default=None, max_length=255)
    contact_email: Optional[str] = Field(default=None, max_length=255)
    contact_phone: Optional[str] = Field(default=None, max_length=80)


Weekday = Literal["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


class HoursInterval(BaseModel):
    model_config = ConfigDict(extra="forbid")
    opens: str = Field(pattern=r"^([01][0-9]|2[0-3]):[0-5][0-9]$")
    closes: str = Field(pattern=r"^([01][0-9]|2[0-3]):[0-5][0-9]$")

    @model_validator(mode="after")
    def check_duration(self):
        if self.opens == self.closes:
            raise ValueError("Opening and closing times must differ.")
        return self


def _minute(value: str) -> int:
    return int(value[:2]) * 60 + int(value[3:])


def _validate_periods(periods):
    ordered = sorted(periods)
    if any(current[0] < previous[1] for previous, current in zip(ordered, ordered[1:])):
        raise ValueError("Operating intervals must not overlap.")


class ServiceHours(BaseModel):
    model_config = ConfigDict(extra="forbid")
    timezone: str = Field(min_length=1, max_length=100)
    weekly: dict[Weekday, Annotated[list[HoursInterval], Field(max_length=20)]]

    @field_validator("timezone")
    @classmethod
    def valid_timezone(cls, value):
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError("Use a valid IANA time zone.")
        return value

    @model_validator(mode="after")
    def check_week(self):
        days = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
        periods = []
        for day, intervals in self.weekly.items():
            for interval in intervals:
                start = days.index(day) * 1440 + _minute(interval.opens)
                end = days.index(day) * 1440 + _minute(interval.closes)
                if end < start:
                    end += 1440
                periods.extend(((start, end), (start + 10080, end + 10080)))
        _validate_periods(periods)
        return self


class ServiceException(BaseModel):
    model_config = ConfigDict(extra="forbid")
    date: date
    intervals: list[HoursInterval] = Field(default_factory=list, max_length=20)

    @model_validator(mode="after")
    def check_intervals(self):
        periods = []
        for interval in self.intervals:
            start, end = _minute(interval.opens), _minute(interval.closes)
            periods.append((start, end + (1440 if end < start else 0)))
        _validate_periods(periods)
        return self


class ServiceIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    service_type: str = Field(min_length=1, max_length=120)
    display_name: str = Field(min_length=1, max_length=255)
    description: Optional[str] = Field(default=None, max_length=4000)
    hours: Optional[ServiceHours] = None
    exceptions: Optional[list[ServiceException]] = Field(default=None, max_length=366)
    pricing_model: Literal["UNKNOWN", "FREE", "PAID"] = "UNKNOWN"
    tariff: Optional[str] = Field(default=None, max_length=1000)
    capacity: Optional[int] = Field(default=None, ge=0)
    capacity_unit: Optional[str] = Field(default=None, min_length=1, max_length=80)
    booking_required: Optional[bool] = None
    eligibility: Optional[str] = Field(default=None, max_length=4000)
    accessibility: Optional[str] = Field(default=None, max_length=4000)
    operational_state: Literal["UNKNOWN", "OPERATIONAL", "TEMPORARILY_CLOSED", "UNDER_DEVELOPMENT"] = "UNKNOWN"

    @model_validator(mode="after")
    def check_capacity_unit(self):
        if (self.capacity is None) != (self.capacity_unit is None):
            raise ValueError("Capacity and unit must be supplied together.")
        if self.exceptions is not None:
            if self.hours is None:
                raise ValueError("Exceptions require service hours and time zone.")
            if len({entry.date for entry in self.exceptions}) != len(self.exceptions):
                raise ValueError("Exception dates must be unique.")
            periods = []
            for entry in self.exceptions:
                for interval in entry.intervals:
                    start = entry.date.toordinal() * 1440 + _minute(interval.opens)
                    end = entry.date.toordinal() * 1440 + _minute(interval.closes)
                    periods.append((start, end + (1440 if end < start else 0)))
            _validate_periods(periods)
        return self


class EvidenceIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["DOCUMENT", "MEDIA"]
    storage_reference: HttpUrl
    source_reference: HttpUrl

    @field_validator("storage_reference", "source_reference")
    @classmethod
    def require_https(cls, value):
        if value.scheme != "https":
            raise ValueError("Evidence references must use HTTPS.")
        return value


class VerifyIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    evidence_id: int = Field(gt=0)
    confirm_reviewed: Literal[True]


class PublishIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirm_publish: Literal[True]


class WithdrawIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    confirm_withdraw: Literal[True]
    reason: str = Field(min_length=1, max_length=1000)


def load(db: Session, facility_id: int, lock: bool = False):
    query = db.query(WelfareFacility).filter(WelfareFacility.id == facility_id)
    if lock:
        query = query.with_for_update()
    row = query.one_or_none()
    if row is None:
        raise HTTPException(404, "Facility not found.")
    return row


def output(db: Session, row: WelfareFacility):
    links = db.query(WelfareFacilityPortLink).filter_by(facility_id=row.id).order_by(WelfareFacilityPortLink.id).all()
    return {"id": row.id, "canonical_name": row.canonical_name, "aliases": row.aliases or [], "facility_type": row.facility_type,
            "public_image_urls": row.public_image_urls or [],
            "description": row.description, "address": row.address, "latitude": row.latitude, "longitude": row.longitude,
            "operational_state": row.operational_state, "owner_id": row.owner_id, "operator_id": row.operator_id, "publication_state": row.publication_state,
            "verification_state": row.verification_state, "source_reference": row.source_reference,
            "verified_at": row.verified_at.isoformat() if row.verified_at else None,
            "port_links": [{"port_id": link.port_id, "terminal": link.terminal, "access_notes": link.access_notes,
                            "entrance_location": link.entrance_location} for link in links]}


def audit(db: Session, row: WelfareFacility, actor: User, action: str, previous=None, current=None, evidence=None):
    db.add(WelfareFacilityAudit(facility_id=row.id, actor_id=actor.id, action=action,
                                previous_state=previous, new_state=current, evidence_reference=evidence))


def apply_draft(db: Session, row: WelfareFacility, body: FacilityIn, actor: User):
    if body.public_image_urls and db.query(WelfareFacilityEvidence.id).filter(or_(
            WelfareFacilityEvidence.storage_reference.in_(body.public_image_urls),
            WelfareFacilityEvidence.source_reference.in_(body.public_image_urls))).first():
        raise HTTPException(422, "Keep public images separate from evidence references.")
    port_ids = {link.port_id for link in body.port_links}
    if port_ids and db.query(Port.id).filter(Port.id.in_(port_ids)).count() != len(port_ids):
        raise HTTPException(422, "Each linked port must exist.")
    operator_ids = {value for value in (body.owner_id, body.operator_id) if value is not None}
    if operator_ids:
        operators = db.query(WelfareFacilityOperator.id).filter(WelfareFacilityOperator.id.in_(operator_ids)).order_by(WelfareFacilityOperator.id).with_for_update().all()
        if len(operators) != len(operator_ids):
            raise HTTPException(422, "Each operator must exist.")
    for field in ("canonical_name", "aliases", "facility_type", "description", "address", "latitude", "longitude", "operational_state", "owner_id", "operator_id"):
        setattr(row, field, getattr(body, field))
    # Preserve images when an older registry client edits an unrelated field.
    if "public_image_urls" in body.model_fields_set:
        row.public_image_urls = body.public_image_urls
    row.updated_by_user_id = actor.id
    row.verification_state = "UNVERIFIED"
    row.verified_at = None
    row.verified_by_user_id = None
    row.source_reference = None
    row.last_information_reviewed_at = None
    db.flush()
    db.query(WelfareFacilityPortLink).filter_by(facility_id=row.id).delete(synchronize_session=False)
    db.add_all([WelfareFacilityPortLink(facility_id=row.id, **link.model_dump()) for link in body.port_links])
    db.flush()


def operator_output(row: WelfareFacilityOperator):
    return {"id": row.id, "name": row.name, **(row.contact_details or {})}


@router.get("/operators")
def list_operators(offset: int = Query(0, ge=0), limit: int = Query(25, ge=1, le=100),
                   db: Session = Depends(get_db), actor: User = Depends(superadmin)):
    return [operator_output(row) for row in db.query(WelfareFacilityOperator).order_by(WelfareFacilityOperator.id).offset(offset).limit(limit).all()]


@router.post("/operators", status_code=201)
def create_operator(body: OperatorIn, db: Session = Depends(get_db), actor: User = Depends(superadmin)):
    row = WelfareFacilityOperator(name=body.name, contact_details=body.model_dump(exclude={"name"}))
    db.add(row)
    db.flush()
    result = operator_output(row)
    db.add(WelfareFacilityAudit(operator_id=row.id, actor_id=actor.id, action="CREATE_OPERATOR", new_state=result))
    db.commit()
    return result


@router.put("/operators/{operator_id}")
def update_operator(operator_id: int, body: OperatorIn, db: Session = Depends(get_db), actor: User = Depends(superadmin)):
    row = db.query(WelfareFacilityOperator).filter_by(id=operator_id).with_for_update().one_or_none()
    if row is None:
        raise HTTPException(404, "Operator not found.")
    linked = db.query(WelfareFacility.id).filter((WelfareFacility.owner_id == operator_id) | (WelfareFacility.operator_id == operator_id)).first()
    if linked:
        raise HTTPException(409, "An operator linked to a facility cannot be edited.")
    previous = operator_output(row)
    row.name = body.name
    row.contact_details = body.model_dump(exclude={"name"})
    result = operator_output(row)
    db.add(WelfareFacilityAudit(operator_id=row.id, actor_id=actor.id, action="UPDATE_OPERATOR", previous_state=previous, new_state=result))
    db.commit()
    return result


@router.get("")
def list_facilities(offset: int = Query(0, ge=0), limit: int = Query(25, ge=1, le=100),
                    search: Optional[str] = Query(None, min_length=1, max_length=255),
                    port_id: Optional[int] = Query(None, gt=0), terminal: Optional[str] = Query(None, min_length=1, max_length=255),
                    facility_type: Optional[str] = Query(None, min_length=1, max_length=120),
                    publication: Optional[Literal["DRAFT", "PUBLISHED", "SUSPENDED", "ARCHIVED"]] = None,
                    operational: Optional[Literal["UNKNOWN", "OPERATIONAL", "TEMPORARILY_CLOSED", "UNDER_DEVELOPMENT"]] = None,
                    verification: Optional[Literal["UNVERIFIED", "HEYPORTS_VERIFIED", "SWFS_VERIFIED"]] = None,
                    updated_since: Optional[datetime] = None,
                    db: Session = Depends(get_db), actor: User = Depends(superadmin)):
    query = db.query(WelfareFacility)
    if search is not None:
        term = search.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        if not term:
            raise HTTPException(422, "Search must not be blank.")
        name_matches = WelfareFacility.canonical_name.ilike(f"%{term}%", escape="\\")
        if term.isascii() and term.isdecimal() and len(term) <= 10 and int(term) <= 2147483647:
            query = query.filter(or_(name_matches, WelfareFacility.id == int(term)))
        else:
            query = query.filter(name_matches)
    if port_id is not None or terminal is not None:
        links = db.query(WelfareFacilityPortLink.facility_id)
        if port_id is not None:
            links = links.filter(WelfareFacilityPortLink.port_id == port_id)
        if terminal is not None:
            value = terminal.strip()
            if not value:
                raise HTTPException(422, "Terminal must not be blank.")
            links = links.filter(WelfareFacilityPortLink.terminal == value)
        query = query.filter(WelfareFacility.id.in_(links))
    if facility_type is not None:
        value = facility_type.strip()
        if not value:
            raise HTTPException(422, "Facility type must not be blank.")
        query = query.filter(WelfareFacility.facility_type == value)
    if publication is not None:
        query = query.filter(WelfareFacility.publication_state == publication)
    if operational is not None:
        query = query.filter(WelfareFacility.operational_state == operational)
    if verification is not None:
        query = query.filter(WelfareFacility.verification_state == verification)
    if updated_since is not None:
        if updated_since.utcoffset() is None:
            raise HTTPException(422, "Updated-since requires a time zone.")
        query = query.filter(WelfareFacility.updated_at >= updated_since)
    return [output(db, row) for row in query.order_by(WelfareFacility.id).offset(offset).limit(limit).all()]


@router.post("", status_code=201)
def create_facility(body: FacilityIn, db: Session = Depends(get_db), actor: User = Depends(superadmin)):
    row = WelfareFacility(canonical_name=body.canonical_name, facility_type=body.facility_type,
                          created_by_user_id=actor.id, updated_by_user_id=actor.id)
    db.add(row)
    apply_draft(db, row, body, actor)
    result = output(db, row)
    audit(db, row, actor, "CREATE_DRAFT", current=result)
    db.commit()
    return result


@router.get("/{facility_id}")
def get_facility(facility_id: int, db: Session = Depends(get_db), actor: User = Depends(superadmin)):
    return output(db, load(db, facility_id))


@router.put("/{facility_id}")
def update_facility(facility_id: int, body: FacilityIn, db: Session = Depends(get_db), actor: User = Depends(superadmin)):
    row = load(db, facility_id, lock=True)
    if row.publication_state != "DRAFT":
        raise HTTPException(409, "Only draft facilities can be edited.")
    previous = output(db, row)
    apply_draft(db, row, body, actor)
    result = output(db, row)
    audit(db, row, actor, "UPDATE_DRAFT", previous=previous, current=result)
    db.commit()
    return result


def service_output(service: WelfareFacilityService):
    return {"id": service.id, **{key: getattr(service, key) for key in ServiceIn.model_fields}}


def reset_verification(row: WelfareFacility, actor: User):
    row.verification_state = "UNVERIFIED"
    row.verified_at = None
    row.verified_by_user_id = None
    row.source_reference = None
    row.last_information_reviewed_at = None
    row.updated_by_user_id = actor.id


@router.get("/{facility_id}/services")
def list_services(facility_id: int, db: Session = Depends(get_db), actor: User = Depends(superadmin)):
    load(db, facility_id)
    rows = db.query(WelfareFacilityService).filter_by(facility_id=facility_id).order_by(WelfareFacilityService.id).all()
    return [service_output(row) for row in rows]


@router.post("/{facility_id}/services", status_code=201)
def add_service(facility_id: int, body: ServiceIn, db: Session = Depends(get_db), actor: User = Depends(superadmin)):
    facility = load(db, facility_id, lock=True)
    if facility.publication_state != "DRAFT":
        raise HTTPException(409, "Services can only be changed on drafts.")
    service = WelfareFacilityService(facility_id=facility.id, **body.model_dump(mode="json"))
    db.add(service)
    reset_verification(facility, actor)
    db.flush()
    result = service_output(service)
    audit(db, facility, actor, "ADD_SERVICE", current=result)
    db.commit()
    return result


@router.put("/{facility_id}/services/{service_id}")
def update_service(facility_id: int, service_id: int, body: ServiceIn, db: Session = Depends(get_db), actor: User = Depends(superadmin)):
    facility = load(db, facility_id, lock=True)
    if facility.publication_state != "DRAFT":
        raise HTTPException(409, "Services can only be changed on drafts.")
    service = db.query(WelfareFacilityService).filter_by(id=service_id, facility_id=facility.id).with_for_update().one_or_none()
    if service is None:
        raise HTTPException(404, "Service not found.")
    previous = service_output(service)
    for key, value in body.model_dump(mode="json").items():
        setattr(service, key, value)
    reset_verification(facility, actor)
    result = service_output(service)
    audit(db, facility, actor, "UPDATE_SERVICE", previous=previous, current=result)
    db.commit()
    return result


@router.get("/{facility_id}/evidence")
def list_evidence(facility_id: int, db: Session = Depends(get_db), actor: User = Depends(superadmin)):
    load(db, facility_id)
    rows = db.query(WelfareFacilityEvidence).filter_by(facility_id=facility_id).order_by(WelfareFacilityEvidence.id).all()
    return [{"id": item.id, "kind": item.kind, "storage_reference": item.storage_reference,
             "source_reference": item.source_reference, "review_status": item.review_status,
             "visibility": item.visibility, "uploaded_by_user_id": item.uploaded_by_user_id,
             "created_at": item.created_at.isoformat()} for item in rows]


@router.post("/{facility_id}/evidence", status_code=201)
def add_evidence(facility_id: int, body: EvidenceIn, db: Session = Depends(get_db), actor: User = Depends(superadmin)):
    row = load(db, facility_id, lock=True)
    if row.publication_state != "DRAFT":
        raise HTTPException(409, "Evidence can only be added to drafts.")
    if set(row.public_image_urls or []).intersection({str(body.storage_reference), str(body.source_reference)}):
        raise HTTPException(422, "Keep evidence references separate from public images.")
    evidence = WelfareFacilityEvidence(facility_id=row.id, kind=body.kind, storage_reference=str(body.storage_reference),
                                       source_reference=str(body.source_reference), uploaded_by_user_id=actor.id)
    db.add(evidence)
    db.flush()
    audit(db, row, actor, "ADD_EVIDENCE", current={"evidence_id": evidence.id}, evidence=evidence.source_reference)
    db.commit()
    return {"id": evidence.id, "review_status": evidence.review_status, "visibility": evidence.visibility}


@router.post("/{facility_id}/verify")
def verify_facility(facility_id: int, body: VerifyIn, db: Session = Depends(get_db), actor: User = Depends(superadmin)):
    row = load(db, facility_id, lock=True)
    if row.publication_state != "DRAFT":
        raise HTTPException(409, "Only drafts can be verified.")
    evidence = db.query(WelfareFacilityEvidence).filter_by(id=body.evidence_id, facility_id=row.id).with_for_update().one_or_none()
    if evidence is None or evidence.review_status == "REJECTED" or not evidence.source_reference:
        raise HTTPException(422, "Evidence from this facility is required.")
    previous = output(db, row)
    evidence.review_status = "ACCEPTED"
    row.verification_state = "HEYPORTS_VERIFIED"
    row.verified_at = datetime.now(timezone.utc)
    row.verified_by_user_id = actor.id
    row.updated_by_user_id = actor.id
    row.source_reference = evidence.source_reference
    row.last_information_reviewed_at = row.verified_at
    result = output(db, row)
    audit(db, row, actor, "VERIFY_INFORMATION", previous=previous, current=result, evidence=evidence.source_reference)
    db.commit()
    return result


@router.post("/{facility_id}/publish")
def publish_facility(facility_id: int, body: PublishIn, db: Session = Depends(get_db), actor: User = Depends(superadmin)):
    row = load(db, facility_id, lock=True)
    if row.publication_state != "DRAFT":
        raise HTTPException(409, "Only drafts can be published.")
    # Owner, 25 Dec 2026: evidence is optional for the directory; only a "verified" claim needs it.
    if not db.query(WelfareFacilityPortLink.id).filter_by(facility_id=row.id).first():
        raise HTTPException(422, "Link at least one port before publishing.")
    previous = output(db, row)
    row.publication_state = "PUBLISHED"
    row.updated_by_user_id = actor.id
    result = output(db, row)
    audit(db, row, actor, "PUBLISH", previous=previous, current=result)
    db.commit()
    return result


@router.post("/{facility_id}/withdraw")
def withdraw_facility(facility_id: int, body: WithdrawIn, db: Session = Depends(get_db), actor: User = Depends(superadmin)):
    row = load(db, facility_id, lock=True)
    if row.publication_state != "PUBLISHED":
        raise HTTPException(409, "Only published facilities can be withdrawn.")
    previous = output(db, row)
    row.publication_state = "DRAFT"
    row.updated_by_user_id = actor.id
    result = output(db, row)
    db.add(WelfareFacilityAudit(facility_id=row.id, actor_id=actor.id, action="WITHDRAW", previous_state=previous,
                                new_state=result, reason=body.reason))
    db.commit()
    return result


@router.get("/{facility_id}/audit")
def facility_audit(facility_id: int, db: Session = Depends(get_db), actor: User = Depends(superadmin)):
    load(db, facility_id)
    rows = db.query(WelfareFacilityAudit).filter_by(facility_id=facility_id).order_by(WelfareFacilityAudit.id).all()
    return [{"action": row.action, "actor_id": row.actor_id, "previous_state": row.previous_state,
             "new_state": row.new_state, "evidence_reference": row.evidence_reference, "reason": row.reason,
             "created_at": row.created_at.isoformat()} for row in rows]
