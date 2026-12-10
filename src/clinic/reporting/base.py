"""Helpers every metric shares: the common report skeleton, the cutoff rules, document links.

The cutoff (``as_of``) is a clinic-local business date. A posted document is inside it when its
``posting_date`` is on or before ``as_of``. Because a reversal is its own document with its own
posting date, summing signed effects through the cutoff counts the original and, once the
reversal is inside the cutoff, its exact opposite: the pair nets to zero exactly once.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from django.conf import settings
from django.db.models import Q

from clinic.identity.permissions import Authority
from clinic.operations.models import PostedDocument
from clinic.operations.visibility import hidden_from, visible_documents
from clinic.reporting.envelope import Column, Params, Report, Row, new_report, page_rows
from clinic.reporting.registry import Metric, scope_of
from clinic.shared import clock
from clinic.shared.errors import ClinicError, ErrorCode

NOT_SHOWN = "A document you may not open"


def skeleton(authority: Authority, params: Params, metric: Metric, generated_at: object) -> Report:
    """A report carrying the envelope for ``metric``; the metric adds figures, columns, rows."""
    if not isinstance(generated_at, datetime):  # pragma: no cover - run_many always passes one
        raise TypeError("generated_at must be a datetime")
    require_current_if_not_historic(params, metric)
    return new_report(
        metric=metric.key,
        title=metric.title,
        definition_version=metric.version,
        basis=metric.basis,
        display_rule=metric.display_rule,
        params=params,
        generated_at=generated_at,
        capabilities=scope_of(authority),
        interval_flow=metric.flow,
    )


def require_current_if_not_historic(params: Params, metric: Metric) -> None:
    """A current-state list (drafts, open cases) cannot be rebuilt for a past date; asking for
    one is refused rather than answered with today's list under a past label."""
    if not metric.historic and params.as_of != clock.local_date():
        raise ClinicError(
            ErrorCode.INVALID_VALUE,
            f"{metric.title} shows the current state only; it cannot be shown as of an "
            "earlier date.",
            field_errors={"as_of": ["This list is current; leave the date out."]},
            suggested_next_action="Remove the as-of date.",
        )


def clinic_zone() -> ZoneInfo:
    """The clinic's zone: the one the envelope names (``settings.TIME_ZONE``), used for every
    cutoff and every local date, whatever zone a request may have activated (G09-17)."""
    return ZoneInfo(str(settings.TIME_ZONE))


def local_date(moment: datetime) -> date:
    return moment.astimezone(clinic_zone()).date()


def local_day_end(day: date) -> datetime:
    """The first instant after ``day`` in the clinic's zone (UTC storage, local dates)."""
    naive = datetime.combine(day + timedelta(days=1), datetime.min.time())
    return naive.replace(tzinfo=clinic_zone())


def fill_page(report: Report, rows: list[Row], params: Params, columns: list[Column]) -> None:
    page, cursor, total = page_rows(rows, params)
    report.columns = columns
    report.rows = page
    report.next_cursor = cursor
    report.total_rows = total


def document_links(
    authority: Authority, documents: Iterable[PostedDocument]
) -> dict[uuid.UUID, str]:
    """History address of each document the viewer may open; the rest are absent."""
    ids = [document.pk for document in documents]
    if not ids:
        return {}
    allowed = set(visible_documents(authority).filter(pk__in=ids).values_list("pk", flat=True))
    return {pk: f"/history/{pk}/" for pk in ids if pk in allowed}


def withheld_ids(authority: Authority, ids: Iterable[uuid.UUID]) -> set[uuid.UUID]:
    """Documents a registered rule hides from the viewer (for example a salary account's
    postings): their numbers are not printed in a drill-down list."""
    rule = hidden_from(authority)
    wanted = list(ids)
    if rule is None or not wanted:
        return set()
    return set(PostedDocument.objects.filter(rule, pk__in=wanted).values_list("pk", flat=True))


# The hidden-line filter, the "touched ever" marks and the withheld note live in
# ``clinic.finance.reports`` (D07-23): S07's money screens and these metrics apply one rule.


def qty(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.000001")) if value else Decimal(0)


def in_cutoff(as_of: date) -> Q:
    """The filter every ledger query applies through its document: one cutoff for the report."""
    return Q(document__posting_date__lte=as_of)


def lines_link(metric: Any, params: Any) -> str:
    """The included-transactions list behind a summary figure, with the same period and filters
    (G09-11): the figure then drills to exactly the lines it is made of."""
    query: dict[str, Any] = {
        "view": "transactions",
        "as_of": params.as_of.isoformat(),
        **{k: str(v) for k, v in params.filters.items() if v is not None},
    }
    if metric.flow:
        query["from"] = (params.start or params.as_of.replace(day=1)).isoformat()
    return metric_link(metric.key, **query)


def metric_link(metric: str, **query: Any) -> str:
    from urllib.parse import urlencode

    suffix = urlencode({k: v for k, v in query.items() if v not in (None, "")})
    return f"/reports/{metric}/" + (f"?{suffix}" if suffix else "")
