"""Explicit column mappings and the pure parsing of one source row (S10).

The clinic's registers have no known schema (implementation plan S10), so nothing here guesses a
column: a mapping names, per target field, the exact header of the source column that holds it,
and a source file must carry every mapped header. A value is parsed by the rule of its field and
either becomes a canonical text value or an error; nothing is rounded, defaulted or invented. A
missing cost stays unknown (an empty value); a missing amount or quantity is an error.

Everything here is a pure function of the mapping and the row (no database), so the same row
always gives the same result. Lookups against the catalogue, suppliers, cash accounts and staff
records happen in ``staging``.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Final

from clinic.shared.errors import ClinicError, ErrorCode
from clinic.shared.text import normalize_text

MAX_BYTES: Final = 2 * 1024 * 1024
MAX_ROWS: Final = 5000
VALUE_LIMIT: Final = 200
SOURCE_ID_LIMIT: Final = 96


@dataclass(frozen=True, slots=True)
class FieldSpec:
    name: str
    kind: str  # text, date, expiry, amount, quantity, cost, choice
    required: bool = False
    choices: tuple[str, ...] = ()
    limit: int = VALUE_LIMIT
    label: str = ""


def _f(name: str, kind: str = "text", *, required: bool = False, choices: tuple[str, ...] = (),
       limit: int = VALUE_LIMIT, label: str = "") -> FieldSpec:  # fmt: skip
    return FieldSpec(name, kind, required, choices, limit, label or name.replace("_", " "))


SOURCE_ID = _f("source_id", limit=SOURCE_ID_LIMIT, label="source row id")
BASIS = ("aggregate", "detailed")
FIELDS: Final[dict[str, tuple[FieldSpec, ...]]] = {
    "stock": (
        SOURCE_ID,
        _f("item_sku", limit=64, label="item code"),
        _f("item_name", limit=160, label="medicine name"),
        _f("strength", limit=80),
        _f("form", limit=60),
        _f("lot", limit=64),
        _f("expiry", "expiry"),
        _f("location", required=True, limit=32),
        _f("quantity", "quantity", required=True),
        _f("unit", required=True, limit=32),
        _f("unit_cost", "cost", label="cost per entered unit"),
        _f("counted_by", required=True, limit=80, label="counted by"),
        _f("method", "choice", choices=("counted_by", "reported_by")),
    ),
    "supplier": (
        SOURCE_ID,
        _f("supplier", required=True, limit=120),
        _f("kind", "choice", required=True, choices=("payable", "advance", "credit")),
        _f("basis", "choice", required=True, choices=BASIS),
        _f("amount", "amount", required=True),
        _f("reference", limit=64),
        _f("item_date", "date", label="item date"),
        _f("due_date", "date", label="due date"),
        _f("evidence", required=True, limit=300),
        _f("currency", limit=3),
    ),
    "cash": (
        SOURCE_ID,
        _f("account", required=True, limit=32, label="cash account code"),
        _f("amount", "amount", required=True),
        _f("evidence", required=True, limit=300),
        _f("currency", limit=3),
    ),
    "pay": (
        SOURCE_ID,
        _f("staff_code", required=True, limit=32, label="staff code"),
        _f("basis", "choice", required=True, choices=BASIS),
        _f("amount", "amount", required=True),
        _f("reference", limit=64),
        _f("due_date", "date", label="due date"),
        _f("evidence", required=True, limit=300),
        _f("currency", limit=3),
    ),
    "history": (
        SOURCE_ID,
        _f("item", limit=160),
        _f("entry_date", "date", label="entry date"),
        _f("entry", required=True, limit=VALUE_LIMIT),
        _f("marker", limit=16),
    ),
}
# D10-05: until the owner authorizes real opening files from the server console (D11-18, which
# gives the functions below ``synthetic=False``), every cell must be synthetic, so a real
# register cannot be staged by mistake (G01-23 for S10). The whole file is refused before it is kept
# (``require_synthetic``). A label must carry SYN as its own capitalised token (SYN-R1, SYN
# Counter), so "Synthovel" or "SYNTHOVEL" is not synthetic; a code column (LOOKUPS) may instead
# hold a value this application already has; a number, date or choice column may hold no word
# that is not its own. It is a mistake guard, not a control: a real name with SYN added passes.
SYNTHETIC_LABELS: Final[dict[str, frozenset[str]]] = {
    "stock": frozenset({"item_name", "counted_by", "lot"}),
    "supplier": frozenset({"supplier", "evidence", "reference"}),
    "cash": frozenset({"evidence"}),
    "pay": frozenset({"evidence", "reference"}),
    "history": frozenset({"item", "entry"}),
}
LOOKUPS: Final = frozenset(
    {"item_sku", "strength", "form", "location", "unit", "account", "staff_code", "currency"}
)
SYNTHETIC_ONLY: Final = (
    "Until the clinic authorizes real files, every value must be synthetic: the {label} does "
    "not contain SYN."
)
_SYN_TOKEN: Final = re.compile(r"(?<![A-Za-z0-9])SYN(?![A-Za-z])")
_WORD: Final = re.compile(r"[^\W\d_]{2,}")
NOT_KEPT: Final = " Nothing was kept."
DATE_FORMATS: Final = {
    "YYYY-MM-DD": "%Y-%m-%d",
    "DD/MM/YYYY": "%d/%m/%Y",
    "DD.MM.YYYY": "%d.%m.%Y",
}
# A printed month-only expiry (kept at month precision, never given a guessed day).
_MONTH_PATTERNS: Final = (
    re.compile(r"^(?P<m>\d{1,2})/(?P<y>\d{4})$"),
    re.compile(r"^(?P<y>\d{4})-(?P<m>\d{1,2})$"),
)
_UNKNOWN: Final = frozenset({"", "unknown", "not printed", "-"})
_ALLOWED_WORDS: Final = frozenset({"unknown", "not", "printed"})
_PLAIN_NUMBER: Final = re.compile(r"^\d+(\.\d+)?$")
_GROUPED_NUMBER: Final = re.compile(r"^\d{1,3}(,\d{3})+(\.\d+)?$")


def _invalid(message: str) -> ClinicError:
    return ClinicError(ErrorCode.INVALID_VALUE, message)


def spec(target: str, name: str) -> FieldSpec:
    for field in FIELDS[target]:
        if field.name == name:
            return field
    raise KeyError(name)


def check_mapping(
    target: str, columns: Mapping[str, str], date_format: str, *, synthetic: bool = True
) -> dict[str, str]:
    """The cleaned mapping, or INVALID_VALUE naming what is wrong. Every required field is
    mapped, no field is unknown, and no source column feeds two fields. ``synthetic`` (the
    default) applies D10-05's header rule; False only when the owner has authorized real opening
    files (D11-18)."""
    if target not in FIELDS:
        raise _invalid("Choose what the file holds.")
    if date_format not in DATE_FORMATS:
        raise _invalid("Choose how the file writes dates.")
    known = {field.name for field in FIELDS[target]}
    cleaned: dict[str, str] = {}
    for name, header in columns.items():
        if name not in known:
            raise _invalid(f"{name!r} is not a field of this kind of file.")
        text = " ".join(str(header or "").split())
        if text:
            if len(text) > 80:
                raise _invalid("A column header is at most 80 characters.")
            cleaned[name] = text
    missing = [f.label for f in FIELDS[target] if f.required and f.name not in cleaned]
    if target == "stock" and "item_sku" not in cleaned and "item_name" not in cleaned:
        missing.append("item code or medicine name")
    if missing:
        raise _invalid(f"Map these fields: {', '.join(missing)}.")
    headers = list(cleaned.values())
    if len({h.casefold() for h in headers}) != len(headers):
        raise _invalid("One source column cannot feed two fields.")
    for header in headers:
        require_synthetic_header(header, synthetic=synthetic)
    return cleaned


# --- reading a file ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SourceTable:
    headers: tuple[str, ...]
    rows: tuple[dict[str, str], ...]


def read_csv(content: bytes) -> SourceTable:
    """The header and data rows of a UTF-8 CSV file; anything else is refused whole."""
    if not content:
        raise _invalid("The file is empty.")
    if len(content) > MAX_BYTES:
        raise _invalid(f"The file is larger than {MAX_BYTES // (1024 * 1024)} MB.")
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise _invalid("Save the file as UTF-8 CSV and stage it again.") from None
    if "\x00" in text:
        raise _invalid("The file is not a text CSV file.")
    reader = csv.reader(io.StringIO(text, newline=""))
    try:
        header_row = next(reader)
    except StopIteration:
        raise _invalid("The file has no header row.") from None
    except csv.Error as error:
        raise _invalid(f"The file is not valid CSV: {error}.") from None
    headers = tuple(" ".join(h.split()) for h in header_row)
    if not any(headers):
        raise _invalid("The file has no header row.")
    if len({h.casefold() for h in headers if h}) != len([h for h in headers if h]):
        raise _invalid("Two columns have the same header; the file cannot be read safely.")
    rows: list[dict[str, str]] = []
    try:
        for raw in reader:
            if not any(cell.strip() for cell in raw):
                continue  # a blank line is not a row
            if len(raw) > len(headers):
                raise _invalid(f"Data row {len(rows) + 1} has more cells than the header.")
            values = [*raw, *([""] * (len(headers) - len(raw)))]
            if any(v.strip() for h, v in zip(headers, values, strict=True) if not h):
                # A cell with no header would be kept in the original unread (G10-03).
                raise _invalid(
                    f"Data row {len(rows) + 1} has a value in a column with no header; remove it "
                    "or name the column." + NOT_KEPT
                )
            rows.append({h: v for h, v in zip(headers, values, strict=True) if h})
            if len(rows) > MAX_ROWS:
                raise _invalid(f"The file has more than {MAX_ROWS} rows; split it.")
    except csv.Error as error:
        raise _invalid(f"The file is not valid CSV: {error}.") from None
    if not rows:
        raise _invalid("The file has a header but no rows.")
    return SourceTable(headers, tuple(rows))


def require_headers(table: SourceTable, columns: Mapping[str, str]) -> None:
    present = {h.casefold() for h in table.headers}
    missing = [header for header in columns.values() if header.casefold() not in present]
    if missing:
        raise _invalid(f"The file lacks the mapped columns: {', '.join(missing)}.")


def is_synthetic(text: str) -> bool:
    return bool(_SYN_TOKEN.search(text))


def require_synthetic(
    target: str,
    columns: Mapping[str, str],
    table: SourceTable,
    known: Mapping[str, Collection[str]] | None = None,
    *,
    synthetic: bool = True,
) -> None:
    """D10-05 before anything is kept: no unmapped column holds a value (it would be stored
    unread), and every mapped cell of every row is synthetic: a text cell carries the SYN
    token, or, in a code column, equals a value the application holds (``known``, compared
    by ``normalize_text``); a choice cell is one of its choices; a number, date or expiry cell
    holds no word but "unknown" or "not printed". Refused whole. With ``synthetic=False`` (real
    opening files authorized, D11-18) only the unmapped-column rule applies; every cell is then
    checked by its field's own rule at validation, as before."""
    for header in table.headers:
        # every header cell, mapped or not (G10-03)
        require_synthetic_header(header, synthetic=synthetic)
    mapped = {header.casefold() for header in columns.values()}
    extra = [
        h for h in table.headers
        if h and h.casefold() not in mapped and any(cell(raw, h) for raw in table.rows)
    ]  # fmt: skip
    if extra:
        raise _invalid(
            f"The columns {', '.join(extra)} are not in the mapping but hold values; remove them "
            "or map them. Nothing was kept."
        )
    if not synthetic:
        return
    known = known or {}
    for number, raw in enumerate(table.rows, start=1):
        for field in FIELDS[target]:
            text = cell(raw, columns[field.name]) if field.name in columns else ""
            if not text or is_synthetic(text):
                continue
            if field.name in LOOKUPS:
                if normalize_text(text) in known.get(field.name, ()):
                    continue
                raise _invalid(
                    f"Row {number}: the {field.label} is neither synthetic (SYN) nor one this "
                    "application already holds." + NOT_KEPT
                )
            if field.kind == "choice":
                if text.casefold().replace(" ", "_") in field.choices:
                    continue
            elif field.kind != "text":
                words = {w.casefold() for w in _WORD.findall(text)}
                if not words or text.casefold() in _UNKNOWN or words <= _ALLOWED_WORDS:
                    continue
            message = SYNTHETIC_ONLY.format(label=field.label)
            raise _invalid(f"Row {number}: {message}" + NOT_KEPT)


