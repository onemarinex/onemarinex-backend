"""Current welfare organization membership, checked on every request."""
from fastapi import APIRouter, Depends, Response
from sqlalchemy.orm import Session

from app.api.v1.routes_auth import get_current_user
from app.db.models.user import User
from app.db.models.port import Port
from app.db.models.port_geography import PortGeography
from app.db.models.welfare_organization import WelfareScopePort
from app.services.welfare_access import current_welfare_member
from app.services.port_time import strict_port_timezone
from app.db.session import get_db

router = APIRouter()


@router.get("/{organization_id}/me")
def organization_me(organization_id: int, response: Response, db: Session = Depends(get_db),
                    actor: User = Depends(get_current_user)):
    organization, membership, scope = current_welfare_member(db, organization_id=organization_id, user_id=actor.id)
    response.headers["Cache-Control"] = "no-store"
    countries = scope.countries if isinstance(scope.countries, list) and all(isinstance(code, str) and code for code in scope.countries) else []
    ports = (db.query(Port.id, Port.name)
        .join(WelfareScopePort, WelfareScopePort.port_id == Port.id)
        .join(PortGeography, PortGeography.port_id == Port.id)
        .filter(WelfareScopePort.organization_id == organization_id, PortGeography.country_code.in_(countries))
        .order_by(Port.name, Port.id).all())
    return {"organization_id": organization.id, "legal_name": organization.legal_name,
            "membership_role": membership.role, "modules": scope.modules,
            "data_categories": scope.data_categories, "aggregate_levels": scope.aggregate_levels,
            "export_allowed": bool(scope.export_allowed and membership.role in ("ADMIN", "ANALYST")),
            "ports": [{"id": port.id, "name": port.name, "timezone": strict_port_timezone(db, port_id=port.id)} for port in ports]}
