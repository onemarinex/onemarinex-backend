from app.services.collection_pages import page_all
import os
import qrcode
import io
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response
from sqlalchemy.orm import Session
from app.db.session import get_db
from app.db.models.vendors import Vendors
from app.services.vendor_ranking import (
    apply_vendor_commission_ranking,
    vendor_category_text,
)
from typing import List, Optional
from app.services.port_time import normalize_working_days, strict_port_timezone

router = APIRouter()

FRONTEND_BASE_URL = os.getenv("FRONTEND_BASE_URL", "http://localhost:5173")
QR_DIR = "uploads/qrcodes"
os.makedirs(QR_DIR, exist_ok=True)


def generate_qr_png(data: str) -> bytes:
    qr = qrcode.QRCode(version=1, box_size=10, border=4)
    qr.add_data(data)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


# Get all sightseeing locations
@router.get("/")
def get_sightseeing(
    port_id: Optional[int] = None,
    max_dist: Optional[float] = None,
    min_price: Optional[float] = None,
    max_price: Optional[float] = None,
    search: Optional[str] = None,
    db: Session = Depends(get_db)
):
    query = db.query(Vendors).filter(vendor_category_text().ilike("sightseeing"), Vendors.status == "Active")
    if port_id is not None:
        query = query.filter(Vendors.port_id == port_id)
    if max_dist is not None:
        query = query.filter(Vendors.distance_from_port <= max_dist)
    if search is not None:
        query = query.filter(Vendors.name.ilike(f"%{search}%"))

    vendors = page_all(
        apply_vendor_commission_ranking(query),
        collection="routes_sightseeing.get_sightseeing.0",
        label="Sightseeing",
    )
    results = []
    zones = {}
    for v in vendors:
        other = v.other_information or {}
        price = other.get("price_per_person", 0.0)
        if min_price is not None and price < min_price:
            continue
        if max_price is not None and price > max_price:
            continue

        if v.port_id not in zones:
            zones[v.port_id] = strict_port_timezone(db, port_id=v.port_id) if v.port_id else None

        results.append({
            "id": v.id,
            "port_id": v.port_id,
            "port_timezone": zones[v.port_id],
            "name": v.name,
            "location": v.location_name,
            "location_name": v.location_name,
            "distance_from_port": v.distance_from_port,
            "rating": v.rating,
            "price_per_person": price,
            "timings": other.get("timings"),
            "phone": v.phone,
            "lat": v.lat,
            "lng": v.lng,
            "image_url": v.images if (v.images and len(v.images) > 0) else ["https://images.unsplash.com/photo-1519451241324-20b4ea2c4220?q=80&w=2070&auto=format&fit=crop"],
            "description": other.get("about") or other.get("description") or "",
            "about": other.get("about") or other.get("description") or "",
            "facilities": other.get("facilities", []),
            "menu_items": v.menu_items or [],
            "best_time_to_visit": other.get("best_time_to_visit", "Evening"),
            "open_time": other.get("open_time"),
            "close_time": other.get("close_time"),
            "working_days": normalize_working_days(other.get("working_days")),
        })
    return results


