"""Organization-scoped institutional facility views, with no private evidence."""
from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy.orm import Session

from app.api.v1.routes_auth import get_current_user
from app.db.models.user import User
from app.db.models.welfare_facility import WelfareFacility, WelfareFacilityOperator, WelfareFacilityPortLink, WelfareFacilityService
from app.db.session import get_db
from app.services.welfare_access import may_access_welfare_aggregate
from app.services.port_time import strict_port_timezone

router = APIRouter()


def authorize_port(db: Session, user_id: int, organization_id: int, port_id: int):
    # Scope values are explicit contracts and must be approved in onboarding.
    if not may_access_welfare_aggregate(db, user_id=user_id, organization_id=organization_id,
            module="facilities", data_category="facility_registry", aggregate_level="facility", port_ids={port_id}, lock=True):
        raise HTTPException(403, "This organization is not authorized for the selected port and facility registry.", headers={"Cache-Control": "private, no-store"})


def public_facility(db: Session, facility: WelfareFacility, port_id: int):
    operator = db.query(WelfareFacilityOperator).filter_by(id=facility.operator_id).one_or_none() if facility.operator_id else None
    services = db.query(WelfareFacilityService).filter_by(facility_id=facility.id).order_by(WelfareFacilityService.id).all()
    links = db.query(WelfareFacilityPortLink).filter_by(facility_id=facility.id, port_id=port_id).order_by(WelfareFacilityPortLink.id).all()
    return {"id": facility.id, "name": facility.canonical_name, "port_timezone": strict_port_timezone(db, port_id=port_id), "aliases": facility.aliases or [], "facility_type": facility.facility_type,
            "description": facility.description, "address": facility.address, "latitude": facility.latitude,
            "longitude": facility.longitude, "operational_state": facility.operational_state,
            "verification_state": facility.verification_state,
            "last_information_reviewed_at": facility.last_information_reviewed_at.isoformat() if facility.last_information_reviewed_at else None,
            "operator": operator.name if operator else None,
            "port_links": [{"port_id": link.port_id, "terminal": link.terminal,
                            "access_notes": link.access_notes, "entrance_location": link.entrance_location}
                           for link in links],
            "services": [{"id": service.id, "name": service.display_name, "type": service.service_type,
                          "operational_state": service.operational_state, "pricing_model": service.pricing_model,
                          "description": service.description, "hours": service.hours, "exceptions": service.exceptions,
                          "capacity": service.capacity, "capacity_unit": service.capacity_unit,
                          "booking_required": service.booking_required, "eligibility": service.eligibility,
                          "accessibility": service.accessibility}
                         for service in services]}


def scoped_facilities(db: Session, port_id: int):
    matching_ids = db.query(WelfareFacilityPortLink.facility_id).filter(WelfareFacilityPortLink.port_id == port_id)
    return db.query(WelfareFacility).filter(WelfareFacility.publication_state == "PUBLISHED",
                                            WelfareFacility.verification_state.in_(("HEYPORTS_VERIFIED", "SWFS_VERIFIED")),
                                            WelfareFacility.archived_at.is_(None),
                                            WelfareFacility.id.in_(matching_ids)).order_by(WelfareFacility.id).with_for_update()


@router.get("")
def list_facilities(organization_id: int, response: Response, port_id: int = Query(..., gt=0), offset: int = Query(0, ge=0),
                    limit: int = Query(25, ge=1, le=100), db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    response.headers["Cache-Control"] = "private, no-store"
    authorize_port(db, user.id, organization_id, port_id)
    return [public_facility(db, row, port_id) for row in scoped_facilities(db, port_id).offset(offset).limit(limit).all()]


@router.get("/{facility_id}")
def get_facility(organization_id: int, facility_id: int, response: Response, port_id: int = Query(..., gt=0),
                 db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    response.headers["Cache-Control"] = "private, no-store"
    authorize_port(db, user.id, organization_id, port_id)
    row = scoped_facilities(db, port_id).filter(WelfareFacility.id == facility_id).one_or_none()
    if row is None:
        raise HTTPException(404, "Facility not found.", headers={"Cache-Control": "private, no-store"})
    return public_facility(db, row, port_id)
