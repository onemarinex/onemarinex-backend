"""Organization survey views over the shared frozen publication catalogue."""
from datetime import datetime, timezone
import hashlib
import json
import re

from fastapi import HTTPException

from app.api.v1.routes_welfare import statistics
from app.db.models.port import Port
from app.db.models.port_geography import PortGeography
from app.db.models.welfare_organization import WelfareScopePort
from app.db.models.welfare_publication import WelfarePublicationPolicy, WelfarePublishedResponse
from app.services.port_time import strict_port_timezone
from app.services.welfare_access import current_welfare_member, may_access_welfare_aggregate
from app.services.welfare_disclosure import QUESTIONS, SURVEY_PUBLICATION_POLICY_VERSION, threshold
from app.services.welfare_publication import next_month, published_month_period

MODULE_QUESTIONS = {
    "participation": ("went_ashore", "difficulty", "barriers", "outcome", "nonparticipation_reason", "extra_charge"),
    "experience": ("satisfaction",),
}
COVERAGE = (
    "Voluntary crew-reported shore-leave surveys, not a port population estimate or facility visit rating. "
    "Only frozen, closed port-local months after publication activation are eligible. "
    "Older, open-month and privacy-protected responses remain withheld. "
    "Each respondent counts once for every port call they answered about."
)


def month_key(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-(0[1-9]|1[0-2])", value):
        raise HTTPException(422, "Use a local calendar month in YYYY-MM format.")
    try:
        return datetime.strptime(value, "%Y-%m").replace(tzinfo=timezone.utc)
    except ValueError:
        raise HTTPException(422, "Use a valid local calendar month.") from None


def _projection(rows, module, publication):
    result = statistics(rows, True, publication)
    keys = ("status", "suppressed", "respondents", "responses", "coverage_status", "coverage_note")
    summary = {key: result.get(key) for key in keys}
    summary["questions"] = {key: result["questions"][key] for key in MODULE_QUESTIONS[module]}
    if module == "participation":
        summary.update({key: result.get(key) for key in ("obstacles", "went_ashore", "wanted_but_could_not", "unable_to_go_ashore", "extra_charge_requested", "extra_charge_paid", "attempted_and_denied", "did_not_attempt", "personal_choice", "legacy_nonattempt_or_choice", "legacy_unable_or_denied", "barriers")})
    else:
        summary["satisfaction"] = result.get("satisfaction")
    return summary


def scoped_survey_release(db, *, organization_id, user_id, module, start_month, end_month,
                          port_id=None, port_ids=None, export=False):
    """Return a public payload and a private fingerprint for saved report revalidation."""
    if module not in MODULE_QUESTIONS:
        raise HTTPException(403, "Survey analytics are unavailable for this approved scope.")
    left, right = month_key(start_month), month_key(end_month)
    if right <= left or (right.year-left.year)*12 + right.month-left.month > 36:
        raise HTTPException(422, "Choose a local month range of at most three years, with an exclusive end month.")
    _, membership, scope = current_welfare_member(db, organization_id=organization_id, user_id=user_id, lock=True)
    countries = scope.countries if isinstance(scope.countries, list) and all(isinstance(code, str) and code for code in scope.countries) else []
    ports = (db.query(Port.id, Port.name).join(WelfareScopePort, WelfareScopePort.port_id == Port.id)
        .join(PortGeography, PortGeography.port_id == Port.id)
        .filter(WelfareScopePort.organization_id == organization_id, PortGeography.country_code.in_(countries))
        .order_by(Port.name, Port.id).with_for_update(of=(WelfareScopePort, PortGeography)).all())
    approved = {row.id: row.name for row in ports}
    if port_id is not None and port_ids is not None:
        raise HTTPException(422, "Choose one approved port selection.")
    chosen = [port_id] if port_id is not None else list(port_ids) if port_ids is not None else list(approved)
    if (not chosen or any(type(value) is not int or value <= 0 for value in chosen)
            or not set(chosen) <= set(approved)):
        raise HTTPException(403, "Survey analytics are unavailable for this approved scope.")
    chosen = sorted(set(chosen))
    if not may_access_welfare_aggregate(db, user_id=user_id, organization_id=organization_id,
        module=module, data_category="survey", aggregate_level="port", port_ids=set(chosen), export=export, lock=True):
        raise HTTPException(403, "Survey analytics are unavailable for this approved scope.")
    policy = db.get(WelfarePublicationPolicy, 1)
    compatible = policy is not None and (policy.policy_version, policy.minimum_respondents) == (SURVEY_PUBLICATION_POLICY_VERSION, threshold())
    rows = (db.query(WelfarePublishedResponse).filter(WelfarePublishedResponse.port_id.in_(chosen),
        WelfarePublishedResponse.month >= left, WelfarePublishedResponse.month < right).all()) if compatible else []
    ids = {row.id for row in rows}
    keys = ["population", "detail"] + ["question:"+key for key in QUESTIONS]
    keys += ["rate:"+key for key in ("difficulty", "extra_charge", "went_ashore", "satisfaction")]
    publication = {key: ids for key in keys}
    trends = []
    cursor = left
    while cursor < right:
        monthly = [row for row in rows if row.month.strftime("%Y-%m") == cursor.strftime("%Y-%m")]
        trends.append({"month": cursor.strftime("%Y-%m"), "survey": _projection(monthly, module, publication)})
        cursor = next_month(cursor)
    clock_rows = [{"port_name": approved[port], "timezone": strict_port_timezone(db, port_id=port)} for port in chosen]
    periods = [{**{key: value for key, value in period.items() if key != "port_id"},
        "port_name": approved[period["port_id"]]} for period in published_month_period(rows)]
    payload = {
        "module": module, "period": {"start_month": start_month, "end_month": end_month, "end_exclusive": True},
        "calendar": {"basis": "port-local", "ports": clock_rows, "published_periods": periods},
        "coverage": COVERAGE, "summary": _projection(rows, module, publication), "trends": trends,
        "port_comparison": [{"port_name": approved[port], "survey": _projection(
            [row for row in rows if row.port_id == port], module, publication)} for port in chosen],
    }
    support = {"policy": SURVEY_PUBLICATION_POLICY_VERSION, "threshold": threshold(), "module": module,
        "ports": chosen, "months": [start_month, end_month], "events": sorted(ids),
        "frozen_periods": periods, "current_clocks": clock_rows, "countries": scope.countries,
        "modules": scope.modules, "categories": scope.data_categories, "levels": scope.aggregate_levels,
        "export_allowed": scope.export_allowed, "membership_role": membership.role}
    fingerprint = hashlib.sha256(json.dumps(support, sort_keys=True).encode()).hexdigest()
    return payload, fingerprint


def scoped_survey_payload(db, **kwargs):
    return scoped_survey_release(db, **kwargs)[0]
