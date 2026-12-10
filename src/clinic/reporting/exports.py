"""CSV export of a report (UI-63; contracts: "Export uses the same query and capabilities with an
immutable filter/cutoff manifest").

Generation is synchronous with a row cap. S02's job mechanism has no worker or runner and no
place to keep a result file (``operations/jobs.py`` has leases and a handler map only), so a job
would add a second path without a way to deliver; a report that would exceed the cap is refused
with a request to narrow the filters, never truncated silently (decision D09-07).

The file starts with the envelope (``key,value`` rows), then a blank row, then the table. Every
cell is made safe against spreadsheet formulas: a value that would start a formula (``=``, ``+``,
``-``, ``@``, tab or carriage return) is prefixed with an apostrophe, and every quote, comma and
line break is escaped by the CSV writer. Money is written as integer minor units, quantities as
decimal strings, dates as ISO 8601, and an unknown value as the word "unknown" (never blank, never
zero). Pay is never exported: the pay metric is not exportable, and a pay export needs its own
grant, ``payroll.export``, which is proposed and not registered.
"""

from __future__ import annotations

import csv
import hashlib
import io
import re
from dataclasses import replace
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Final

from django.db.models import Max
from django.http import HttpResponse

from clinic.identity import services as identity
from clinic.identity.permissions import Authority
from clinic.operations.models import PostedDocument
from clinic.reporting import envelope as env
from clinic.reporting import registry
from clinic.reporting.envelope import Params, Report
from clinic.reporting.models import ReportExport
from clinic.reporting.registry import Metric
from clinic.shared.errors import ClinicError, ErrorCode

ROW_CAP: Final = 5000
FORMULA_STARTS: Final = ("=", "+", "-", "@", "\t", "\r")


def csv_safe(value: object) -> str:
    """Text safe to open in a spreadsheet: a value that would start a formula, even after leading
    spaces or line breaks, is made literal."""
    text = "" if value is None else str(value)
    if text.startswith(FORMULA_STARTS) or text.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + text
    return text


NUMBER: Final = re.compile(r"-?\d+(\.\d+)?")
NUMERIC_KINDS: Final = ("money", "qty", "int")


def cell_safe(kind: str, value: Any) -> str:
    """One table cell, protected. A money, quantity or count that is a plain signed number
    (generated here from an integer or a decimal, never typed by anyone) is written as it is, so a
    negative figure stays a number; every other cell, including numeric-looking text, is
    protected as text."""
    text = cell_text(kind, value)
    if kind in NUMERIC_KINDS and value is not None and NUMBER.fullmatch(text):
        return text
    return csv_safe(text)


def cell_text(kind: str, value: Any) -> str:
    if value is env.WITHHELD:
        return "withheld"
    if value is env.NOTHING:
        return "0"
    if value is None:
        return "unknown"
    if kind == "money":
        return str(int(value))
    if kind == "qty":
        return format(Decimal(value), "f")
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return str(value)


def render(report: Report) -> str:
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n", quoting=csv.QUOTE_MINIMAL)
    interval = (
        ""
        if report.interval is None
        else f"{report.interval[0].isoformat()}/{report.interval[1].isoformat()}"
    )
    filters = "; ".join(f"{key}={value}" for key, value in report.applied_filters.items())
    preamble = [
        ("report", report.title),
        ("definition_version", report.definition_version),
        ("generated_at_utc", report.generated_at_utc),
        ("clinic_timezone", report.clinic_timezone),
        ("as_of", report.as_of.isoformat()),
        ("interval_start_end_exclusive", interval),
        ("applied_filters", filters),
        ("permissions_scope", " ".join(report.capabilities)),
        ("omitted_for_this_viewer", "; ".join(report.omitted)),
        ("unknown_count", report.unknown_count),
        ("excluded_count", report.excluded_count),
        ("withheld_count", report.withheld_count),
        ("coverage", report.coverage),
        ("rows", len(report.rows)),
    ]
    for key, value in preamble:
        writer.writerow([csv_safe(key), csv_safe(value)])
    writer.writerow([])
    labels = [
        csv_safe(c.label + (" (minor units)" if c.kind == "money" else "")) for c in report.columns
    ]
    writer.writerow(labels)
    for row in report.rows:
        writer.writerow([cell_safe(c.kind, row.cells.get(c.key)) for c in report.columns])
    return out.getvalue()


NARROWED: Final = frozenset({"cash.full", "payroll.read"})


def export_authority(authority: Authority) -> Authority:
    """The authority every export is read with, the preview on UI-63 included (G09-02): the
    exporter less the complete-cash-history and pay grants. A salary-paying account's lines,
    closes and totals stay out of every file, whatever the exporter may read on screen; a pay
    export needs its own grant, which does not exist (D09-09, the capability table's "separate
    payroll export grant")."""
    return Authority(
        authority.user,
        authority.mfa_verified,
        authority.at,
        frozenset(authority.capabilities) - NARROWED,
    )


def preview(authority: Authority, metric: Metric, params: Params) -> Report:
    """What UI-63 shows before the download: the same report the file will hold (one row)."""
    return registry.run(export_authority(authority), metric, replace(params, page_size=1))


def export_csv(
    authority: Authority, metric: Metric, params: Params, request_id: str
) -> HttpResponse:
    """Run the report with the export authority, write the file, store it with its manifest,
    record the event and return the download."""
    authority.require("data.export")
    registry.require(authority, metric)
    if not metric.exportable:  # pay: never exported
        raise ClinicError(ErrorCode.FORBIDDEN, "You cannot perform or view this.")
    limited = export_authority(authority)
    with env.snapshot():  # the report and the high-water mark from one snapshot
        report = registry.run(limited, metric, params)
        posted_through = PostedDocument.objects.aggregate(last=Max("posted_at"))["last"]
    if report.total_rows > ROW_CAP:
        raise ClinicError(
            ErrorCode.INVALID_VALUE,
            f"This export would have {report.total_rows} rows; the limit is {ROW_CAP}. "
            "Narrow the filters or the period.",
            suggested_next_action="Narrow the filters and export again.",
        )
    body = render(report)
    digest = hashlib.sha256(body.encode()).hexdigest()
    manifest = {
        key: value
        for key, value in env.to_json(report).items()
        if key not in {"rows", "figures", "detail_links", "page"}
    }
    manifest["posted_through_utc"] = None if posted_through is None else posted_through.isoformat()
    ReportExport.objects.create(
        metric=metric.key,
        definition_version=report.definition_version,
        view=report.view,
        as_of=report.as_of,
        interval_start=None if report.interval is None else report.interval[0],
        filters=report.applied_filters,
        manifest=manifest,
        row_count=len(report.rows),
        sha256=digest,
        content=body,
        posted_through=posted_through,
        generated_at=report.generated_at,
        generated_by=authority.user,  # type: ignore[misc]
        request_id=request_id,
    )
    identity.record_event(
        "export.report",
        actor=authority.user,
        detail={
            "metric": metric.key,
            "rows": len(report.rows),
            "as_of": report.as_of.isoformat(),
            "filters": report.applied_filters,
            "sha256": digest,
        },
        request_id=request_id,
        at=authority.at,
    )
    response = HttpResponse(body, content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = (
        f'attachment; filename="{metric.key}-{report.as_of.isoformat()}.csv"'
    )
    response["Cache-Control"] = "no-store"
    response["X-Content-Type-Options"] = "nosniff"
    return response