# Words a column header may hold without SYN: the fields' own words and common register
# words. Anything else (a person's or supplier's name used as a header) needs SYN (G10-03).
HEADER_WORDS: Final = frozenset(
    {
        word
        for fields in FIELDS.values()
        for spec in fields
        for word in re.findall(r"[a-z]{2,}", f"{spec.name} {spec.label}".casefold())
    }
    | {
        "ref", "code", "medicine", "place", "qty", "cost", "invoice", "due", "statement",
        "counted", "signed", "sheet", "staff", "entry", "str", "other", "no", "number", "id",
        "name", "balance", "total", "value", "note", "notes", "remarks", "type", "price",
        "units", "pack", "batch", "by", "per", "of", "the", "register", "page", "column",
        "colour", "color", "description", "details", "opening", "closing", "count", "acct",
        "amt", "bal", "desc", "loc", "exp", "dt", "inv", "sku",
    }
)  # fmt: skip


def require_synthetic_header(header: str, *, synthetic: bool = True) -> None:
    """A column header carries SYN or holds only HEADER_WORDS (a mistake guard, G10-03); no
    check with ``synthetic=False`` (D11-18)."""
    words = {w.casefold() for w in _WORD.findall(header)}
    if synthetic and header and not is_synthetic(header) and not words <= HEADER_WORDS:
        raise _invalid(
            f"Until the clinic authorizes real files, the column header {header!r} must be "
            "synthetic: it does not contain SYN." + NOT_KEPT
        )


