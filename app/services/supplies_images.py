"""Normalized PNGs are kept transactional with the product or private request."""
import asyncio
from io import BytesIO
import re
from uuid import uuid4

from fastapi import HTTPException
import httpx
from PIL import Image
from sqlalchemy import text

from app.services.branding_images import clean_logo
from app.api.v1.routes_welfare_facilities import public_image_url

# Reserved pseudo-URL so CSV/XLSX and pre-gallery catalog records remain compatible.
PREFIX = "https://media.supplies.invalid/"
CATALOG_HOST = "https://heyportssupplies.sgp1.digitaloceanspaces.com"
_thumbnails: dict[str, bytes] = {}
_fetching = asyncio.Semaphore(12)
_client = None


def _shrink(content):
    with Image.open(BytesIO(content), formats=("JPEG", "PNG", "WEBP")) as image:
        if image.width * image.height > 40_000_000:
            return None
        image.draft("RGB", (640, 640))
        image.thumbnail((320, 320))
        out = BytesIO()
        image.convert("RGBA" if "A" in image.getbands() or "transparency" in image.info else "RGB").save(
            out, "WEBP", quality=72)
        return out.getvalue()


def _photo_store():
    """One connection pool per event loop: a new connection per photo made every first view slow."""
    global _client
    loop = asyncio.get_running_loop()
    if _client is None or _client[0] is not loop:
        _client = (loop, httpx.AsyncClient(timeout=10))
    return _client[1]


async def catalog_thumbnail(folder, name):
    """Only the owner's own photo store is ever contacted; the address is built here, never supplied."""
    if not re.fullmatch(r"supply-images-[0-9]{1,2}", folder) or not re.fullmatch(r"[a-f0-9]{64}\.(jpg|png|webp)", name):
        return None
    if name in _thumbnails:
        return _thumbnails[name]
    try:
        async with _fetching:
            response = await _photo_store().get(f"{CATALOG_HOST}/{folder}/originals/{name[:2]}/{name}")
        if response.status_code != 200 or len(response.content) > 10_000_000:
            return None
        content = await asyncio.to_thread(_shrink, response.content)
    except (httpx.HTTPError, OSError, ValueError, Image.DecompressionBombError):
        return None
    if content:
        # shortcut: about 25 MB kept per process, the browser and CDN cache the rest; use a shared store beyond that.
        while len(_thumbnails) >= 2500:
            _thumbnails.pop(next(iter(_thumbnails)), None)
        _thumbnails[name] = content
    return content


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