# Get sightseeing based on filters
@router.get("/filters")
def get_sightseeing_by_filters(
    port_id: Optional[int] = None,
    max_dist: Optional[float] = None,
    min_price: Optional[float] = None,
    max_price: Optional[float] = None,
    min_rating: Optional[float] = None,
    db: Session = Depends(get_db)
):
    query = db.query(Vendors).filter(vendor_category_text().ilike("sightseeing"), Vendors.status == "Active")
    if port_id is not None:
        query = query.filter(Vendors.port_id == port_id)
    if max_dist is not None:
        query = query.filter(Vendors.distance_from_port <= max_dist)
    if min_rating is not None:
        query = query.filter(Vendors.rating >= min_rating)

    vendors = page_all(
        apply_vendor_commission_ranking(query),
        collection="routes_sightseeing.get_sightseeing_by_filters.0",
        label="Sightseeing by filters",
    )
    results = []
    zones = {}
    for v in vendors:
        other = v.other_information or {}
        price = other.get("price_per_person", 0.0)
        if min_price is not None and price < min_price:
            continue
        if max_price is not None and price > max_price:
            continue

        if v.port_id not in zones:
            zones[v.port_id] = strict_port_timezone(db, port_id=v.port_id) if v.port_id else None

        results.append({
            "id": v.id,
            "port_id": v.port_id,
            "port_timezone": zones[v.port_id],
            "name": v.name,
            "location": v.location_name,
            "location_name": v.location_name,
            "distance_from_port": v.distance_from_port,
            "rating": v.rating,
            "price_per_person": price,
            "timings": other.get("timings"),
            "phone": v.phone,
            "lat": v.lat,
            "lng": v.lng,
            "image_url": v.images if (v.images and len(v.images) > 0) else ["https://images.unsplash.com/photo-1519451241324-20b4ea2c4220?q=80&w=2070&auto=format&fit=crop"],
            "description": other.get("about") or other.get("description") or "",
            "about": other.get("about") or other.get("description") or "",
            "facilities": other.get("facilities", []),
            "menu_items": v.menu_items or [],
            "best_time_to_visit": other.get("best_time_to_visit", "Evening"),
            "open_time": other.get("open_time"),
            "close_time": other.get("close_time"),
            "working_days": normalize_working_days(other.get("working_days")),
        })
    return results


# Get sightseeing by id
@router.get("/{id}")
def get_single_sightseeing(id: int, db: Session = Depends(get_db)):
    # F06-06: detail follows the list's Active rule, like facilities do.
    v = db.query(Vendors).filter(
        Vendors.id == id, vendor_category_text().ilike("sightseeing"), Vendors.status == "Active"
    ).first()
    if not v:
        raise HTTPException(status_code=404, detail="Sightseeing not found")
    other = v.other_information or {}
    return {
        # Opening hours are the port's wall clock in port_timezone.
        "open_time": other.get("open_time"),
        "close_time": other.get("close_time"),
        "working_days": normalize_working_days(other.get("working_days")),
        "port_timezone": strict_port_timezone(db, port_id=v.port_id) if v.port_id else None,
        "id": v.id,
        "port_id": v.port_id,
        "name": v.name,
        "location": v.location_name,
        "location_name": v.location_name,
        "distance_from_port": v.distance_from_port,
        "rating": v.rating,
        "price_per_person": other.get("price_per_person", 0.0),
        "timings": other.get("timings"),
        "phone": v.phone,
        "lat": v.lat,
        "lng": v.lng,
        "image_url": v.images if (v.images and len(v.images) > 0) else ["https://images.unsplash.com/photo-1519451241324-20b4ea2c4220?q=80&w=2070&auto=format&fit=crop"],
        "description": other.get("about") or other.get("description") or "",
        "about": other.get("about") or other.get("description") or "",
        "facilities": other.get("facilities", []),
        "menu_items": v.menu_items or [],
        "best_time_to_visit": other.get("best_time_to_visit", "Evening"),
    }


# Generate QR code for a sightseeing location
@router.get("/{id}/qr")
def get_sightseeing_qr(id: int, db: Session = Depends(get_db)):
    v = db.query(Vendors).filter(Vendors.id == id, vendor_category_text().ilike("sightseeing")).first()
    if not v:
        raise HTTPException(status_code=404, detail="Sightseeing not found")

    cache_path = f"{QR_DIR}/sightseeing_{id}.png"
    if os.path.exists(cache_path):
        with open(cache_path, "rb") as f:
            png_bytes = f.read()
    else:
        url = f"{FRONTEND_BASE_URL}/review?type=sightseeing&id={id}"
        png_bytes = generate_qr_png(url)
        with open(cache_path, "wb") as f:
            f.write(png_bytes)

    return Response(content=png_bytes, media_type="image/png")
