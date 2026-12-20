"""Current roster projection shared by vessel details, counts and agent scope."""
from dataclasses import dataclass

from app.db.models.crew_assignment import CrewAssignment
from app.db.models.crew_profile import CrewProfile
from app.db.models.vessel_crew import VesselCrew
from app.services.vessel_lifecycle import operational_call


@dataclass
class Roster:
    manifest: list[VesselCrew]
    assignments: list[CrewAssignment]
    has_records: bool

    @property
    def joins(self):
        return [a for a in self.assignments if a.vessel_crew_id is None]

    @property
    def count(self):
        return len(self.manifest) + len(self.joins)

    @property
    def eligible_count(self):
        return sum(bool(c.shore_pass_eligible) for c in self.manifest + self.joins)


def roster(vessel):
    """Retain a sailed vessel's manifest for history. Never revive a closed
    assignment on an open call merely because its original manifest still exists.
    """
    call = operational_call(vessel)
    manifest = list(vessel.crew_manifest)
    if call is None or call.ended_at is not None:
        return Roster(manifest, [], bool(manifest))
    rows = call.crew_assignments
    onboard = [a for a in rows if a.movement_status == "ONBOARD"]
    covered = {a.vessel_crew_id for a in rows}
    current = {a.vessel_crew_id for a in onboard}
    visible = [m for m in manifest if m.id not in covered or m.id in current]
    return Roster(visible, onboard, bool(rows or manifest))


def roster_profile_ids(db, vessels):
    ids, aliases = set(), set()
    for vessel in vessels:
        snapshot = roster(vessel)
        ids.update(a.crew_profile_id for a in snapshot.assignments if a.crew_profile_id)
        linked = {a.vessel_crew_id for a in snapshot.assignments if a.crew_profile_id}
        aliases.update(m.hp_id for m in snapshot.manifest if m.id not in linked and m.hp_id)
    if aliases:
        ids.update(i for (i,) in db.query(CrewProfile.id).filter(CrewProfile.hpid.in_(aliases)))
    return sorted(ids)


def refresh_count(db, vessel):
    """Rebuild the compatibility count after a manifest or membership write."""
    db.flush()
    db.expire(vessel, ["calls", "crew_manifest"])
    call = operational_call(vessel)
    if call is not None:
        db.expire(call, ["crew_assignments"])
    vessel.crew_count = roster(vessel).count
    db.flush()
    return vessel.crew_count
