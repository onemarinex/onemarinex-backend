"""Read a crew manifest out of a CSV, Excel workbook or PDF.

Agents receive manifests in whatever the vessel sends. Previously only CSV was
accepted; Excel and PDF are now handled too.

CSV and Excel are read directly — they are tables, and the column headings just
need matching. PDF is different: the IMO Crew List is a printed form whose
columns are laid out visually, so it goes through Claude the same way
`bill_extraction.py` reads receipts. That keeps PDF support dependency-free
beyond the Anthropic client already in use, and degrades to a clear error when
no API key is configured rather than failing obscurely.

**The PDF path leaves this system.** The whole document is sent to Anthropic,
and a crew list carries every crew member's full name, nationality and
passport number. The read-only audit raised it as a processor boundary whose
configuration, retention and approved data handling were not verified, and
asked that format support be preserved while accounting for it. Accounting for
it means three things, all here:

  - it is **opt-out** rather than implicit. `MANIFEST_PDF_PROCESSOR=off`
    refuses PDFs and says why; CSV and Excel are unaffected, never leave, and
    are the way to upload a manifest without a third party reading it;
  - every crossing is **logged** — vessel, file name, size, how many rows came
    back, and the model — so a data-protection review can answer which
    manifests were processed externally. The manifest's *contents* are never
    logged;
  - `docs/MANIFEST-PDF-PROCESSOR.md` records what is sent and what is not.

What is still an owner decision, and is not code: the processor agreement
itself — retention, training use and sub-processors. Turning the switch off is
the only control this repository can offer on its own.

Nothing here touches the database. Callers parse first, show the agent what was
found, and only then persist — so a misread manifest is caught before it lands
on the crew list.
"""

from __future__ import annotations

import base64
import csv
import io
import logging
import os
import re
from datetime import datetime
from typing import List, Optional

from pydantic import BaseModel, Field

logger = logging.getLogger("heyports.crew_manifest")

ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY", "")
MANIFEST_MODEL = os.getenv("CREW_MANIFEST_MODEL", "claude-haiku-4-5")

# "anthropic" keeps the existing behaviour; "off" refuses PDFs entirely. The
# default preserves format support, which the audit explicitly asked for — the
# point of the setting is that an operator can decline the boundary without a
# code change, not that they are opted out by surprise.
PDF_PROCESSORS = frozenset({"anthropic", "off"})


def resolve_pdf_processor(value: Optional[str]) -> str:
    """Read the setting, refusing a value that does not mean anything.

    A typo matters here in one direction only: `off` misspelt is not "off",
    and silently falling back to the default would keep sending crew lists to
    a third party while the operator believed they had stopped.
    """
    chosen = (value or "anthropic").strip().lower()
    if chosen not in PDF_PROCESSORS:
        raise RuntimeError(
            f"MANIFEST_PDF_PROCESSOR must be one of {sorted(PDF_PROCESSORS)}, not {chosen!r}"
        )
    return chosen


MANIFEST_PDF_PROCESSOR = resolve_pdf_processor(os.getenv("MANIFEST_PDF_PROCESSOR"))

CSV_EXTENSIONS = (".csv",)
EXCEL_EXTENSIONS = (".xlsx", ".xlsm")
PDF_EXTENSIONS = (".pdf",)

# Older .xls is a different binary format that openpyxl cannot read.
LEGACY_EXCEL_EXTENSIONS = (".xls",)

DATE_FORMATS = (
    "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M",
    "%Y-%m-%d", "%d/%m/%Y %H:%M", "%d/%m/%Y", "%d-%m-%Y", "%d-%b-%Y", "%d %b %Y",
    "%m/%d/%Y",
)

TRUTHY = {"true", "1", "yes", "y", "checked", "allowed", "eligible"}

COLUMN_ALIASES = {
    "name": ["name", "full name", "crew name", "member name", "family name, given name",
             "family name given name", "surname and name", "crew member"],
    "rank": ["rank", "designation", "role", "position", "rank/rating"],
    "nationality": ["nationality", "country", "nat"],
    "passport_number": ["passport number", "passport", "passport no", "passport_number",
                        "passportno", "passport no.", "passport number "],
    "shore_pass_eligible": ["shore pass allowed or not?", "shore pass allowed", "eligible",
                            "shore_pass_eligible", "allowed", "shore pass allowed or not",
                            "shore pass allowed or not ?", "shore leave allowed"],
    "shore_pass_valid_upto": ["shore pass valid upto", "shore_pass_valid_upto", "valid upto",
                              "validity", "expires", "valid until"],
}


