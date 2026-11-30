"""Real port-local calendar attribution, never relabeled universal-month cohorts."""
import app.db.base  # noqa: F401

from datetime import datetime, timedelta, timezone

from app.db.models.port import Port
from app.db.models.port_rule import PortRule
from app.db.models.port_geography import PortGeography
from app.db.models.welfare_publication import WelfarePublicationPolicy, WelfarePublishedResponse
from app.services.port_time import strict_port_timezone
from app.services.welfare_publication import activate, freeze_next_month, local_month_bounds, published_month_period
from test_welfare_publication_catalogue import add_source, at, db, responses, seed_port_clocks  # noqa: F401


def zones(db, first="Asia/Kolkata", second="America/New_York"):
    seed_port_clocks(db)
    db.query(PortRule).filter_by(port_name="Fixture 1").one().timezone = first
    db.query(PortRule).filter_by(port_name="Fixture 2").one().timezone = second
    db.commit()


def test_strict_timezone_identity_geography_and_invalid_config(db):
    seed_port_clocks(db)
    assert strict_port_timezone(db, port_id=1) == "Europe/London"
    assert strict_port_timezone(db, port_id=999) is None
    assert strict_port_timezone(db, port_id=1, port_name="Other") is None
    assert strict_port_timezone(db, port_name="Unknown Overseas Port") is None
    assert strict_port_timezone(db, port_name="Port of Mumbai") == "Asia/Kolkata"
    assert strict_port_timezone(db, port_name="port_jebel_ali") == "Asia/Dubai"
    row = db.query(PortRule).filter_by(port_name="Fixture 1").one()
    row.timezone = "Not/AZone"
    db.add(PortGeography(port_id=1, country_code="IN", evidence_reference="reviewed", updated_by_user_id=1))
    db.commit()
    assert strict_port_timezone(db, port_id=1) is None  # Invalid explicit zone never falls back.
    row.timezone = None
    db.commit()
    assert strict_port_timezone(db, port_id=1) == "Asia/Kolkata"
    db.get(PortGeography, 1).country_code = "US"
    db.commit()
    assert strict_port_timezone(db, port_id=1) is None
    row.timezone = "Europe/London"
    db.add(PortRule(port_name="Port of Fixture 1", timezone="Asia/Dubai"))
    db.commit()
    assert strict_port_timezone(db, port_id=1) is None


def test_month_bounds_follow_dst_not_fixed_offsets():
    month = datetime(2027, 3, 1, tzinfo=timezone.utc)  # Abstract label.
    start, end = local_month_bounds(month, "America/New_York")
    assert start.isoformat() == "2027-03-01T05:00:00+00:00"
    assert end.isoformat() == "2027-04-01T04:00:00+00:00"
    assert end-start == timedelta(days=31, hours=-1)
    start, end = local_month_bounds(month, "Asia/Kolkata")
    assert start.isoformat() == "2027-02-28T18:30:00+00:00"
    assert end.isoformat() == "2027-03-31T18:30:00+00:00"


def test_first_full_month_is_computed_at_each_port_not_the_server(db):
    zones(db)
    activate(db, datetime(2026, 11, 30, 20, tzinfo=timezone.utc))
    db.commit()
    assert db.get(WelfarePublicationPolicy, 1).first_month.replace(tzinfo=timezone.utc) == at(12, 1)
    add_source(db, responses(range(1, 7), 12) + responses(range(1, 7), 12, 100, port=2))
    assert freeze_next_month(db, datetime(2027, 1, 1, 5, tzinfo=timezone.utc)) == at(12, 1)
    db.commit()
    rows = db.query(WelfarePublishedResponse).all()
    assert len(rows) == 1 and rows[0].port_id == 2  # India's first full month is January.
    assert rows[0].port_timezone == "America/New_York"


def test_local_boundaries_and_last_port_close_are_exact(db):
    zones(db)
    activate(db, at(11))
    db.commit()
    left, stop = local_month_bounds(at(12, 1), "Asia/Kolkata")
    rows = responses(range(1, 7), 12)
    for row in rows:
        row.experience_at = left
    add_source(db, rows)
    before = responses(range(1, 7), 12, 100)
    for row in before:
        row.experience_at = left - timedelta(microseconds=1)
    add_source(db, before)
    after = responses(range(1, 7), 12, 200)
    for row in after:
        row.experience_at = stop
    add_source(db, after)
    add_source(db, responses(range(1, 7), 12, 300, port=2))
    assert freeze_next_month(db, datetime(2027, 1, 1, 4, 59, tzinfo=timezone.utc)) is None
    assert freeze_next_month(db, datetime(2027, 1, 1, 5, tzinfo=timezone.utc)) == at(12, 1)
    db.commit()
    published = db.query(WelfarePublishedResponse).all()
    assert len(published) == 2  # One shared occurrence at each port, not three India occurrences.
    india = next(row for row in published if row.port_id == 1)
    assert india.period_start.replace(tzinfo=timezone.utc) == left
    assert india.period_end.replace(tzinfo=timezone.utc) == stop
    periods = published_month_period(published)
    assert next(row for row in periods if row["port_id"] == 1)["start"] == "2026-12-01T00:00:00+05:30"
    # Later configuration edits cannot relabel a frozen historical month.
    db.query(PortRule).filter_by(port_name="Fixture 1").one().timezone = "Asia/Dubai"
    db.commit()
    assert published_month_period(published) == periods


def test_unknown_port_timezone_never_publishes(db):
    zones(db)
    db.add(Port(id=3, name="Unreviewed Overseas", code="unknown"))
    db.commit()
    activate(db, at(11)); db.commit()
    add_source(db, responses(range(1, 7), 12, port=3))
    freeze_next_month(db, datetime(2027, 1, 2, tzinfo=timezone.utc)); db.commit()
    assert db.query(WelfarePublishedResponse).count() == 0
