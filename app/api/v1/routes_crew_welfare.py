"""Crew-facing directory of the facilities a Super Admin has published."""
from datetime import datetime, timedelta
from typing import Optional
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import ValidationError
from sqlalchemy.orm import Session

from app.api.v1.routes_auth import get_current_user
from app.api.v1.routes_supplies import scope, welfare_enabled
from app.api.v1.routes_welfare_facilities import ServiceHours, ServiceIn, public_image_url
from app.db.models.welfare_facility import (
    WelfareFacility as Facility, WelfareFacilityPortLink as Link,
    WelfareFacilityService as Service,
)
from app.db.session import get_db

router = APIRouter()


def _images(values):
    result = []
    if isinstance(values, list):
        for value in values:
            try:
                result.append(public_image_url(value))
            except ValueError:
                continue
    return result[:12]


def _hours(value):
    # Never pass arbitrary historical JSON keys through to clients.
    try:
        return ServiceHours.model_validate(value).model_dump() if value else None
    except ValidationError:
        return None


def _exceptions(hours, value):
    """Upcoming closures/changed hours, in facility-local dates; dropped whole if not valid."""
    if not hours or not value:
        return []
    try:
        entries = ServiceIn.model_validate(dict(
            service_type="-", display_name="-", hours=hours, exceptions=value)).exceptions
    except ValidationError:
        return []
    # Yesterday stays listed while its overnight interval may still be running.
    since = datetime.now(ZoneInfo(hours["timezone"])).date() - timedelta(days=1)
    upcoming = sorted((e for e in entries if e.date >= since), key=lambda e: e.date)
    return [e.model_dump(mode="json") for e in upcoming[:60]]


@router.get("/welfare")
def directory(response: Response, crew_assignment_id: Optional[int] = None,
              db: Session = Depends(get_db), user=Depends(get_current_user)):
    response.headers["Cache-Control"] = "private, no-store"
    if user.role != "crew":
        raise HTTPException(403, "Crew access required.")
    port, = scope(db, user, crew_assignment_id)
    if not welfare_enabled(db, port.id):
        raise HTTPException(403, "Welfare facilities are disabled at this port.")

    # Scope every link by port, including separately recorded terminal entrances.
    rows = db.query(
        Facility.id, Facility.canonical_name, Facility.facility_type, Facility.description,
        Facility.address, Facility.latitude, Facility.longitude, Facility.operational_state,
        Facility.verification_state, Facility.public_image_urls, Link.terminal, Link.access_notes, Link.entrance_location,
    ).join(Link, Link.facility_id == Facility.id).filter(
        Link.port_id == port.id,
        Facility.publication_state == "PUBLISHED",
        Facility.archived_at.is_(None),
    ).order_by(Facility.canonical_name, Facility.id, Link.id)
    facilities = {}
    for row in rows:
        if row.id not in facilities:
            facilities[row.id] = dict(
                id=row.id, name=row.canonical_name, facility_type=row.facility_type,
                description=row.description, address=row.address, latitude=row.latitude,
                longitude=row.longitude, operational_state=row.operational_state,
                verified=row.verification_state != "UNVERIFIED",
                public_image_urls=_images(row.public_image_urls), port_links=[], services=[],
            )
        facilities[row.id]["port_links"].append(dict(
            terminal=row.terminal, access_notes=row.access_notes, entrance_location=row.entrance_location,
        ))
    if facilities:
        services = db.query(
            Service.id, Service.facility_id, Service.display_name, Service.service_type,
            Service.description, Service.hours, Service.exceptions, Service.pricing_model, Service.booking_required,
            Service.eligibility, Service.accessibility, Service.operational_state,
        ).filter(Service.facility_id.in_(list(facilities))).order_by(Service.id)
        for item in services:
            hours = _hours(item.hours)
            facilities[item.facility_id]["services"].append(dict(
                id=item.id, name=item.display_name, type=item.service_type,
                description=item.description, hours=hours, exceptions=_exceptions(hours, item.exceptions),
                pricing_model=item.pricing_model,
                booking_required=item.booking_required, eligibility=item.eligibility,
                accessibility=item.accessibility, operational_state=item.operational_state,
            ))
    return {"portId": port.id, "portName": port.name, "facilities": list(facilities.values())}
