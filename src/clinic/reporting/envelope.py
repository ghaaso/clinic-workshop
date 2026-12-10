"""The report envelope, the snapshot and the cutoff machinery (S09; contracts, "Report metric
contract").

Every report carries ``definition_version``, ``generated_at_utc``, ``clinic_timezone``, the
interval, ``as_of``, the filters that were applied, the permission scope (including what was
left out for this viewer), unknown and excluded counts and detail links. All of a report's
queries run in one database snapshot (REPEATABLE READ, READ ONLY when the call owns the
transaction), and one cutoff date is applied to every query: a posted document belongs to the
report when its ``posting_date`` is on or before ``as_of`` (the clinic's local business date;
stored timestamps stay UTC). A posted effect and its signed reversal are both counted through
the cutoff, so a reversed document nets to zero once its reversal is inside the cutoff and the
original stands alone before it; nothing is filtered out by "reversed" status and subtracted
again. Drafts are not posted documents and never appear. Nothing here is cached or stored: a
report is a read model over posted records.
"""

from __future__ import annotations

import base64
import json
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any, Final

from django.conf import settings
from django.db import connection

from clinic.shared import clock
from clinic.shared.errors import ClinicError, ErrorCode

DEFAULT_PAGE_SIZE: Final = 25
MAX_PAGE_SIZE: Final = 100
VIEWS: Final = ("summary", "transactions")
COMMON_PARAMS: Final = frozenset({"as_of", "from", "page_size", "cursor", "view"})


# --- snapshot ---------------------------------------------------------------------------------


def snapshot() -> Any:
    """One consistent snapshot for everything run inside it.

    Reuses the S07 reader (``finance.reports.snapshot``): REPEATABLE READ, READ ONLY when this
    call owns the transaction; inside an outer transaction (a test, or a composed dashboard)
    it reads that transaction's view, so a dashboard of several metrics shares one snapshot.
    """
    from clinic.finance.reports import snapshot as finance_snapshot

    return finance_snapshot()


def isolation_level() -> str:
    """The current transaction's isolation level (used by tests to prove the snapshot)."""
    with connection.cursor() as cursor:
        cursor.execute("SHOW transaction_isolation")
        return str(cursor.fetchone()[0])


# --- parameters -------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Param:
    """One allowlisted filter of a metric: its name, a label, how to parse it, its default."""

    name: str
    label: str
    parse: Callable[[str], Any]
    default: Any = None
    help: str = ""


@dataclass(frozen=True, slots=True)
class Params:
    as_of: date
    start: date | None = None
    page_size: int = DEFAULT_PAGE_SIZE
    cursor: str = ""
    view: str = "summary"
    filters: Mapping[str, Any] = field(default_factory=dict)

    def applied(self) -> dict[str, Any]:
        """The filters as the contract returns them: everything the report actually used."""
        out: dict[str, Any] = {"as_of": self.as_of.isoformat()}
        if self.start is not None:
            out["from"] = self.start.isoformat()
        out.update({k: _plain(v) for k, v in sorted(self.filters.items()) if v not in (None, "")})
        return out


def _plain(value: Any) -> Any:
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    return value


def _bad(name: str, message: str) -> ClinicError:
    return ClinicError(
        ErrorCode.INVALID_VALUE,
        message,
        field_errors={name: [message]},
        suggested_next_action="Correct the filter and try again.",
    )


def parse_date(text: str) -> date:
    try:
        return date.fromisoformat(text.strip())
    except ValueError as error:
        raise ValueError("Use a date such as 2026-11-04.") from error


def parse_positive_int(maximum: int) -> Callable[[str], int]:
    def parse(text: str) -> int:
        try:
            value = int(text.strip())
        except ValueError as error:
            raise ValueError("Use a whole number.") from error
        if not 1 <= value <= maximum:
            raise ValueError(f"Use a number from 1 to {maximum}.")
        return value

    return parse


def parse_uuid(text: str) -> str:
    import uuid

    try:
        return str(uuid.UUID(text.strip()))
    except ValueError as error:
        raise ValueError("Use an identifier as shown in the report.") from error


def parse_choice(*allowed: str) -> Callable[[str], str]:
    def parse(text: str) -> str:
        value = text.strip()
        if value not in allowed:
            raise ValueError("Use one of: " + ", ".join(allowed) + ".")
        return value

    return parse


