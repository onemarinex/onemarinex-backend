"""Mobile numbers are stored as "+" and digits, however they were typed."""
import re

from pydantic import AfterValidator
from pydantic_core import PydanticCustomError
from sqlalchemy import func
from typing_extensions import Annotated

from app.db.models.user import User


def clean_phone(value: str) -> str:
    text = value.strip()
    digits = re.sub(r"[\s().-]", "", text.removeprefix("+"))
    if not re.fullmatch(r"[0-9]{7,15}", digits):
        raise PydanticCustomError("phone", "Enter a valid mobile number")
    return ("+" if text.startswith("+") else "") + digits


PhoneNumber = Annotated[str, AfterValidator(clean_phone)]


def phone_taken(db, number: str) -> bool:
    # Older rows were saved as typed, so spaces and punctuation are ignored on both sides.
    column = User.mobile_number
    for mark in "+ -().":
        column = func.replace(column, mark, "")
    return db.query(User.id).filter(column == number.lstrip("+")).first() is not None
