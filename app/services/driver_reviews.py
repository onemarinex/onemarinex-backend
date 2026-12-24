from sqlalchemy import func

from app.db.models.booking_review import BookingReview


def with_review_counts(db, drivers):
    """drivers.rating starts at 5.0, so only the count tells a real rating from that starting value."""
    ids = [driver.id for driver in drivers]
    counts = dict(
        db.query(BookingReview.driver_id, func.count())
        .filter(BookingReview.driver_id.in_(ids)).group_by(BookingReview.driver_id).all()
    ) if ids else {}
    for driver in drivers:
        driver.review_count = counts.get(driver.id, 0)
    return drivers
