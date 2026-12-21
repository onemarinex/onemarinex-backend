"""Validate an owner workbook, then preview or apply one local PostgreSQL transaction."""
import argparse
from collections import Counter
import hashlib
from decimal import Decimal, InvalidOperation
import os
import re
from urllib.parse import urlsplit
from zipfile import BadZipFile

import openpyxl
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import SQLAlchemyError

HEADERS = ("Port ID", "SKU", "Category", "Product name", "Pack size",
           "Base price INR", "Image URL", "Stock", "Visibility", "Minimum quantity")
FIELDS = ("port_id", "sku", "category", "name", "pack_size", "base_price_inr",
          "image_url", "in_stock", "visibility", "min_qty")
DDL = """CREATE TABLE IF NOT EXISTS supplies_products (
    port_id integer NOT NULL REFERENCES ports(id), sku varchar(64) NOT NULL,
    category varchar(100) NOT NULL, name varchar(200) NOT NULL, pack_size varchar(80) NOT NULL,
    base_price_inr numeric(10,2) NOT NULL CHECK (base_price_inr > 0),
    image_url varchar(2048) NOT NULL, in_stock boolean NOT NULL,
    visibility varchar(16) NOT NULL CHECK (visibility IN ('Active','Hidden','Discontinued')),
    min_qty integer NOT NULL DEFAULT 1 CHECK (min_qty > 0),
    PRIMARY KEY(port_id, sku))"""
UPSERT = text("INSERT INTO supplies_products (" + ", ".join(FIELDS)
              + ") VALUES (" + ", ".join(":" + f for f in FIELDS)
              + ") ON CONFLICT(port_id,sku) DO UPDATE SET "
              + ", ".join(f"{f}=EXCLUDED.{f}" for f in FIELDS[2:]))


def parse(cells):
    if any(c.data_type in ('f', 'e', 'b') for c in cells):
        raise ValueError("use plain values only")
    return parse_values([c.value for c in cells], uploads=False)


def parse_values(raw, uploads=True):
    values = [str(v).strip() if v is not None else "" for v in raw]
    if len(values) not in (len(HEADERS) - 1, len(HEADERS)) or not all(v for i, v in enumerate(values) if i != 6):
        raise ValueError("complete all fields")
    port, sku, category, name, pack, base, image, stock, visibility = values[:9]
    # A workbook without the Minimum quantity column leaves existing minimums alone.
    minimum = values[9] if len(values) > 9 else None
    if minimum is not None and not re.fullmatch(r"[1-9][0-9]{0,3}", minimum):
        raise ValueError("enter a whole Minimum quantity from 1 to 9999")
    if not re.fullmatch(r"[0-9]{1,10}", port) or not 0 < int(port) <= 2147483647:
        raise ValueError("invalid Port ID")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", sku):
        raise ValueError("invalid SKU")
    for title, val, limit in [('Category', category, 100), ('Product name', name, 200),
                              ('Pack size', pack, 80), ('Image URL', image, 2048)]:
        if len(val) > limit:
            raise ValueError(f"{title} exceeds {limit} characters")
    if not re.fullmatch(r"[0-9]{1,8}(?:[.][0-9]{1,2})?", base) or Decimal(base) <= 0:
        raise ValueError("enter a positive INR price with at most two decimal places")
    try:
        from app.services.supplies_images import catalog_image
    except ModuleNotFoundError:  # standalone `python scripts/import_supplies.py`
        import sys
        sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        from app.services.supplies_images import catalog_image
    if not image and stock != 'Out of stock':
        raise ValueError("add an Image URL or mark the product Out of stock")
    try:
        # Workbooks cannot name uploads: their keys are unverifiable here and may be private.
        if image:
            catalog_image(image, uploads)
    except ValueError:
        raise ValueError("enter a public HTTPS image URL (no credentials, private hosts or uploaded-image links)")
    if stock not in ('In stock', 'Out of stock') or visibility not in ('Active', 'Hidden', 'Discontinued'):
        raise ValueError("use the Stock and Visibility dropdowns")
    return (int(port), sku.upper(), category, name, pack, Decimal(base), image, stock == 'In stock', visibility,
            None if minimum is None else int(minimum))