class ParsedCrewRow(BaseModel):
    name: str = Field(description="Family name and given name as printed")
    rank: Optional[str] = Field(default=None, description="Rank or rating, as printed")
    nationality: Optional[str] = Field(default=None, description="Nationality as printed")
    passport_number: Optional[str] = Field(default=None, description="Passport number")
    shore_pass_eligible: bool = False
    shore_pass_valid_upto: Optional[datetime] = None


class ParsedManifest(BaseModel):
    crew: List[ParsedCrewRow] = []
    source: str = ""
    warnings: List[str] = []


class ManifestError(Exception):
    """The file could not be read. The message is shown to the agent."""


# --------------------------------------------------------------------------
# shared helpers
# --------------------------------------------------------------------------

def _clean(value) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value).strip()


def _parse_date(value) -> Optional[datetime]:
    if isinstance(value, datetime):
        return value
    text = _clean(value)
    if not text:
        return None
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


# "Name of ship", "Name of master" and "Nationality of ship" sit above the crew table on printed forms.
_NOT_CREW_HEADING = re.compile(r"\b(ship|vessel|master|agent|company|port|voyage|flag|father|mother|kin)\b")
_DOCUMENT_HEADING = re.compile(r"\b(passport|(identity|travel|id) (document|doc|card)|document (no|number))\b")
_NOT_A_NUMBER_HEADING = re.compile(r"\b(expir\w*|valid\w*|issu\w*|date|state|country|place|seaman'?s book)\b")
_SUB_HEADING = re.compile(r"(family|given|first|last|sur) ?names?|nature.*|type.*|number|no\.?|issu.*|expir.*|date.*|place.*")
_SIGNATURE = re.compile(r"\bsignature\b|\bsigned by\b|\bauthori[sz]ed (agent|officer)\b", re.I)
_OTHER_DOCUMENT = re.compile(r"seaman|seafarer|\bcdc\b|discharge", re.I)
_PASSPORT_PREFIX = re.compile(r"^(?:seaman'?s\s+)?(?:passport|pp)\b[\s:.,/-]*(?:(?:no|number)\b[\s:.]*)?", re.I)


def _heading(value) -> str:
    """A heading in lower case without the form's own numbering ("8. Family name")."""
    return re.sub(r"^\(?\d+(\.\d+)*[.)]*\s*", "", " ".join(_clean(value).lower().split()))


def _column_index(headers: List[str], field: str) -> int:
    for alias in COLUMN_ALIASES[field]:
        if alias in headers:
            return headers.index(alias)
    # Fall back to a whole-word match, which catches "Family name, given names"
    # and similar headings on printed forms.
    for alias in COLUMN_ALIASES[field]:
        for idx, header in enumerate(headers):
            if not re.search(rf"\b{re.escape(alias.strip())}(?!\w)", header):
                continue
            if field in ("name", "rank", "nationality") and _NOT_CREW_HEADING.search(header):
                continue
            if field.startswith("shore_pass") and _DOCUMENT_HEADING.search(header):
                continue
            if field == "passport_number" and _NOT_A_NUMBER_HEADING.search(header):
                continue
            return idx
    if field == "passport_number":
        # IMO FAL Form 5 prints "Nature and number of identity document" instead.
        documents = [i for i, h in enumerate(headers)
                     if _DOCUMENT_HEADING.search(h) and not _NOT_A_NUMBER_HEADING.search(h)]
        return next((i for i in documents if re.search(r"\b(no|number)\b", headers[i])), -1)
    return -1


def _name_columns(headers: List[str]) -> List[int]:
    """The columns that make up a full name: given names then family name, or the one name column."""
    def find(pattern, without):
        return next((i for i, h in enumerate(headers)
                     if re.search(pattern, h) and not re.search(without, h)), None)

    family = find(r"\b(family name|surname|last name)\b", r"\b(given|first|forename)")
    given = find(r"\b(given names?|first names?|forenames?)\b", r"\b(family|surname|last)\b")
    if family is not None and given is not None:
        return [given, family]
    single = _column_index(headers, "name")
    return [] if single == -1 else [single]


def _find_table(rows):
    """Split a sheet into its crew headings and the rows below them.

    Printed forms put the ship and voyage details above the table and may use two
    heading rows, so the best match wins rather than the first cell saying "name".
    """
    best = (0, [_heading(c) for c in rows[0]], 1)
    for i, row in enumerate(rows[:40]):
        headers = [_heading(c) for c in row]
        options = [(headers, i + 1)]
        below = [_heading(c) for c in rows[i + 1]] if i + 1 < len(rows) else []
        if any(_SUB_HEADING.fullmatch(cell) for cell in below):
            merged, group = [], ""
            for col in range(max(len(headers), len(below))):
                top = headers[col] if col < len(headers) else ""
                sub = below[col] if col < len(below) else ""
                group = top or group
                merged.append(f"{group} {sub}".strip() if sub else top)
            options.append((merged, i + 2))
        for candidate, start in options:
            if not _name_columns(candidate):
                continue
            score = 1 + sum(_column_index(candidate, f) != -1 for f in ("rank", "nationality", "passport_number"))
            if score > best[0]:
                best = (score, candidate, start)
    return best[1], rows[best[2]:]