def require_synthetic_text(text: str, what: str, *, synthetic: bool = True) -> None:
    """The token rule for free text typed on a screen (a reason, a note, a file name); no check
    with ``synthetic=False`` (D11-18)."""
    if synthetic and text and not is_synthetic(text):
        raise _invalid(
            f"Until the clinic authorizes real data, the {what} must be synthetic: it does not "
            "contain SYN."
        )


def cell(raw: Mapping[str, str], header: str) -> str:
    for key, value in raw.items():
        if key.casefold() == header.casefold():
            return " ".join(str(value).split())
    return ""


def row_sha256(raw: Mapping[str, str]) -> str:
    body = json.dumps(dict(raw), sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def source_id(target: str, columns: Mapping[str, str], raw: Mapping[str, str]) -> str:
    """The row's identity within its source: the mapped source id column, else a hash of the
    mapped cells (the same row in another file of the same source then has the same identity).
    A blank mapped id is kept blank here and reported by ``parse_row``."""
    if "source_id" in columns:
        text = cell(raw, columns["source_id"])
        return text[:SOURCE_ID_LIMIT] if text else "(blank)"
    mapped = {name: cell(raw, header).casefold() for name, header in sorted(columns.items())}
    body = json.dumps(mapped, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return "row:" + hashlib.sha256(body.encode("utf-8")).hexdigest()[:40]


# --- parsing values ---------------------------------------------------------------------------


def parse_number(text: str, what: str) -> Decimal:
    plain = text.replace(",", "") if _GROUPED_NUMBER.match(text) else text
    if not _PLAIN_NUMBER.match(plain):
        raise _invalid(f"{what} must be a number written with digits (and one decimal point).")
    try:
        return Decimal(plain)
    except InvalidOperation:
        raise _invalid(f"{what} is not a number.") from None


def parse_amount(text: str, exponent: int, what: str = "amount") -> int:
    """Major units as written to exact minor units; more decimals than the currency has, zero
    or a negative amount is refused (a credit is its own kind, not a minus sign)."""
    number = parse_number(text, what.capitalize())
    scaled = number.scaleb(exponent)
    if scaled != scaled.to_integral_value():
        raise _invalid(f"The {what} has more decimal places than the currency allows.")
    minor = int(scaled)
    if minor <= 0:
        raise _invalid(f"The {what} must be above zero.")
    return minor


def parse_date(text: str, date_format: str, what: str) -> date:
    try:
        # A calendar date, not an instant: no time zone applies.
        return datetime.strptime(text, DATE_FORMATS[date_format]).date()  # noqa: DTZ007
    except ValueError:
        raise _invalid(f"The {what} is not a date written as {date_format}.") from None


def parse_expiry(text: str, date_format: str) -> tuple[date | None, str]:
    """(expiry date, precision): a day, a month-only expiry as the first of that month, or
    unknown. Nothing else is accepted and no day is guessed."""
    if text.casefold() in _UNKNOWN:
        return None, "unknown"
    for pattern in _MONTH_PATTERNS:
        match = pattern.match(text)
        if match:
            month, year = int(match["m"]), int(match["y"])
            if not 1 <= month <= 12:
                raise _invalid("The expiry month is not 1 to 12.")
            return date(year, month, 1), "month"
    return parse_date(text, date_format, "expiry"), "day"


@dataclass(slots=True)
class ParsedRow:
    values: dict[str, str]
    errors: list[str]


def parse_row(
    target: str,
    columns: Mapping[str, str],
    date_format: str,
    raw: Mapping[str, str],
    *,
    exponent: int,
    cutoff: date,
    synthetic: bool = True,
) -> ParsedRow:
    """Each mapped cell parsed by its field's rule; canonical text values plus errors. The
    labels' SYN token rule (D10-05) applies unless ``synthetic`` is False (D11-18)."""
    values: dict[str, str] = {}
    errors: list[str] = []
    for field in FIELDS[target]:
        if field.name not in columns:
            continue
        text = cell(raw, columns[field.name])
        if not text:
            if field.required or field.name == "source_id":
                errors.append(f"The {field.label} is missing.")
            continue
        if field.kind == "cost" and text.casefold() in _UNKNOWN:
            continue  # a cost not known stays unknown, never zero
        if len(text) > field.limit:
            errors.append(f"The {field.label} is longer than {field.limit} characters.")
            continue
        try:
            values[field.name] = _parse_value(field, text, date_format, exponent)
        except ClinicError as error:
            errors.append(error.message)
    for name in sorted(SYNTHETIC_LABELS[target]) if synthetic else ():
        if values.get(name) and not is_synthetic(values[name]):
            errors.append(SYNTHETIC_ONLY.format(label=spec(target, name).label))
    for name in ("item_date", "entry_date"):
        if name in values and date.fromisoformat(values[name]) > cutoff:
            errors.append(f"The {spec(target, name).label} is after the cutoff.")
    if target == "stock" and not (values.get("item_sku") or values.get("item_name")):
        errors.append("The row names no medicine (item code or name).")
    if target in ("supplier", "pay"):
        if values.get("basis") == "detailed" and not values.get("reference"):
            errors.append("One open item needs its reference.")
    if target == "supplier" and values.get("due_date") and values.get("kind") != "payable":
        errors.append("Only a payable has a due date.")
    return ParsedRow(values, errors)


def _parse_value(field: FieldSpec, text: str, date_format: str, exponent: int) -> str:
    if field.kind == "text":
        return text
    if field.kind == "choice":
        folded = text.casefold().replace(" ", "_")
        if folded not in field.choices:
            raise _invalid(f"The {field.label} must be one of: {', '.join(field.choices)}.")
        return folded
    if field.kind == "date":
        return parse_date(text, date_format, field.label).isoformat()
    if field.kind == "expiry":
        expiry, precision = parse_expiry(text, date_format)
        return f"{precision}:{expiry.isoformat() if expiry else ''}"
    if field.kind == "amount":
        return str(parse_amount(text, exponent))
    if field.kind == "quantity":
        number = parse_number(text, "The quantity")
        if number <= 0:
            raise _invalid("The quantity must be above zero.")
        return format(number.normalize(), "f")
    if field.kind == "cost":
        number = parse_number(text, "The cost")
        if number <= 0:
            # D10-23: a zero is not a known cost; an unknown cost is left blank (never invented).
            raise _invalid("A cost of zero is not a known cost; leave the cell blank if unknown.")
        return format(number.normalize(), "f")
    raise RuntimeError(field.kind)


def headers_of(target: str) -> Sequence[str]:
    return [field.name for field in FIELDS[target]]
