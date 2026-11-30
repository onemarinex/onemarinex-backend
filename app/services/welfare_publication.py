"""Serial closed-month weighted releases and erasable private publication links."""
from collections import defaultdict
from datetime import date, datetime, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from sqlalchemy import bindparam, or_, text, tuple_

from app.db.models.user import User
from app.db.models.welfare_feedback import WelfareFeedback
from app.db.models.welfare_publication import (
    WelfarePublicationCohort, WelfarePublicationEmbargo, WelfarePublicationMember,
    WelfarePublicationMonth, WelfarePublicationPolicy, WelfarePublicationSource,
    WelfarePublishedResponse,
)
from app.services.welfare_disclosure import SURVEY_PUBLICATION_POLICY_VERSION, safe_answers, screened_text, signature, threshold

IMMUTABLE_TABLES = ("welfare_publication_policy", "welfare_publication_months",
    "welfare_publication_cohorts", "welfare_published_responses", "welfare_publication_embargoes")


def aware(value):
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def month_start(value):
    return aware(value).replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def next_month(value):
    return datetime(value.year + (value.month == 12), value.month % 12 + 1, 1, tzinfo=timezone.utc)


def local_month_bounds(month, port_timezone):
    """Absolute bounds of an abstract calendar month in the named port zone."""
    zone = ZoneInfo(port_timezone)
    start = datetime(month.year, month.month, 1, tzinfo=zone)
    stop = next_month(month).replace(tzinfo=zone)
    return start.astimezone(timezone.utc), stop.astimezone(timezone.utc)


def local_month_label(instant, port_timezone):
    local = aware(instant).astimezone(ZoneInfo(port_timezone))
    return datetime(local.year, local.month, 1, tzinfo=timezone.utc)


def survey_calendar_window(local_start_date, local_end_date):
    """Expand explicit local calendar dates to intersecting month labels.

    Returned keys are abstract labels, not reporting instants. Each selected
    port applies the same calendar dates using its own frozen month boundaries.
    """
    if isinstance(local_start_date, datetime) or isinstance(local_end_date, datetime):
        raise ValueError("Use local calendar dates, not reporting instants.")
    start = local_start_date if isinstance(local_start_date, date) else date.fromisoformat(local_start_date)
    end = local_end_date if isinstance(local_end_date, date) else date.fromisoformat(local_end_date)
    if end <= start or (end - start).days > 1096:
        raise ValueError("Choose a valid local calendar range of at most three years.")
    left = datetime(start.year, start.month, 1, tzinfo=timezone.utc)
    right = datetime(end.year, end.month, 1, tzinfo=timezone.utc)
    return left, next_month(right) if end.day != 1 else right


def published_month_period(rows):
    """Describe frozen local coverage without exposing source timestamps."""
    periods = {}
    for row in rows:
        zone = ZoneInfo(row.port_timezone)
        periods[(row.port_id, row.month, row.port_timezone)] = {
            "port_id": row.port_id, "month": row.month.strftime("%Y-%m"), "timezone": row.port_timezone,
            "start": aware(row.period_start).astimezone(zone).isoformat(),
            "end": aware(row.period_end).astimezone(zone).isoformat(),
        }
    return sorted(periods.values(), key=lambda item: (item["month"], item["port_id"] or 0, item["timezone"]))


def _port_zones(db):
    from app.db.models.port import Port
    from app.services.port_time import strict_port_timezone
    return {port.id: zone for port in db.query(Port)
        if (zone := strict_port_timezone(db, port_id=port.id)) is not None}


def require_immutability(db):
    if db.get_bind().dialect.name != "postgresql":
        return  # SQLite is used only for isolated algorithm fixtures.
    installed = db.execute(text("""SELECT count(DISTINCT c.relname)
        FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace JOIN pg_proc p ON p.oid = t.tgfoid
        WHERE n.nspname = current_schema() AND NOT t.tgisinternal
        AND c.relname IN :tables AND t.tgname = 'immutable_welfare_publication'
        AND t.tgtype = 27 AND t.tgenabled IN ('O', 'A')
        AND p.proname = 'reject_welfare_publication_mutation'""").bindparams(
            bindparam("tables", expanding=True)), {"tables": IMMUTABLE_TABLES}).scalar_one()
    if installed != len(IMMUTABLE_TABLES):
        raise ValueError("Apply the catalogue immutability migration before survey publication.")


