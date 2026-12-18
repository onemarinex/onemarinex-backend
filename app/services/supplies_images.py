"""Normalized PNGs are kept transactional with the product or private request."""
from io import BytesIO
import re
from uuid import uuid4

from fastapi import HTTPException
from PIL import Image
from sqlalchemy import text

from app.services.branding_images import clean_logo
from app.api.v1.routes_welfare_facilities import public_image_url

# Reserved pseudo-URL so CSV/XLSX and pre-gallery catalog records remain compatible.
PREFIX = "https://media.supplies.invalid/"


def store(db, encoded, private):
    if not isinstance(encoded, str) or len(encoded) > 2800000:
        raise HTTPException(422, "Choose a PNG or JPEG up to 2 MB.")
    content = clean_logo(encoded)
    thumb = BytesIO()
    with Image.open(BytesIO(content)) as image:
        image.thumbnail((300, 300))
        image.save(thumb, "PNG")
    key = uuid4().hex
    db.execute(text("""INSERT INTO supplies_media(id,private,content,thumbnail)
        VALUES (:key,:private,:content,:thumb)"""),
        dict(key=key, private=private, content=content, thumb=thumb.getvalue()))
    return key


def gallery(db, values):
    if not isinstance(values, list) or not 1 <= len(values) <= 12:
        raise HTTPException(422, "Choose between one and twelve product images.")
    result = []
    for value in values:
        if isinstance(value, dict) and 'upload' in value:
            url = PREFIX + store(db, value['upload'], False)
        elif isinstance(value, str) and value.startswith(PREFIX):
            # Only an existing public upload; private request photos share this table.
            url = value
            if not db.scalar(text("SELECT 1 FROM supplies_media WHERE id=:id AND NOT private"),
                             {"id": url[len(PREFIX):]}):
                raise HTTPException(422, "Unknown catalog image.")
        else:
            try:
                url = public_image_url(value)
            except ValueError:
                raise HTTPException(422, "Use a public HTTPS image link.")
        if url not in result:
            result.append(url)
    return result


def catalog_image(value, uploads):
    """Shared crew policy; reserved upload URLs only where gallery() has already checked them."""
    if uploads and isinstance(value, str) and re.fullmatch(re.escape(PREFIX) + "[a-f0-9]{32}", value):
        return value
    return public_image_url(value)