def parse_params(
    query: Mapping[str, str],
    allowed: Iterable[Param],
    *,
    today: date | None = None,
    allow_from: bool = True,
) -> Params:
    """Parse and validate a query string against the allowlist (contracts: allowlisted
    sort/filter fields, bounded pages, applied filters returned). An unknown name is refused,
    not ignored, so a typo never silently widens a report; ``from`` is a name only for a period
    metric (``allow_from``), so a point-in-time report never echoes a period it ignored."""
    specs = {param.name: param for param in allowed}
    common = COMMON_PARAMS if allow_from else COMMON_PARAMS - {"from"}
    unknown = sorted(set(query) - common - set(specs))
    if unknown:
        raise _bad(unknown[0], f"Unknown filter {unknown[0]!r}.")
    today = today or clock.local_date()
    as_of = today
    if query.get("as_of"):
        try:
            as_of = parse_date(query["as_of"])
        except ValueError as error:
            raise _bad("as_of", str(error)) from error
        if as_of > today:
            raise _bad("as_of", f"As of cannot be after today ({today.isoformat()}).")
    start = None
    if query.get("from"):
        try:
            start = parse_date(query["from"])
        except ValueError as error:
            raise _bad("from", str(error)) from error
        if start > as_of:
            raise _bad("from", "The start of the period cannot be after the as-of date.")
    size = DEFAULT_PAGE_SIZE
    if query.get("page_size"):
        try:
            size = parse_positive_int(MAX_PAGE_SIZE)(query["page_size"])
        except ValueError as error:
            raise _bad("page_size", str(error)) from error
    view = query.get("view") or "summary"
    if view not in VIEWS:
        raise _bad("view", "Use summary or transactions.")
    cursor = query.get("cursor", "")
    if len(cursor) > 400:
        raise _bad("cursor", "That page marker is not valid.")
    filters: dict[str, Any] = {}
    for name, spec in specs.items():
        raw = query.get(name, "")
        if raw == "":
            if spec.default is not None:
                filters[name] = spec.default
            continue
        try:
            filters[name] = spec.parse(raw)
        except ValueError as error:
            raise _bad(name, str(error)) from error
    return Params(
        as_of=as_of, start=start, page_size=size, cursor=cursor, view=view, filters=filters
    )


# --- paging (stable keyset cursor) ------------------------------------------------------------


def encode_cursor(key: tuple[Any, ...]) -> str:
    raw = json.dumps([str(part) for part in key], separators=(",", ":"))
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def decode_cursor(cursor: str) -> tuple[str, ...] | None:
    if not cursor:
        return None
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        parts = json.loads(base64.urlsafe_b64decode(padded.encode()).decode())
    except (ValueError, UnicodeDecodeError) as error:
        raise _bad("cursor", "That page marker is not valid.") from error
    if not isinstance(parts, list) or not all(isinstance(part, str) for part in parts):
        raise _bad("cursor", "That page marker is not valid.")
    return tuple(parts)


@dataclass(frozen=True, slots=True)
class Row:
    """One table row: cell values by column key, a stable sort key, and where it leads."""

    cells: Mapping[str, Any]
    key: tuple[str, ...]
    link: str = ""


def page_rows(rows: list[Row], params: Params) -> tuple[list[Row], str, int]:
    """The rows after the cursor, at most ``page_size``; the next cursor ("" at the end); the
    total before paging. Ordering is by each row's key (name, id), so a cursor is stable."""
    ordered = sorted(rows, key=lambda row: row.key)
    after = decode_cursor(params.cursor)
    if after is not None:
        ordered = [row for row in ordered if row.key > after]
    page = ordered[: params.page_size]
    more = len(ordered) > params.page_size
    return page, (encode_cursor(page[-1].key) if more and page else ""), len(rows)


# --- the report object ------------------------------------------------------------------------


class _Mark:
    """A value that is not a number: ``WITHHELD`` (a figure that would include something the
    viewer may not see) or ``NOTHING`` (a sum over an empty set: zero in data, "none" on screen).
    ``None`` stays "unknown" (a value nobody knows, such as a cost not yet invoiced)."""

    __slots__ = ("shown", "word")

    def __init__(self, word: str, shown: str) -> None:
        self.word = word
        self.shown = shown

    def __repr__(self) -> str:
        return self.word.upper()

    def __str__(self) -> str:
        return self.shown


WITHHELD: Final = _Mark("withheld", "withheld")
NOTHING: Final = _Mark("nothing", "none")


def is_number(value: Any) -> bool:
    return value is not None and not isinstance(value, _Mark)


@dataclass(frozen=True, slots=True)
class Column:
    key: str
    label: str
    kind: str = "text"  # text, qty, money, int, date, status, measure (a quantity and its unit)

    @property
    def numeric(self) -> bool:
        """Right-aligned in a table: a number, or a quantity written with its unit (G09-16)."""
        return self.kind in {"money", "qty", "int", "measure"}


@dataclass(frozen=True, slots=True)
class Figure:
    """One headline value. ``value`` is None when it cannot be stated (unknown, never zero)."""

    key: str
    label: str
    kind: str  # money, qty, int, text
    value: Any
    unit: str = ""
    note: str = ""
    link: str = ""