def activate(db, now=None):
    """Activate once. The unique singleton prevents concurrent/backdated resets."""
    require_immutability(db)
    existing = db.get(WelfarePublicationPolicy, 1)
    if existing:
        return existing
    now = aware(now or datetime.now(timezone.utc))
    zones = _port_zones(db)
    if not zones:
        raise ValueError("Configure a reviewed port timezone before survey activation.")
    first = min(next_month(local_month_label(now, zone)) for zone in zones.values())
    policy = WelfarePublicationPolicy(id=1, activated_at=now, first_month=first,
        policy_version=SURVEY_PUBLICATION_POLICY_VERSION, minimum_respondents=threshold())
    db.add(policy)
    db.flush()
    return policy


def _profile(rows):
    return tuple((row.port_id, row.vessel_id, signature(row)) for row in rows)


def freeze_next_month(db, now=None):
    """Freeze one closed month atomically; existing cohorts never split or shrink."""
    require_immutability(db)
    now = aware(now or datetime.now(timezone.utc))
    policy = db.query(WelfarePublicationPolicy).filter_by(id=1).with_for_update().one_or_none()
    if policy is None:
        raise ValueError("Survey publication must be explicitly activated first.")
    if (policy.policy_version, policy.minimum_respondents) != (SURVEY_PUBLICATION_POLICY_VERSION, threshold()):
        raise ValueError("Survey publication policy changed; review a migration before publishing.")
    latest = db.query(WelfarePublicationMonth).order_by(WelfarePublicationMonth.month.desc()).first()
    month = next_month(aware(latest.month)) if latest else aware(policy.first_month)
    ports = {port: (zone, *local_month_bounds(month, zone)) for port, zone in _port_zones(db).items()
        if month >= next_month(local_month_label(aware(policy.activated_at), zone))}
    if not ports or any(now < stop for _, _, stop in ports.values()):
        return None
    candidates = (db.query(WelfareFeedback).join(User, User.id == WelfareFeedback.user_id)
        .filter(or_(*( (WelfareFeedback.port_id == port)
            & (WelfareFeedback.experience_at >= start) & (WelfareFeedback.experience_at < stop)
            for port, (_, start, stop) in ports.items())),
            User.welfare_publication_opt_out.isnot(True),  # NULL = never opted out
            ~WelfareFeedback.id.in_(db.query(WelfarePublicationSource.source_id)))
        .order_by(WelfareFeedback.updated_at, WelfareFeedback.id).all())
    by_person = defaultdict(list)
    for row in candidates:
        by_person[row.user_id].append(row)
    members = db.query(WelfarePublicationMember).filter(WelfarePublicationMember.user_id.in_(by_person)).all()
    assigned = {member.user_id: member.cohort_id for member in members}
    existing = defaultdict(list)
    for member in db.query(WelfarePublicationMember).filter(WelfarePublicationMember.cohort_id.in_(set(assigned.values()))):
        existing[member.cohort_id].append(member.user_id)
    cohorts = {row.id: row for row in db.query(WelfarePublicationCohort).filter(WelfarePublicationCohort.id.in_(existing))}
    embargoed = {row[0] for row in db.query(WelfarePublicationEmbargo.cohort_id).filter(WelfarePublicationEmbargo.cohort_id.in_(existing))}
    groups, blocked_cells = [], set()
    cell = lambda row: (row.port_id, row.vessel_id)
    for cohort_id, people in existing.items():
        profiles = {_profile(by_person.get(person, [])) for person in people}
        if cohort_id in embargoed or len(people) != cohorts[cohort_id].weight or len(profiles) != 1:
            blocked_cells.update(cell(row) for person in people for row in by_person.get(person, []))
        else:
            groups.append((cohorts[cohort_id], people))
    newcomers = defaultdict(list)
    for person, rows in by_person.items():
        if person not in assigned:
            newcomers[_profile(rows)].append(person)
    for people in newcomers.values():
        if len(people) < threshold():
            blocked_cells.update(cell(row) for person in people for row in by_person.get(person, []))
        else:
            groups.append((None, people))
    for cohort, people in groups:
        rows = [row for row in by_person[people[0]] if cell(row) not in blocked_cells]
        if not rows:
            continue
        if cohort is None:
            cohort = WelfarePublicationCohort(weight=len(people))
            db.add(cohort)
            db.flush()
            db.add_all(WelfarePublicationMember(user_id=person, cohort_id=cohort.id) for person in people)
        for sequence, row in enumerate(rows):
            db.add(WelfarePublishedResponse(cohort_id=cohort.id, month=month, port_id=row.port_id,
                vessel_id=row.vessel_id, sequence=sequence, port_timezone=ports[row.port_id][0],
                period_start=ports[row.port_id][1], period_end=ports[row.port_id][2],
                answers={key: value for key, value in safe_answers(row).items() if value is not None},
                message=screened_text(row.message) or ""))
        for person in people:
            db.add_all(WelfarePublicationSource(source_id=row.id, user_id=person)
                for row in by_person[person] if cell(row) not in blocked_cells)
    db.add(WelfarePublicationMonth(month=month, published_at=now))
    db.flush()
    return month


