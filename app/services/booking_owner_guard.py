"""Serialize creation and reactivation of a crew member's cab bookings."""
from fastapi import HTTPException

from app.db.models.booking_timeline import BookingTimeline, TimelineEventType
from app.db.models.cab_booking import BookingStatus, CabBooking
from app.db.models.crew_profile import CrewProfile


def lock_booking_owner(db, crew_id):
    profile = db.query(CrewProfile).filter(CrewProfile.id == crew_id).with_for_update().first()
    if profile is None:
        raise HTTPException(409, "Booking owner is unavailable")
    return profile


def require_no_unfinished_booking(db, crew_id, *, excluding_id=None):
    query = db.query(CabBooking.id, CabBooking.status).filter(
        CabBooking.crew_id == crew_id, CabBooking.status != BookingStatus.COMPLETED,
    )
    if excluding_id is not None:
        query = query.filter(CabBooking.id != excluding_id)
    for booking_id, status in query.all():
        if status == BookingStatus.SERVICE_UNAVAILABLE:
            continue
        if status in {BookingStatus.CANCELLED, BookingStatus.PROVIDER_REJECTED}:
            last = (db.query(BookingTimeline)
                    .filter(BookingTimeline.booking_id == booking_id,
                            BookingTimeline.event_type.in_([event.value for event in TimelineEventType]))
                    .order_by(BookingTimeline.id.desc()).first())
            metadata = last.event_metadata if last and isinstance(last.event_metadata, dict) else {}
            reason = metadata.get("reason")
            crew_cancelled = (status == BookingStatus.CANCELLED and last is not None
                              and last.event_type == TimelineEventType.TRIP_CANCELLED.value
                              and last.actor_type == "crew" and reason == "cancelled_by_crew")
            all_rejected = (last is not None and reason == "all_providers_rejected"
                            and last.event_type in {TimelineEventType.PROVIDER_REJECTED.value,
                                                    TimelineEventType.TRIP_CANCELLED.value})
            if crew_cancelled or all_rejected:
                continue
        raise HTTPException(409, "An unfinished booking already exists for this crew member")
