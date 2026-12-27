"""Fail-closed checks for future organization-scoped aggregate endpoints.

Callers must derive the port IDs from the source records they will disclose,
not from an untrusted request filter. Empty/unknown coverage is not authorized.
"""
from datetime import datetime, timezone

from sqlalchemy.orm import Session

from app.db.models.port_geography import PortGeography
from app.db.models.welfare_organization import WelfareMembership, WelfareOrganization, WelfareScope, WelfareScopePort


def _contains(values, value):
    return (isinstance(values, list) and all(isinstance(item, str) and item for item in values)
            and isinstance(value, str) and bool(value) and value in values)


def may_access_welfare_aggregate(
    db: Session, *, user_id: int, organization_id: int, module: str,
    data_category: str, aggregate_level: str, port_ids: set[int], export: bool = False, lock: bool = False,
) -> bool:
    """Check current membership, scope, reviewed geography and export rights."""
    if not isinstance(port_ids, (set, frozenset)) or not port_ids or any(type(port_id) is not int or port_id <= 0 for port_id in port_ids):
        return False
    now = datetime.now(timezone.utc)
    if lock:
        # Serialize with membership and organization changes before locking dependent rows.
        organization = (db.query(WelfareOrganization).filter_by(id=organization_id)
                        .populate_existing().with_for_update().first())
        if not organization or organization.status != "ACTIVE":
            return False
    query = (db.query(WelfareMembership, WelfareScope)
        .join(WelfareOrganization, WelfareOrganization.id == WelfareMembership.organization_id)
        .join(WelfareScope, WelfareScope.organization_id == WelfareOrganization.id)
        .populate_existing()
        .filter(WelfareMembership.user_id == user_id, WelfareOrganization.id == organization_id,
                WelfareOrganization.status == "ACTIVE", WelfareMembership.enabled.is_(True),
                WelfareScope.effective_from <= now,
                (WelfareScope.effective_until.is_(None) | (WelfareScope.effective_until > now))))
    result = (query.with_for_update(of=(WelfareMembership, WelfareScope)) if lock else query).one_or_none()
    if not result:
        return False
    membership, scope = result
    if membership.role not in ("ADMIN", "ANALYST", "VIEWER"):
        return False
    if export and (not scope.export_allowed or membership.role == "VIEWER"):
        return False
    if not (_contains(scope.modules, module) and _contains(scope.data_categories, data_category)
            and _contains(scope.aggregate_levels, aggregate_level)):
        return False
    port_query = (db.query(WelfareScopePort.port_id, PortGeography.country_code)
        .join(PortGeography, PortGeography.port_id == WelfareScopePort.port_id)
        .filter(WelfareScopePort.organization_id == organization_id,
                WelfareScopePort.port_id.in_(port_ids)))
    ports = (port_query.with_for_update() if lock else port_query).all()
    return (len(ports) == len(port_ids)
            and all(_contains(scope.countries, country) for _, country in ports))


def current_welfare_member(db: Session, *, organization_id: int, user_id: int, admin: bool = False, lock: bool = False):
    """Current workspace identity; writes serialize with membership/scope changes."""
    from fastapi import HTTPException
    denied = HTTPException(404, "Welfare workspace is unavailable.", headers={"Cache-Control": "private, no-store"})
    if lock:
        organization = (db.query(WelfareOrganization).filter_by(id=organization_id)
                        .populate_existing().with_for_update().one_or_none())
        if not organization or organization.status != "ACTIVE":
            raise denied
    now = datetime.now(timezone.utc)
    result = (db.query(WelfareOrganization, WelfareMembership, WelfareScope)
        .join(WelfareMembership, WelfareMembership.organization_id == WelfareOrganization.id)
        .join(WelfareScope, WelfareScope.organization_id == WelfareOrganization.id)
        .populate_existing()
        .filter(WelfareOrganization.id == organization_id, WelfareOrganization.status == "ACTIVE",
                WelfareMembership.user_id == user_id, WelfareMembership.enabled.is_(True),
                WelfareMembership.role.in_(("ADMIN", "ANALYST", "VIEWER")),
                WelfareScope.effective_from <= now,
                (WelfareScope.effective_until.is_(None) | (WelfareScope.effective_until > now)))
        .one_or_none())
    if result is None or (admin and result[1].role != "ADMIN"):
        raise denied
    return result


def approved_ports(db: Session, organization_id: int, scope):
    """(id, name) of the ports in the organization's scope whose reviewed country is also approved."""
    from app.db.models.port import Port

    countries = scope.countries if isinstance(scope.countries, list) and all(isinstance(code, str) and code for code in scope.countries) else []
    return (db.query(Port.id, Port.name)
        .join(WelfareScopePort, WelfareScopePort.port_id == Port.id)
        .join(PortGeography, PortGeography.port_id == Port.id)
        .filter(WelfareScopePort.organization_id == organization_id, PortGeography.country_code.in_(countries))
        .order_by(Port.name, Port.id).all())
