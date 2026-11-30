"""Refuse to start rather than start broken.

The startup guards in `app.main` each catch their own exception and log it, so
a guard that fails leaves the application booting normally with a column the
ORM declares and the database does not have. Every query touching that table
then fails, and the deployment reports success throughout.

An app that is down and says so gets rolled back in minutes. An app that is up
and broken gets discovered by a user. DigitalOcean aborts a deployment whose
process exits, and the previous version keeps serving -- which is the outcome
worth having, so this raises.

Every column every model declares is checked against the live database, for
every table that exists (create_all builds missing tables). A declared column
the database lacks fails every query on that table: on 30 November 2026 nine
such columns -- none on the old hand-picked list -- passed this check and took
sign-in down. GUARDED_COLUMNS stays as the named record of guard-owned columns.
"""

from __future__ import annotations

import logging

from sqlalchemy import inspect

from app.db.session import engine

logger = logging.getLogger("app.startup")


# Tables whose columns are added by an `ensure_*` guard rather than by a
# migration, with the columns that must exist for the ORM's own SELECT to
# parse.
GUARDED_COLUMNS: dict[str, tuple[str, ...]] = {
    "vessel_role_claims": ("fleet_group", "declared_vessel_name", "fleet_import_id"),
    # chat_binding_at (nullable) is a lower bound of chat visibility in
    # app.services.chat_eligibility; without it every assignment query fails.
    "crew_assignments": ("public_ref", "source", "chat_binding_at"),
    "driver_magic_links": ("expires_at", "revoked_at"),
    "incidents": ("occurred_at",),
    "crew_sos_timeline_events": ("actor_user_id", "actor_role", "status_version"),
    "incident_notes": ("author_user_id",),
    # otp_failed_attempts is NOT NULL and the ORM selects all three, so a
    # failed guard breaks every query against the busiest table in the app.
    # cab_bookings used to sit in DELIBERATELY_UNVERIFIED, and these columns
    # slipped in under that exemption because the coverage test only asked
    # whether the *table* had been considered. It now asks about columns.
    "cab_bookings": ("otp_failed_attempts", "otp_last_attempt_at", "otp_locked_until",
                     "final_return_latitude", "final_return_longitude", "final_return_at",
                     "quote_snapshot", "final_fare"),
    # Found by the NOT NULL rule below rather than chosen: this one was
    # exempt and should never have been. If it is ever absent, every INSERT
    # into aggregator_profiles is already failing, so refusing to start is
    # not a new risk -- it is the existing one, reported.
    "aggregator_profiles": ("provider_type",),
    "ports": ("canonical_key", "crew_visible"),
    "vessel_calls": ("port_timezone",),
    "vendors": ("commission_percentage",),
    "pricing_rules": ("price_per_extra_hour",),
    # failed_auth_attempts is NOT NULL: a guard that fails to add it takes
    # every sign-in down, which is the whole application.
    "users": ("failed_auth_attempts", "last_auth_attempt_at", "auth_locked_until",
              "welfare_publication_opt_out"),
    # 30 Nov 2026 outage: declared by models, added by no guard until ensure_unguarded_model_columns.
    "crew_sos_requests": ("client_request_id", "location_captured_at", "location_accuracy_m", "status_version"),
    "password_resets": ("driver_id",),
    "pubs": ("pub_type", "category", "best_for"),
    "drivers": ("failed_auth_attempts", "last_auth_attempt_at", "auth_locked_until"),
    # The reminder scheduler selects every column; without them it fails each
    # tick and crew get no return reminder at all.
    "shore_pass_reminders": ("status", "attempt_count", "attempt_id", "outcome_code",
                             "provider_reference", "claimed_at", "finished_at"),
    # Every FacilityScan query selects event_key; without it scans fail.
    "facility_scans": ("event_key",),
    # Every CrewProfile query selects it; F05-09 signup linkage state.
    "crew_profiles": ("linkage_status",),
    # Every CompanyInvitation query selects them; F13-02 delivery record.
    "company_invitations": ("delivery_status", "delivery_attempts"),
}

# Columns that gain their place at startup and are deliberately NOT verified,
# for one reason: these guards shipped in earlier releases and the running
# application demonstrably selects them today, so they are not a deployment
# risk -- whereas verifying them would block every future deploy if any one
# were absent for a benign reason nobody can check without production access.
#
# Keyed by column, not by table. A table-level exemption is too coarse: a new
# column on an already-exempt table inherits an exemption written about
# different columns, which is exactly how the cab_bookings OTP counters were
# nearly shipped unverified.
DELIBERATELY_UNVERIFIED: dict[str, frozenset[str]] = {
    "agent_profiles": frozenset({"agency_logo_url", "agency_rules", "support_number"}),
    "cab_bookings": frozenset({"vessel_id"}),
    "crew_profiles": frozenset({"selected_vessel_id"}),
    "notifications": frozenset({"audience_type", "target_vessel_ids"}),
    "port_rules": frozenset({"timezone"}),
    "vessels": frozenset({"shore_pass_valid_upto"}),
}


def missing_guarded_columns() -> dict[str, list[str]]:
    """Guarded columns the database does not have. Empty when healthy."""
    inspector = inspect(engine)
    tables = set(inspector.get_table_names())
    missing: dict[str, list[str]] = {}
    for table, required in GUARDED_COLUMNS.items():
        if table not in tables:
            # A table that does not exist at all is create_all's job, and it
            # does that reliably. Not this function's failure to report.
            continue
        present = {column["name"] for column in inspector.get_columns(table)}
        absent = [name for name in required if name not in present]
        if absent:
            missing[table] = absent
    return missing


def missing_model_columns() -> dict[str, list[str]]:
    """Columns any ORM model declares that its existing table lacks. Empty when healthy."""
    import app.db.base  # noqa: F401  registers every model
    from app.db.base import Base

    inspector = inspect(engine)
    tables = set(inspector.get_table_names())
    missing: dict[str, list[str]] = {}
    for table in Base.metadata.sorted_tables:
        if table.name not in tables:
            continue
        present = {column["name"] for column in inspector.get_columns(table.name)}
        absent = [column.name for column in table.columns if column.name not in present]
        if absent:
            missing[table.name] = absent
    return missing


def verify_critical_schema() -> None:
    """Raise if any model column is missing. Called last, after every guard."""
    missing = missing_guarded_columns()
    for table, columns in missing_model_columns().items():
        missing[table] = sorted(set(missing.get(table, [])) | set(columns))
    if not missing:
        logger.info("schema verification passed: every model column present")
        return

    detail = "; ".join(
        f"{table} is missing {', '.join(columns)}"
        for table, columns in sorted(missing.items())
    )
    logger.error("schema verification FAILED: %s", detail)
    raise RuntimeError(
        "Refusing to start: a startup schema guard did not apply, so the "
        f"database is missing columns the application selects. {detail}. "
        "The most likely cause is an ALTER TABLE that could not take its lock "
        "within the timeout -- retrying the deployment when the table is "
        "quieter usually resolves it. Starting anyway would serve a broken "
        "application that reports healthy."
    )