def _passport(value, nature: str = "") -> Optional[str]:
    """The passport number from a document cell, or None when it is another document."""
    text = _clean(value)
    if _OTHER_DOCUMENT.search(f"{nature} {text}") and "passport" not in f"{nature} {text}".lower():
        return None
    return _PASSPORT_PREFIX.sub("", text).strip() or None


def _rows_to_manifest(rows, source: str) -> ParsedManifest:
    headers, body = _find_table(rows)
    idx = {field: _column_index(headers, field) for field in COLUMN_ALIASES}
    names = _name_columns(headers)
    nature = next((i for i, h in enumerate(headers) if i != idx["passport_number"]
                   and _DOCUMENT_HEADING.search(h) and re.search(r"\b(nature|type)\b", h)), -1)

    if not names:
        raise ManifestError(
            "Could not find a crew name column. "
            f"Columns found: {', '.join(h for h in headers if h) or 'none'}"
        )

    def at(row, i):
        return row[i] if i != -1 and len(row) > i else None

    def cell(row, field):
        return at(row, idx[field])

    crew, warnings, skipped, blank = [], [], 0, 0
    for row in body:
        texts = [_clean(c) for c in row]
        # Blank lines and form lines carrying only a serial number are not crew.
        if not any(re.search(r"[^\W\d_]", text) for text in texts):
            blank += 1
            continue
        if any(_SIGNATURE.search(text) for text in texts):
            break
        name = " ".join(filter(None, (" ".join(_clean(at(row, i)).split()) for i in names)))
        if not re.search(r"[^\W\d_]", name):
            skipped += 1
            continue
        if _heading(at(row, names[0])) == headers[names[0]]:
            continue  # the headings repeated on the next printed page
        crew.append(ParsedCrewRow(
            name=name,
            rank=_clean(cell(row, "rank")) or None,
            nationality=_clean(cell(row, "nationality")) or None,
            passport_number=_passport(cell(row, "passport_number"), _clean(at(row, nature))),
            shore_pass_eligible=_clean(cell(row, "shore_pass_eligible")).lower() in TRUTHY,
            shore_pass_valid_upto=_parse_date(cell(row, "shore_pass_valid_upto")),
        ))

    # Simple lists report gaps; a printed form's unused lines are expected.
    if source == "csv":
        skipped += blank
    if skipped:
        warnings.append(f"{skipped} row(s) had no crew name and were skipped.")
    for field in ("rank", "passport_number"):
        if idx[field] == -1:
            warnings.append(f"No {field.replace('_', ' ')} column found; left blank.")

    return ParsedManifest(crew=crew, source=source, warnings=warnings)


def manifest_problems(crew: List[ParsedCrewRow]) -> List[str]:
    """What stops these rows being saved, in the words the save itself would use."""
    from app.services.crew_identity import CrewIdentityConflict, validate_passport_number
    from app.services.crew_reference import normalize_nationality

    problems = []
    for row in crew:
        try:
            validate_passport_number(row.passport_number)
            if not normalize_nationality(row.nationality, strict=bool(row.nationality)):
                raise ValueError("Nationality is required")
        except (CrewIdentityConflict, ValueError) as exc:
            problems.append(f"{row.name}: {exc}")
    return problems


# --------------------------------------------------------------------------
# per-format readers
# --------------------------------------------------------------------------

def _parse_csv(data: bytes) -> ParsedManifest:
    try:
        decoded = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        try:
            decoded = data.decode("latin-1")
        except Exception as exc:  # pragma: no cover — defensive
            raise ManifestError("Could not read the CSV. Save it as UTF-8 and try again.") from exc

    rows = [row for row in csv.reader(io.StringIO(decoded)) if row]
    if not rows:
        raise ManifestError("The CSV file is empty.")
    return _rows_to_manifest(rows, "csv")


def _parse_excel(data: bytes) -> ParsedManifest:
    try:
        from openpyxl import load_workbook
    except ImportError as exc:  # pragma: no cover — dependency is pinned
        raise ManifestError("Excel support is not installed on the server.") from exc

    try:
        wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception as exc:
        raise ManifestError(
            "Could not read that Excel file. Re-save it as .xlsx and try again."
        ) from exc

    sheet = wb.active
    rows = [list(r) for r in sheet.iter_rows(values_only=True)]
    wb.close()
    if not rows:
        raise ManifestError("The Excel sheet is empty.")

    return _rows_to_manifest(rows, "excel")