@dataclass(slots=True)
class Report:
    metric: str
    title: str
    definition_version: str
    basis: str
    display_rule: str
    generated_at: datetime
    clinic_timezone: str
    as_of: date
    interval: tuple[date, date] | None  # [start, end) in clinic dates, or None for a point in time
    applied_filters: dict[str, Any]
    capabilities: list[str]
    omitted: list[str] = field(default_factory=list)
    unknown_count: int = 0
    excluded_count: int = 0
    unknown_note: str = ""
    excluded_note: str = ""
    withheld_count: int = 0  # figures or rows withheld because they include what is not yours
    withheld_note: str = ""
    partial: bool = False  # something is left out or withheld for this viewer
    coverage_text: str = ""  # a dashboard: one sentence instead of counts of unlike things
    figures: list[Figure] = field(default_factory=list)
    columns: list[Column] = field(default_factory=list)
    rows: list[Row] = field(default_factory=list)
    total_rows: int = 0
    next_cursor: str = ""
    page_size: int = DEFAULT_PAGE_SIZE
    view: str = "summary"
    notes: list[str] = field(default_factory=list)
    detail_links: list[tuple[str, str]] = field(default_factory=list)
    empty_text: str = ""

    @property
    def generated_at_utc(self) -> str:
        return self.generated_at.astimezone(_utc()).strftime("%Y-%m-%dT%H:%M:%SZ")

    @property
    def coverage(self) -> str:
        """ "incomplete" when a value is unknown or withheld, or lines are left out."""
        incomplete = self.unknown_count or self.withheld_count or self.partial
        return "incomplete" if incomplete else "complete"


def _utc() -> Any:
    from datetime import UTC

    return UTC


def new_report(
    *,
    metric: str,
    title: str,
    definition_version: str,
    basis: str,
    display_rule: str,
    params: Params,
    generated_at: datetime,
    capabilities: Iterable[str],
    interval_flow: bool = False,
) -> Report:
    interval = None
    if interval_flow:
        start = params.start or params.as_of.replace(day=1)
        interval = (start, params.as_of + timedelta(days=1))
    return Report(
        metric=metric,
        title=title,
        definition_version=definition_version,
        basis=basis,
        display_rule=display_rule,
        generated_at=generated_at,
        clinic_timezone=str(settings.TIME_ZONE),
        as_of=params.as_of,
        interval=interval,
        applied_filters=params.applied(),
        capabilities=sorted(capabilities),
        page_size=params.page_size,
        view=params.view,
    )


def json_value(kind: str, value: Any) -> Any:
    """A value as the contract writes it: money as an integer string of minor units, quantities
    as decimal strings, dates ISO 8601, counts as integers; None stays null (unknown); a
    withheld value is the string "withheld", never a number; a sum over nothing is zero."""
    if value is None:
        return None
    if value is WITHHELD:
        return "withheld"
    if value is NOTHING:
        value = 0
    if kind == "money":
        return str(int(value))
    if kind == "qty":
        return format(Decimal(value), "f")
    if kind == "int":
        return int(value)
    if isinstance(value, date | datetime):
        return value.isoformat()
    return str(value) if not isinstance(value, bool | int) else value


def to_json(report: Report) -> dict[str, Any]:
    """The JSON representation: the envelope, the figures, the page of rows and its cursor."""
    kinds = {column.key: column.kind for column in report.columns}
    return {
        "metric": report.metric,
        "title": report.title,
        "definition_version": report.definition_version,
        "generated_at_utc": report.generated_at_utc,
        "clinic_timezone": report.clinic_timezone,
        "interval": (
            None
            if report.interval is None
            else {
                "start": report.interval[0].isoformat(),
                "end_exclusive": report.interval[1].isoformat(),
            }
        ),
        "as_of": report.as_of.isoformat(),
        "applied_filters": report.applied_filters,
        "permissions_scope": {"capabilities": report.capabilities, "omitted": report.omitted},
        "unknown_count": report.unknown_count,
        "excluded_count": report.excluded_count,
        "withheld_count": report.withheld_count,
        "coverage": report.coverage,
        "view": report.view,
        "figures": [
            {
                "key": figure.key,
                "label": figure.label,
                "kind": figure.kind,
                "value": json_value(figure.kind, figure.value),
                **({"unit": figure.unit} if figure.unit else {}),
                **({"note": figure.note} if figure.note else {}),
                **({"link": figure.link} if figure.link else {}),
            }
            for figure in report.figures
        ],
        "columns": [{"key": c.key, "label": c.label, "kind": c.kind} for c in report.columns],
        "rows": [
            {
                **{
                    key: json_value(kinds.get(key, "text"), value)
                    for key, value in row.cells.items()
                },
                **({"link": row.link} if row.link else {}),
            }
            for row in report.rows
        ],
        "page": {
            "size": report.page_size,
            "total_rows": report.total_rows,
            "next_cursor": report.next_cursor or None,
        },
        "detail_links": [{"label": label, "url": url} for label, url in report.detail_links],
    }
