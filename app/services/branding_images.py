"""Normalize tenant branding images; never retain uploaded file metadata."""
import base64
import binascii
import io
import warnings

from fastapi import HTTPException
from pydantic import BaseModel, Field
from PIL import Image, UnidentifiedImageError


class LogoIn(BaseModel):
    content: str = Field(max_length=2800000)


def clean_logo(encoded):
    try:
        data = base64.b64decode(encoded, validate=True)
        if not data or len(data) > 2000000:
            raise ValueError()
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(data)) as image:
                if (
                    image.format not in ("PNG", "JPEG")
                    or image.width * image.height > 16000000
                ):
                    raise ValueError()
                image.load()
                normalized = image.convert("RGBA")
                normalized.info.clear()
                normalized.thumbnail((1024, 1024))
                output = io.BytesIO()
                normalized.save(output, format="PNG")
                return output.getvalue()
    except (
        ValueError,
        binascii.Error,
        UnidentifiedImageError,
        OSError,
        Image.DecompressionBombError,
        Image.DecompressionBombWarning,
    ):
        raise HTTPException(
            422, "Use a valid PNG or JPEG, at most 2 MB and 16 million pixels."
        ) from None


