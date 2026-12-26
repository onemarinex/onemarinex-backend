"""Linking a vessel's manifest rows to the crew profiles that own the records.

A VesselCrew row is what the agent uploaded; a CrewProfile is the account the
crew member signed in with. Everything a report wants to count — shore passes,
cab trips, SOS alerts — hangs off the profile, so a report is only as complete
as this join.

Matching on HPID alone is not enough. HPID is generated from passport plus
nationality, so a manifest that spells the nationality differently from the
crew member's own registration produces a different HPID for the same person
(the historical IN/IND mismatch), and their records silently drop out of every
report. Passport closes that gap.

What this deliberately does *not* answer is which vessel a past record belongs
to. A crew member who sails on one ship and later joins another is on both
manifests, so both vessels match them here — correctly, because they really
were crew on both. Attributing an SOS or a trip by asking who is on the
manifest therefore drags their whole history onto whichever ship they joined
most recently. Records carrying their own vessel stamp must be attributed by
that stamp; this join is only the fallback for rows written before the stamp
existed. See `vessel_matches_record` below.
"""
from typing import List, Optional

from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from app.db.models.crew_profile import CrewProfile
from app.db.models.vessel_crew import VesselCrew


def _normalized(values) -> List[str]:
    return sorted({str(v).strip().upper() for v in values if v and str(v).strip()})


def vessel_crew_profiles(db: Session, vessel) -> List[CrewProfile]:
    """Every crew profile belonging to `vessel`'s manifest.

    Ordered by id so callers get a stable result. Returns [] for a vessel whose
    manifest has no registered crew.
    """
    manifest = db.query(VesselCrew).filter(VesselCrew.vessel_id == vessel.id).all()
    hp_ids = _normalized(row.hp_id for row in manifest)
    passports = _normalized(row.passport_number for row in manifest)

    # Both clauses are scoped to *this* vessel's manifest, so they answer
    # "is this person on the crew list" and nothing wider.
    #
    # There used to be a third clause matching CrewProfile.vessel against the
    # vessel name. It was the one that over-reached: it claimed any profile
    # naming this ship whether or not the manifest listed them. Measured across
    # the local fleet it pulled in a profile that was on no manifest, while
    # recovering nobody the passport clause had not already found.
    clauses = []
    if hp_ids:
        clauses.append(func.upper(func.trim(CrewProfile.hpid)).in_(hp_ids))
    if passports:
        clauses.append(func.upper(func.trim(CrewProfile.passport_number)).in_(passports))

    if not clauses:
        return []
    return db.query(CrewProfile).filter(or_(*clauses)).order_by(CrewProfile.id).all()


def vessel_crew_profile_ids(db: Session, vessel) -> List[int]:
    return [profile.id for profile in vessel_crew_profiles(db, vessel)]


class RosterMember:
    """One person on a vessel's crew list.

    Counting people ashore used to key on the crew *profile* — the account they
    signed in with. Anyone on the manifest who had never registered therefore
    had no id to count, and silently vanished: a cab booked for three came out
    as one person ashore, because only the crew member who did the booking had
    an account.

    `key` is a stable identity that exists whether or not they registered, so
    the manifest decides who is aboard and the account is only how their own
    records are found.
    """

    __slots__ = ("key", "profile_id", "hpid", "name", "eligible")

    def __init__(self, key, profile_id, hpid, name, eligible):
        self.key = key
        self.profile_id = profile_id
        self.hpid = hpid
        self.name = name
        self.eligible = eligible


class VesselRoster:
    """A vessel's crew list, with the lookups a report needs."""

    def __init__(self, members: List[RosterMember]):
        self.members = members
        self.profile_ids = [m.profile_id for m in members if m.profile_id]
        self._key_by_profile = {m.profile_id: m.key for m in members if m.profile_id}
        self._key_by_hpid = {m.hpid: m.key for m in members if m.hpid}
        self.eligible_keys = {m.key for m in members if m.eligible}

    def key_for_profile(self, profile_id) -> Optional[str]:
        return self._key_by_profile.get(profile_id)

    def key_for_hpid(self, hpid) -> Optional[str]:
        if not hpid:
            return None
        return self._key_by_hpid.get(str(hpid).strip().upper())

    def __len__(self):
        return len(self.members)