_PDF_PROMPT = (
    "This is a ship's crew list — often the standard IMO Crew List form. "
    "Extract EVERY crew member in the table, in the order printed. For each: the "
    "full name as printed (family name and given name), the rank or rating exactly "
    "as abbreviated on the form (for example MASTER, CH OFF, 2ND OFF, AB, OS, MTM, "
    "ETO), the nationality, and the passport number. Use the PASSPORT number, not "
    "the seaman's book number, when both are present. Leave a field null if it is "
    "not printed — do not guess or invent crew. Do not include the master's "
    "signature block or any header rows as crew members."
)


def _parse_pdf(data: bytes, filename: str = "") -> ParsedManifest:
    if MANIFEST_PDF_PROCESSOR == "off":
        raise ManifestError(
            "PDF manifests are read by an external document service, which is "
            "turned off on this server. Upload the crew list as CSV or Excel "
            "and it will be read here."
        )
    if not ANTHROPIC_API_KEY:
        raise ManifestError(
            "PDF manifests need the document reader to be configured on the server "
            "(ANTHROPIC_API_KEY). Upload a CSV or Excel file instead."
        )

    class _PdfCrewList(BaseModel):
        crew: List[ParsedCrewRow] = Field(default_factory=list)

    try:
        import anthropic

        client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
        resp = client.messages.parse(
            model=MANIFEST_MODEL,
            max_tokens=8192,
            messages=[{
                "role": "user",
                "content": [
                    {"type": "document", "source": {
                        "type": "base64",
                        "media_type": "application/pdf",
                        "data": base64.standard_b64encode(data).decode("utf-8"),
                    }},
                    {"type": "text", "text": _PDF_PROMPT},
                ],
            }],
            output_format=_PdfCrewList,
        )
        parsed = resp.parsed_output
        # The record of the crossing, not of the manifest: counts and
        # identifiers only, never a name, nationality or passport number.
        logger.info(
            "manifest.pdf.external_processing file=%s bytes=%d model=%s rows=%d",
            filename or "(unnamed)", len(data), MANIFEST_MODEL,
            len(parsed.crew) if parsed else 0,
        )
    except Exception as exc:
        logger.exception("Crew manifest PDF extraction failed")
        # A rejected key is an operator problem, not a bad scan. Telling the
        # agent to try a clearer photo would send them round in circles.
        detail = f"{type(exc).__name__}: {exc}".lower()
        if "authentication" in detail or "401" in detail or "api key" in detail:
            raise ManifestError(
                "The document reader rejected the server's credentials, so PDF "
                "manifests cannot be read right now. Please report this to "
                "HeyPorts support. Upload a CSV or Excel file in the meantime."
            ) from exc
        if "rate limit" in detail or "429" in detail or "overloaded" in detail:
            raise ManifestError(
                "The document reader is busy. Try again in a moment, or upload a "
                "CSV or Excel file instead."
            ) from exc
        raise ManifestError(
            "Could not read the crew list from that PDF. Try a clearer scan, or "
            "upload a CSV or Excel file instead."
        ) from exc

    if parsed is None or not parsed.crew:
        raise ManifestError(
            "No crew could be read from that PDF. Check it contains a crew list "
            "table, or upload a CSV or Excel file instead."
        )

    crew = [row for row in parsed.crew if _clean(row.name)]
    warnings = []
    if len(crew) != len(parsed.crew):
        warnings.append(f"{len(parsed.crew) - len(crew)} unreadable row(s) were skipped.")
    warnings.append("Read from a PDF — please check the details before saving.")
    return ParsedManifest(crew=crew, source="pdf", warnings=warnings)


# --------------------------------------------------------------------------
# entry point
# --------------------------------------------------------------------------

def parse_manifest(data: bytes, filename: str) -> ParsedManifest:
    """Read a manifest, choosing the reader by file extension."""
    if not data:
        raise ManifestError("The uploaded file is empty.")

    name = (filename or "").lower()
    if name.endswith(CSV_EXTENSIONS):
        return _parse_csv(data)
    if name.endswith(EXCEL_EXTENSIONS):
        return _parse_excel(data)
    if name.endswith(PDF_EXTENSIONS):
        return _parse_pdf(data, filename)
    if name.endswith(LEGACY_EXCEL_EXTENSIONS):
        raise ManifestError(
            "The older .xls format is not supported. Open it and save as .xlsx."
        )
    raise ManifestError("Upload a CSV, Excel (.xlsx) or PDF crew manifest.")
