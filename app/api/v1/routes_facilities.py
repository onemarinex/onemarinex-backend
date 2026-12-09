from app.services.collection_pages import page_all
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session
from typing import List, Optional
from pydantic import BaseModel

from app.db.session import get_db
from app.db.models.vendors import Vendors
from app.api.v1.routes_auth import get_current_user
from app.services.port_time import normalize_working_days, strict_port_timezone
from app.services.vendor_ranking import (
    apply_vendor_commission_ranking,
    vendor_category_text,
)

router = APIRouter()


class FacilityOut(BaseModel):
    id: int
    name: str
    location_name: str
    distance_from_port: float
    rating: float
    price_per_person: float = 0.0
    timings: str = ""
    phone: Optional[str] = None
    lat: float
    lng: float
    image_url: List[str] = []
    description: str = ""
    about: str = ""
    open_time: Optional[str] = None
    close_time: Optional[str] = None
    # See routes_pubs: stored as a list, and declaring it a string took the
    # whole Massage & Wellness response down with it.
    working_days: Optional[List[str]] = None
    facilities: Optional[List[str]] = None
    menu_items: Optional[List[str]] = None
    best_for: Optional[str] = None
    category: Optional[str] = None
    # F06-06: open/close times are the port's wall clock in this IANA zone.
    port_id: Optional[int] = None
    port_timezone: Optional[str] = None

    class Config:
        from_attributes = True


def _scope_port(db: Session, current_user, port_id: Optional[int]) -> Optional[int]:
    """F06-05: crew lists need a crew-available port; staff keep the optional filter."""
    if getattr(current_user, "role", None) == "crew":
        from app.api.v1.routes_ports import require_crew_port
        return require_crew_port(db, port_id=port_id).id
    return port_id


def _facilities(db: Session, vendors) -> List[FacilityOut]:
    zones: dict = {}
    out = []
    for v in vendors:
        if v.port_id not in zones:
            zones[v.port_id] = strict_port_timezone(db, port_id=v.port_id) if v.port_id else None
        out.append(_vendor_to_facility(v, zones[v.port_id]))
    return out


def _vendor_to_facility(v: Vendors, port_timezone: Optional[str] = None) -> FacilityOut:
    other = v.other_information or {}
    images = (
        v.images
        if v.images and len(v.images) > 0
        else [
            "https://images.unsplash.com/photo-1555396273-367ea4eb4db5?auto=format&fit=crop&w=400&q=80"
        ]
    )
    return FacilityOut(
        id=v.id,
        name=v.name,
        location_name=v.location_name,
        distance_from_port=v.distance_from_port,
        rating=v.rating,
        price_per_person=other.get("price_per_person", 0.0),
        timings=other.get("timings", ""),
        phone=v.phone,
        lat=v.lat,
        lng=v.lng,
        image_url=images,
        description=other.get("about") or other.get("description") or "",
        about=other.get("about") or other.get("description") or "",
        open_time=other.get("open_time"),
        close_time=other.get("close_time"),
        working_days=normalize_working_days(other.get("working_days")),
        facilities=other.get("facilities", []),
        menu_items=v.menu_items or [],
        best_for=other.get("best_for", ""),
        category=other.get("category", v.category),
        port_id=v.port_id,
        port_timezone=port_timezone,
    )


@router.get("/", response_model=List[FacilityOut])
def get_facilities(
    port_id: Optional[int] = None,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    port_id = _scope_port(db, current_user, port_id)
    query = db.query(Vendors).filter(
        Vendors.status == "Active",
        vendor_category_text().in_(["massage", "wellness", "shopping", "utility"]),
    )
    if port_id is not None:
        query = query.filter(Vendors.port_id == port_id)
    vendors = page_all(
        apply_vendor_commission_ranking(query),
        collection="routes_facilities.get_facilities.0",
        label="Facilities",
    )
    return _facilities(db, vendors)


@router.get("/massage-wellness", response_model=List[FacilityOut])
def get_massage_wellness(
    port_id: Optional[int] = None,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    query = db.query(Vendors).filter(
        Vendors.status == "Active",
        vendor_category_text().in_(["massage", "wellness"]),
    )
    port_id = _scope_port(db, current_user, port_id)
    if port_id:
        query = query.filter(Vendors.port_id == port_id)
    vendors = page_all(
        apply_vendor_commission_ranking(query),
        collection="routes_facilities.get_massage_wellness.0",
        label="Massage wellness",
    )
    return _facilities(db, vendors)


@router.get("/shopping-utility", response_model=List[FacilityOut])
def get_shopping_utility(
    port_id: Optional[int] = None,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    query = db.query(Vendors).filter(
        Vendors.status == "Active",
        vendor_category_text().in_(["shopping", "utility"]),
    )
    port_id = _scope_port(db, current_user, port_id)
    if port_id:
        query = query.filter(Vendors.port_id == port_id)
    vendors = page_all(
        apply_vendor_commission_ranking(query),
        collection="routes_facilities.get_shopping_utility.0",
        label="Shopping utility",
    )
    return _facilities(db, vendors)


@router.get("/{facility_id}", response_model=FacilityOut)
def get_facility_by_id(
    facility_id: int,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    vendor = db.query(Vendors).filter(
        Vendors.id == facility_id,
        Vendors.status == "Active",
        vendor_category_text().in_(["massage", "wellness", "shopping", "utility"]),
    ).first()
    if not vendor:
        raise HTTPException(status_code=404, detail="Facility not found")
    if getattr(current_user, "role", None) == "crew":
        # A hidden or unpublished port's venue is not a crew destination.
        try:
            _scope_port(db, current_user, vendor.port_id)
        except HTTPException:
            raise HTTPException(status_code=404, detail="Facility not found")
    return _facilities(db, [vendor])[0]