def vessel_roster(db: Session, vessel) -> VesselRoster:
    """Everyone on `vessel`'s manifest, registered or not."""
    manifest = db.query(VesselCrew).filter(VesselCrew.vessel_id == vessel.id).all()
    profiles = vessel_crew_profiles(db, vessel)

    from app.services.crew_identity import normalize_passport_number
    from app.services.crew_reference import normalize_nationality

    def _identity(record):
        passport = normalize_passport_number(record.passport_number)
        nationality = normalize_nationality(record.nationality)
        return (passport, nationality) if passport and nationality else None

    # HP-06 / D07: keyed on the (passport, nationality) pair, and a key two
    # profiles share maps to nobody -- never to whichever was read last.
    by_identity = {}
    for profile in profiles:
        key = _identity(profile)
        if key is not None:
            by_identity[key] = None if key in by_identity else profile

    members = []
    for row in manifest:
        hpid = (row.hp_id or "").strip().upper() or None
        key = _identity(row)
        profile = by_identity.get(key) if key else None
        members.append(RosterMember(
            # HPID is the identity the rest of the system types and stores;
            # the manifest row id only stands in when a row has none.
            key=hpid or f"manifest:{row.id}",
            profile_id=profile.id if profile else None,
            hpid=hpid,
            name=row.name,
            eligible=bool(row.shore_pass_eligible),
        ))
    return VesselRoster(members)


def vessel_call_roster(db: Session, vessel_call) -> VesselRoster:
    """Historical crew roster captured by one immutable vessel call."""
    from app.db.models.crew_assignment import CrewAssignment

    assignments = db.query(CrewAssignment).filter(
        CrewAssignment.vessel_call_id == vessel_call.id
    ).order_by(CrewAssignment.id).all()
    members = []
    for row in assignments:
        hpid = (row.hpid or "").strip().upper() or None
        members.append(RosterMember(
            key=hpid or f"assignment:{row.id}",
            profile_id=row.crew_profile_id,
            hpid=hpid,
            name=row.crew_name,
            eligible=bool(row.shore_pass_eligible),
        ))
    return VesselRoster(members)


def onboard_and_eligible(db: Session, vessel_call) -> tuple:
    """(people aboard, of them shore-leave eligible) now, or when the call closed.

    Departure ends every open assignment, so a closed call is read as it stood
    at that moment. Planned joiners and anyone signed off earlier are not aboard.
    """
    from app.db.models.crew_assignment import CrewAssignment
    from app.services.crew_identity import normalize_passport_number
    from app.services.crew_reference import normalize_nationality

    closed = vessel_call.ended_at
    people = {}
    for row in db.query(CrewAssignment).filter(
        CrewAssignment.vessel_call_id == vessel_call.id,
        ~CrewAssignment.pending_join,
        or_(CrewAssignment.ended_at.is_(None), CrewAssignment.ended_at >= closed) if closed
        else CrewAssignment.ended_at.is_(None),
        or_(CrewAssignment.signed_off_at.is_(None), CrewAssignment.signed_off_at >= closed) if closed
        else CrewAssignment.signed_off_at.is_(None),
    ).order_by(CrewAssignment.id):
        passport = normalize_passport_number(row.passport_number)
        person = row.crew_profile_id or (passport and (passport, normalize_nationality(row.nationality))) or f"assignment:{row.id}"
        people[person] = bool(row.shore_pass_eligible)
    return len(people), sum(people.values())


def vessel_matches_record(vessel, stamped_vessel: Optional[str]) -> Optional[bool]:
    """Does a record stamped `stamped_vessel` belong to `vessel`?

    Returns True/False when the record names a vessel, and None when it does not
    — the caller then falls back to manifest linkage, which is all a row written
    before the stamp existed can offer.

    Compared case- and whitespace-insensitively because the stamp is a free
    string copied from the crew profile, not a foreign key.
    """
    stamp = (stamped_vessel or "").strip().upper()
    if not stamp:
        return None
    return stamp == (vessel.name or "").strip().upper()


def filter_records_for_vessel(vessel, records, stamp_of) -> list:
    """Keep the records belonging to `vessel`.

    `stamp_of` reads the vessel name off one record. Records naming a different
    vessel are dropped; records naming none are kept, since manifest linkage is
    the only signal they have.
    """
    kept = []
    for record in records:
        verdict = vessel_matches_record(vessel, stamp_of(record))
        if verdict is False:
            continue
        kept.append(record)
    return kept