def company_published_rows(db, company_id):
    """A company must hold the entire canonical month; claims retain unique-IMO rules."""
    from app.db.models.shipping_company import VesselRoleClaim
    from app.db.models.vessel import Vessel
    from app.services.company_claims import claim_intervals_cover
    from app.services.company_fleet_identity import claim_matches_vessel, claims_by_vessel
    model = WelfarePublishedResponse
    covering = db.query(VesselRoleClaim.id).filter(VesselRoleClaim.company_id == company_id,
        VesselRoleClaim.status.in_(("APPROVED", "AUTO_ACCEPTED")),
        VesselRoleClaim.revoked_at.is_(None), claim_matches_vessel(Vessel.id)).exists()
    vessels = [row[0] for row in db.query(Vessel.id).filter(covering)]
    claims = claims_by_vessel(db, company_id, vessels)
    allowed = []
    for start, stop, vessel in db.query(model.period_start, model.period_end, model.vessel_id).filter(model.vessel_id.in_(vessels)).distinct():
        normalized = [SimpleNamespace(effective_start=aware(c.effective_start),
            effective_end=aware(c.effective_end) if c.effective_end else None) for c in claims[vessel]]
        if claim_intervals_cover(normalized, aware(start), aware(stop)):
            allowed.append((start, stop, vessel))
    return db.query(model).filter(tuple_(model.period_start, model.period_end, model.vessel_id).in_(allowed))


def erase_publication_links(db, user_id):
    """Fulfil survey erasure without changing already disclosed aggregate values."""
    db.query(WelfarePublicationPolicy).filter_by(id=1).with_for_update().one_or_none()
    user = db.query(User).filter_by(id=user_id).with_for_update().one_or_none()
    if user is None:
        raise ValueError("User is unavailable for survey erasure.")
    member = db.get(WelfarePublicationMember, user_id)
    if member and db.get(WelfarePublicationEmbargo, member.cohort_id) is None:
        db.add(WelfarePublicationEmbargo(cohort_id=member.cohort_id))
    db.query(WelfarePublicationSource).filter_by(user_id=user_id).delete(synchronize_session=False)
    db.query(WelfarePublicationMember).filter_by(user_id=user_id).delete(synchronize_session=False)
    db.query(WelfareFeedback).filter_by(user_id=user_id).delete(synchronize_session=False)
    user.welfare_publication_opt_out = True
    db.flush()
