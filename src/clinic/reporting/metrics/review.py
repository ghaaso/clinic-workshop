"""Review metrics (report.stock or report.finance): period reconciliations awaiting review, open
cases by age and work awaiting review.

Counts here are exception counts, not performance scores; no wording names a cause or a
person. They are current-state lists (a period's state and a case's status are read as
they are now), so an earlier as-of date is refused.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from clinic.finance.models import SupplierInvoice
from clinic.finance.supplier_returns import pending_quantity
from clinic.identity.permissions import Authority
from clinic.issuing import pending
from clinic.issuing.models import IssueDraft
from clinic.operations.models import PostedDocument
from clinic.purchasing.models import DeliveryCheck, SupplierReturnLine
from clinic.reconciliation import cases, periods
from clinic.reconciliation.models import AdjustmentDraft, ReconciliationPeriod
from clinic.reporting import envelope as env
from clinic.reporting.base import fill_page, local_date, skeleton
from clinic.reporting.envelope import Column, Figure, Param, Params, Report, Row
from clinic.reporting.metrics.purchasing import age_text
from clinic.reporting.metrics.stock import item_name
from clinic.reporting.registry import Metric, register
from clinic.shared import clock

ANY_REPORT = (("report.stock",), ("report.finance",))
DEFAULT_WINDOW_DAYS = 90
AWAITING_STATES = ("incomplete", "review", "stale")


def _waiting(rows: Any) -> tuple[int, datetime | None]:
    """How many drafts there are and when the oldest was saved."""
    first = rows.order_by("created_at").first()
    return rows.count(), (first.created_at if first is not None else None)


def _days(since: datetime, now: datetime) -> int:
    return max((now - since).days, 0)


# --- reconciliations awaiting review ----------------------------------------------------------


def build_awaiting_review(
    authority: Authority, params: Params, metric: Metric, started: object
) -> Report:
    report = skeleton(authority, params, metric, started)
    window = int(params.filters.get("window_days", DEFAULT_WINDOW_DAYS))
    now = clock.now()
    since = now - timedelta(days=window)
    base = ReconciliationPeriod.objects.filter(closing_count__set_aside__isnull=True)
    recent = base.filter(closing_count__observed_at__gte=since).select_related(
        "item", "opening_count", "closing_count"
    )
    rows = []
    incomplete = 0
    can_open = authority.has("reconciliation.review")
    for period in recent:
        rec = periods.compute(period)
        if rec.state not in AWAITING_STATES:
            continue
        incomplete += rec.state == "incomplete"
        closing = period.closing_count.observed_at or now
        rows.append(
            Row(
                {
                    "item": item_name(period.item),
                    "from": local_date(period.opening_count.observed_at)
                    if period.opening_count.observed_at
                    else None,
                    "to": local_date(closing),
                    "state": periods.STATES[rec.state],
                    "outcome": rec.outcome_label,
                    "age_days": _days(closing, now),
                },
                (f"{1_000_000 - _days(closing, now):07d}", period.item.name_key, str(period.pk)),
                f"/counts/periods/{period.pk}/" if can_open else "",
            )
        )
    fill_page(
        report,
        rows,
        params,
        [
            Column("item", "Medicine"),
            Column("from", "Opening count", "date"),
            Column("to", "Closing count", "date"),
            Column("state", "State", "status"),
            Column("outcome", "Outcome", "status"),
            Column("age_days", "Days since the closing count", "int"),
        ],
    )
    report.figures = [
        Figure("awaiting", "Reconciliations awaiting review or incomplete", "int", len(rows)),
        Figure("incomplete", "Of which incomplete", "int", incomplete),
    ]
    # The older periods that would be listed if the window were longer: each one's computed state,
    # not its confirmation, decides (a confirmed period that went stale still waits; G09-08).
    older = sum(
        1
        for period in base.exclude(closing_count__observed_at__gte=since).select_related(
            "item", "opening_count", "closing_count"
        )
        if periods.compute(period).state in AWAITING_STATES
    )
    report.excluded_count = older
    report.excluded_note = (
        f"Periods awaiting review whose closing count is more than {window} days old are not "
        "listed here; widen the look-back to see them."
    )
    report.notes = [
        "Periods that are incomplete, ready for review or stale. A period whose outcome is "
        "'Quantities agree' still waits for its acknowledgment, so it is listed; "
        "'Quantities agree' "
        "means the numbers match, not that every record is right. This is an exception count, "
        "not a performance score.",
    ]
    report.empty_text = "No reconciliation is waiting for review."
    return report


register(
    Metric(
        key="reconciliations-awaiting-review",
        title="Reconciliations awaiting review",
        group="review",
        needs=ANY_REPORT,
        version="1",
        basis="Periods not yet reviewed (incomplete, ready for review or stale), with age.",
        display_rule="Exception count, not a performance score.",
        build=build_awaiting_review,
        params=(
            Param(
                "window_days",
                "Look back (days)",
                env.parse_positive_int(730),
                DEFAULT_WINDOW_DAYS,
                "Closing counts within this many days.",
            ),
        ),
        historic=False,
    )
)


# --- open cases by age ------------------------------------------------------------------------

BUCKETS = ((7, "Up to 7 days"), (30, "8 to 30 days"))


def bucket(days: int) -> str:
    for limit, label in BUCKETS:
        if days <= limit:
            return label
    return "Over 30 days"


def build_open_cases(
    authority: Authority, params: Params, metric: Metric, started: object
) -> Report:
    report = skeleton(authority, params, metric, started)
    now = clock.now()
    sees_cash = authority.has("report.finance")
    can_open = authority.has("case.notify") or authority.has("case.close")
    rows = []
    buckets: dict[str, int] = {label: 0 for _, label in BUCKETS} | {"Over 30 days": 0}
    for case in cases.open_cases():
        days = _days(case.opened_at, now)
        buckets[bucket(days)] += 1
        cells: dict[str, Any] = {
            "case": case.number,
            "item": item_name(case.item),
            "age_days": days,
            "age_band": bucket(days),
            "quantity": cases.quantity_track(case),
            "bill": cases.bill_track(case),  # a reversed link reads as reversed (D05-33)
            "status": "Open, cause unresolved" if case.cause_status != "supported" else "Open",
        }
        if sees_cash:
            cells["cash"] = cases.cash_track(case)
        rows.append(
            Row(
                cells,
                (f"{1_000_000 - days:07d}", case.number),
                f"/cases/{case.pk}/" if can_open else "",
            )
        )
    columns = [
        Column("case", "Case"),
        Column("item", "Medicine"),
        Column("age_days", "Age (days)", "int"),
        Column("quantity", "Quantity track"),
        Column("bill", "Bill track"),
    ]
    if sees_cash:
        columns.append(Column("cash", "Cash track"))
    columns.append(Column("status", "Status", "status"))
    fill_page(report, rows, params, columns)
    report.figures = [Figure("open_cases", "Open cases", "int", len(rows))] + [
        Figure(f"age_{i}", label, "int", count) for i, (label, count) in enumerate(buckets.items())
    ]
    if not sees_cash:
        report.omitted.append("Cash track of each case")
    report.notes = [
        "Cases not resolved or closed, oldest first, with their independent quantity, bill and "
        "cash tracks. A case records a difference to explain; it names no cause and no person.",
    ]
    report.empty_text = "No case is open."
    return report


register(
    Metric(
        key="open-cases",
        title="Open cases by age",
        group="review",
        needs=ANY_REPORT,
        version="1",
        basis="Cases not resolved or closed, with independent track states and age.",
        display_rule="No cause is inferred: a case is a difference to explain.",
        build=build_open_cases,
        historic=False,
    )
)


# --- work awaiting review ---------------------------------------------------------------------


def build_work_awaiting(
    authority: Authority, params: Params, metric: Metric, started: object
) -> Report:
    report = skeleton(authority, params, metric, started)
    now = clock.now()
    finance = authority.has("report.finance")
    items: list[tuple[str, int, datetime | None, str]] = []
    pend = list(pending.pending_issues())
    items.append(
        (
            "Issues pending a bill reference",
            len(pend),
            pend[0].posted_document.posted_at if pend and pend[0].posted_document else None,
            "/issue/pending/",
        )
    )
    for label, queryset, link in (
        ("Issue drafts not yet posted", IssueDraft.objects.filter(status="draft"), ""),
        (
            "Delivery checks saved but not submitted",
            DeliveryCheck.objects.filter(status="draft", submitted_at__isnull=True),
            "/purchases/",
        ),
        (
            "Stock adjustments awaiting a second person",
            AdjustmentDraft.objects.filter(status="draft"),
            "/stock/adjust/",
        ),
    ):
        count, oldest = _waiting(queryset)
        items.append((label, count, oldest, link))
    if finance:
        count, oldest = _waiting(SupplierInvoice.objects.filter(status="draft"))
        items.append(("Supplier invoices not yet posted", count, oldest, "/purchases/"))
        reversed_ids = PostedDocument.objects.filter(reversal_of__isnull=False).values(
            "reversal_of_id"
        )
        waiting = [
            line
            for line in SupplierReturnLine.objects.exclude(
                supplier_return__document_id__in=reversed_ids
            )
            if pending_quantity(line) > 0
        ]
        items.append(
            ("Returns dispatched and awaiting a credit", len(waiting), None, "/stock/returns/")
        )
    else:
        report.omitted.append("Supplier invoices and returns awaiting settlement")
    rows = [
        Row(
            {
                "what": label,
                "count": count,
                "oldest": age_text(oldest, now) if oldest and count else "",
            },
            (f"{i}", label),
            link,
        )
        for i, (label, count, oldest, link) in enumerate(items)
    ]
    fill_page(
        report,
        rows,
        params,
        [
            Column("what", "Work"),
            Column("count", "Count", "int"),
            Column("oldest", "Oldest waiting"),
        ],
    )
    report.figures = [
        Figure("work", "Items of work awaiting review", "int", sum(i[1] for i in items))
    ]
    report.notes = [
        "Drafts, issues without a bill reference and settlements still pending: exception counts, "
        "not negligence scores. A saved draft has changed no stock and no money.",
    ]
    report.empty_text = "Nothing is waiting."
    return report


register(
    Metric(
        key="work-awaiting-review",
        title="Work awaiting review",
        group="review",
        needs=ANY_REPORT,
        version="1",
        basis="Drafts, references not yet recorded, mismatches and pending settlements.",
        display_rule="Exception counts, not negligence scores.",
        build=build_work_awaiting,
        historic=False,
    )
)
