"""Snapshot the recipients of an SOS in the case transaction."""
from app.db.models.agent_profile import AgentProfile
from app.db.models.crew_assignment import CrewAssignment
from app.db.models.crew_profile import CrewProfile
from app.db.models.user import User
from app.services.email import SUPPORT_EMAIL
from app.services.sos_delivery_store import enqueue


def create_intents(db, sos, booking, user, profile):
    seen = set()

    def add(channel, key, destination, kind):
        identity = (channel, key)
        if identity in seen:
            return
        seen.add(identity)
        # Invalid contact data must not stop an SOS from being recorded.
        value = destination.strip() if isinstance(destination, str) else ""
        if len(value) > 255 or "\r" in value or "\n" in value:
            value = ""
        enqueue(db, sos_id=sos.id, channel=channel, recipient_key=key, destination=value, message_kind=kind)

    add("EMAIL", "ship", sos.sos_email, "SHIP")
    add("EMAIL", "support", SUPPORT_EMAIL, "SUPPORT")
    add("WHATSAPP", f"crew:{user.id}", user.mobile_number, "CREW")

    agency = db.query(AgentProfile).filter(AgentProfile.id == sos.agency_id).first() if sos.agency_id else None
    if agency and agency.user:
        add("WHATSAPP", f"user:{agency.user.id}", agency.user.mobile_number, "RESPONDER")
    admins = db.query(User).filter(User.role == "superadmin").all()
    for admin in admins:
        add("WHATSAPP", f"user:{admin.id}", admin.mobile_number, "RESPONDER")

    if sos.vessel_call_id:
        fellow_ids = [row[0] for row in db.query(CrewAssignment.crew_profile_id).filter(
            CrewAssignment.vessel_call_id == sos.vessel_call_id,
            CrewAssignment.ended_at.is_(None), CrewAssignment.signed_off_at.is_(None),
            ~CrewAssignment.pending_join, CrewAssignment.crew_profile_id.isnot(None),
            CrewAssignment.crew_profile_id != profile.id,
        ).all()]
        fellows = db.query(CrewProfile).join(User, User.id == CrewProfile.user_id).filter(CrewProfile.id.in_(fellow_ids)).all() if fellow_ids else []
        for fellow in fellows:
            if fellow.user:
                add("WHATSAPP", f"user:{fellow.user.id}", fellow.user.mobile_number, "RESPONDER")

    provider = booking.provider or booking.aggregator
    if provider and provider.user:
        add("WHATSAPP", f"provider:{provider.user.id}", provider.user.mobile_number, "PROVIDER")