def read(path):
    book = openpyxl.load_workbook(path, read_only=True, data_only=False, keep_links=False)
    try:
        if 'Products' not in book.sheetnames:
            raise ValueError("missing Products sheet")
        sheet = book['Products']
        if (sheet.max_row or 0) > 50001 or (sheet.max_column or 0) > len(HEADERS):
            raise ValueError("use at most ten columns and 50000 products")
        rows = sheet.iter_rows()
        header = tuple(c.value for c in next(rows, ()))
        if header not in (HEADERS, HEADERS[:-1]):
            raise ValueError("restore the original Products headers in row 1")
        result, errors = {}, []
        for number, cells in enumerate(rows, 2):
            if all(c.value is None for c in cells):
                continue
            try:
                if len(cells) < len(header):
                    raise ValueError("complete all fields")
                record = parse(cells)
                if record[:2] in result:
                    raise ValueError("duplicate Port ID and SKU")
                result[record[:2]] = record
            except ValueError as exc:
                errors.append(f"Row {number}: {exc}")
        if errors:
            raise ValueError("\n".join(errors))
        if not result:
            raise ValueError("no product rows to import")
        return result
    finally:
        book.close()


def digest(conn, port_id):
    """Catalog revision for one port. Any manual edit between preview and apply changes it."""
    rows = conn.execute(text("SELECT " + ", ".join(FIELDS) + ", secondary_images FROM supplies_products"
                             " WHERE port_id=:pid ORDER BY sku"), {"pid": port_id}).all()
    return hashlib.sha256(repr([tuple(row) for row in rows]).encode()).hexdigest()


def sync(conn, records, apply=False):
    conn.execute(text("SET LOCAL lock_timeout='5s'"))
    ports = sorted({k[0] for k in records})
    active = dict(conn.execute(text("SELECT id,name FROM ports WHERE is_active AND id=ANY(:ids) FOR SHARE"),
                               {"ids": ports}).all())
    if set(ports) != set(active):
        raise ValueError(f"Unknown or inactive port IDs: {sorted(set(ports)-set(active))}")
    if apply:
        conn.execute(text(DDL))
        conn.execute(text("LOCK TABLE supplies_products IN SHARE ROW EXCLUSIVE MODE"))
    old = {}
    if conn.scalar(text("SELECT to_regclass('supplies_products') IS NOT NULL")):
        for row in conn.execute(text("SELECT " + ", ".join(FIELDS)
                                     + " FROM supplies_products WHERE port_id=ANY(:ids)"), {"ids": ports}):
            old[row[:2]] = tuple(row)
    changes = []
    counts = {p: Counter() for p in ports}
    for key, record in records.items():
        if record[-1] is None:
            record = record[:-1] + (old[key][-1] if key in old else 1,)
        action = "new" if key not in old else "unchanged" if old[key] == record else "updated"
        counts[key[0]][action] += 1
        if action != "unchanged":
            changes.append(dict(zip(FIELDS, record)))
    if apply and changes:
        conn.execute(UPSERT, changes)
    for port, n in counts.items():
        print(f"{active[port]} ({port})   {n['new']} new   {n['updated']} updated   {n['unchanged']} unchanged")
    return counts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file")
    parser.add_argument("--apply", action="store_true", help="Create the catalog if needed and commit all valid rows")
    parser.add_argument("--validate-only", action="store_true", help="Check workbook without a database")
    args = parser.parse_args()
    if args.apply and args.validate_only:
        parser.error("choose one mode")
    try:
        records = read(args.file)
        print(f"{len(records)} valid product rows")
        if args.validate_only:
            return
        raw = os.environ.get("SUPPLIES_DATABASE_URL")
        if not raw:
            parser.error("set SUPPLIES_DATABASE_URL to the local PostgreSQL database")
        url = make_url(raw)
        if url.drivername not in ("postgresql", "postgresql+psycopg2") or url.host not in ("127.0.0.1", "localhost", "::1") or url.query or not url.database:
            parser.error("use a local PostgreSQL URL with a database name and no query parameters")
        with create_engine(url).begin() as conn:
            sync(conn, records, args.apply)
        print("Committed." if args.apply else "Preview only. No changes made.")
    except (ValueError, OSError, BadZipFile, InvalidOperation, openpyxl.utils.exceptions.InvalidFileException) as exc:
        parser.error(str(exc))
    except SQLAlchemyError as exc:
        parser.error(f"Database operation failed ({type(exc).__name__}). Check connection, ports table and permissions.")


if __name__ == "__main__":
    main()
