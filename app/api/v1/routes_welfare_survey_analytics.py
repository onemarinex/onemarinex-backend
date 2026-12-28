"""Current-scope survey analytics; no mutable feedback or identity endpoint."""
import csv
import io
from typing import Literal, Optional

from fastapi import APIRouter, Depends, Query, Response
from sqlalchemy.orm import Session

from app.api.v1.routes_auth import get_current_user
from app.db.models.user import User
from app.db.session import get_db
from app.services.welfare_survey_analytics import scoped_survey_payload

router = APIRouter()
Module = Literal["participation", "experience"]


@router.get("/{module}")
def survey_analytics(organization_id: int, module: Module, response: Response, start_month: str, end_month: str,
    port_id: Optional[int] = Query(None, gt=0), port_ids: Optional[list[int]] = Query(None),
    db: Session = Depends(get_db), actor: User = Depends(get_current_user)):
    payload = scoped_survey_payload(db, organization_id=organization_id, user_id=actor.id,
        module=module, start_month=start_month, end_month=end_month, port_id=port_id, port_ids=port_ids)
    response.headers["Cache-Control"] = "private, no-store"
    return payload


def _csv_cell(value):
    text = str(value)
    return "'" + text if text.lstrip().startswith(("=", "+", "-", "@")) or text.startswith(("\t", "\r", "\n")) else text


@router.get("/{module}/export")
def export_survey(organization_id: int, module: Module, start_month: str, end_month: str,
    port_id: Optional[int] = Query(None, gt=0), port_ids: Optional[list[int]] = Query(None),
    format: Literal["csv"] = "csv", db: Session = Depends(get_db), actor: User = Depends(get_current_user)):
    payload = scoped_survey_payload(db, organization_id=organization_id, user_id=actor.id,
        module=module, start_month=start_month, end_month=end_month, port_id=port_id, port_ids=port_ids, export=True)
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(["Scope", "Month", "Metric", "Value", "Applicable respondents"])
    writer.writerow(["Coverage", "", payload["coverage"], "", ""])
    for scope, month, survey in [("All selected approved ports", "Selected local months", payload["summary"])] + [
        ("All selected approved ports", row["month"], row["survey"]) for row in payload["trends"]] + [
        (row["port_name"], "Selected local months", row["survey"]) for row in payload["port_comparison"]]:
        writer.writerow([_csv_cell(scope), month, "Survey respondents", survey["respondents"] if survey["respondents"] is not None else "Withheld", ""])
        for key in ("obstacles", "went_ashore", "attempted_and_denied", "wanted_but_could_not", "did_not_attempt", "personal_choice",
                    "unable_to_go_ashore", "extra_charge_requested", "satisfaction"):
            if key not in survey:
                continue
            value = survey.get(key) or {}
            writer.writerow([_csv_cell(scope), month, key.replace("_", " "),
                value.get("percent") if value.get("percent") is not None else "Withheld",
                value.get("denominator") if value.get("denominator") is not None else "Withheld"])
        for key, question in survey["questions"].items():
            if question["status"] == "insufficient_sample":
                writer.writerow([_csv_cell(scope), month, key.replace("_", " "), "Withheld", "Withheld"])
            for answer in question["distribution"]:
                writer.writerow([_csv_cell(scope), month, _csv_cell(key.replace("_", " ") + ": " + answer["answer"]),
                    answer["respondents"], question.get("applicable_respondents", "Withheld")])
    return Response(output.getvalue(), media_type="text/csv; charset=utf-8", headers={
        "Cache-Control": "private, no-store",
        "Content-Disposition": f'attachment; filename="welfare-{module}-{start_month}-{end_month}.csv"',
    })
