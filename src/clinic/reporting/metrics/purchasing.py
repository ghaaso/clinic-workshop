"""Purchasing metrics (report.stock): receipts awaiting verification, order lines not supplied
and the reorder review.

These are current-state lists: a saved delivery check or an open order line is a draft or a
mutable line, not a posted effect, so they cannot be rebuilt for an earlier date (the report
refuses an earlier as-of instead of labelling today's list with a past date). Nothing here posts
or orders anything.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime
from decimal import Decimal

from clinic.catalogue.models import Item
from clinic.identity.permissions import Authority
from clinic.purchasing import orders, receiving
from clinic.purchasing.units import show
from clinic.reporting.base import fill_page, metric_link, skeleton
from clinic.reporting.envelope import Column, Figure, Params, Report, Row
from clinic.reporting.metrics.stock import item_name, on_hand_by_item
from clinic.reporting.registry import Metric, register
from clinic.shared import clock


def age_text(since: datetime, now: datetime) -> str:
    """The waiting time as the purchasing screens write it: "N h" or "D d H h"."""
    hours = max(int((now - since).total_seconds() // 3600), 0)
    days, rest = divmod(hours, 24)
    return f"{days} d {rest} h" if days else f"{hours} h"


# --- receipts awaiting verification -----------------------------------------------------------


def build_awaiting(authority: Authority, params: Params, metric: Metric, started: object) -> Report:
    report = skeleton(authority, params, metric, started)
    now = clock.now()
    checks = receiving.awaiting_verification()
    rows = []
    for check in checks:
        submitted = check.submitted_at or now
        maker = check.created_by.full_name or check.created_by.username
        rows.append(
            Row(
                {
                    "number": check.number,
                    "supplier": check.supplier.name,
                    "delivered": check.delivery_date,
                    "receiver": maker,
                    "waiting": age_text(submitted, now),
                    "status": "Awaiting verification",
                },
                (submitted.isoformat(), check.number),
                "/purchases/awaiting-verification/",
            )
        )
    fill_page(
        report,
        rows,
        params,
        [
            Column("number", "Delivery check"),
            Column("supplier", "Supplier"),
            Column("delivered", "Delivered", "date"),
            Column("receiver", "Saved by"),
            Column("waiting", "Waiting"),
            Column("status", "Status", "status"),
        ],
    )
    report.figures = [Figure("awaiting", "Delivery checks awaiting verification", "int", len(rows))]
    report.notes = [
        "Saved delivery checks not yet verified and posted. Goods may be on the shelf, but "
        "they are "
        "not on hand until posted. This is an exception count, not a performance score.",
    ]
    report.detail_links = [("Open the list", "/purchases/awaiting-verification/")]
    report.empty_text = "No delivery check is waiting for verification."
    return report


register(
    Metric(
        key="awaiting-verification",
        title="Receipts awaiting verification",
        group="purchasing",
        needs=(("report.stock",),),
        version="1",
        basis="Saved delivery checks not yet posted, with age.",
        display_rule="Goods may be on the shelf but are not on-hand until posted.",
        build=build_awaiting,
        historic=False,
    )
)


# --- order lines not supplied -----------------------------------------------------------------


def build_not_supplied(
    authority: Authority, params: Params, metric: Metric, started: object
) -> Report:
    report = skeleton(authority, params, metric, started)
    lines = [
        (line, open_qty) for line, open_qty in orders.open_lines() if line.order.status == "ordered"
    ]
    received = orders.received_by_line([line.pk for line, _ in lines])
    rows = []
    for line, open_qty in lines:
        order = line.order
        rows.append(
            Row(
                {
                    "order": f"{order.number} line {line.line_no}",
                    "supplier": order.supplier.name,
                    "item": item_name(line.item),
                    "ordered": show(line.ordered_base, line.item.base_unit),
                    "received": show(received.get(line.pk, Decimal(0)), line.item.base_unit),
                    "open": show(open_qty, line.item.base_unit),
                    "times_requested": line.times_requested,
                    "disposition": line.get_disposition_display(),
                },
                (order.number, f"{line.line_no:06d}", str(line.pk)),
                "/purchases/not-supplied/",
            )
        )
    fill_page(
        report,
        rows,
        params,
        [
            Column("order", "Order line"),
            Column("supplier", "Supplier"),
            Column("item", "Item"),
            Column("ordered", "Ordered", "measure"),
            Column("received", "Received", "measure"),
            Column("open", "Open", "measure"),
            Column("times_requested", "Times requested", "int"),
            Column("disposition", "Disposition", "status"),
        ],
    )
    report.figures = [Figure("lines", "Ordered lines with a quantity still open", "int", len(rows))]
    report.notes = [
        "Ordered less received less cancelled, per line, with its disposition and the number of "
        "times it was requested. It is shown beside on-hand and never triggers an order.",
    ]
    report.detail_links = [("Open the list", "/purchases/not-supplied/")]
    report.empty_text = "No ordered line has a quantity still open."
    return report


register(
    Metric(
        key="order-lines-not-supplied",
        title="Order lines not supplied",
        group="purchasing",
        needs=(("report.stock",),),
        version="1",
        basis=(
            "Ordered less received less cancelled per line, with disposition and times requested."
        ),
        display_rule="Shown beside on-hand; never triggers an automatic order.",
        build=build_not_supplied,
        historic=False,
    )
)


# --- reorder review ---------------------------------------------------------------------------


def build_reorder(authority: Authority, params: Params, metric: Metric, started: object) -> Report:
    """Items against their reorder review level. The catalogue has no such field yet (S05's
    ``variance_review_level`` is a different threshold), so every item shows "review level not
    set": nothing is called at or below its level, and the count is stated as unknown."""
    report = skeleton(authority, params, metric, started)
    items = list(Item.objects.filter(is_active=True).order_by("name_key", "pk"))
    stock = on_hand_by_item(params.as_of)
    open_by_item: defaultdict[object, Decimal] = defaultdict(Decimal)
    for line, open_qty in orders.open_lines():
        open_by_item[line.item_id] += open_qty
    rows = [
        Row(
            {
                "item": item_name(item),
                "on_hand": show(stock.get(item.pk, (Decimal(0), Decimal(0)))[0], item.base_unit),
                "open_order": show(open_by_item.get(item.pk, Decimal(0)), item.base_unit),
                "review_level": "review level not set",
            },
            (item.name_key, str(item.pk)),
            metric_link("on-hand", view="transactions", item=item.pk),
        )
        for item in items
    ]
    fill_page(
        report,
        rows,
        params,
        [
            Column("item", "Item"),
            Column("on_hand", "On hand", "measure"),
            Column("open_order", "Open order quantity (saved and ordered)", "measure"),
            Column("review_level", "Review level", "status"),
        ],
    )
    report.figures = [
        Figure(
            "at_or_below",
            "Items at or below their review level",
            "int",
            None,
            note="Not available: no item has a review level yet.",
        ),
        Figure("with_open_order", "Items with an open order quantity", "int", len(open_by_item)),
    ]
    report.unknown_count = len(items)
    report.unknown_note = (
        "Items with no reorder review level (the catalogue field does not exist yet)."
    )
    report.notes = [
        "Nothing is called low stock until a review level exists. The review level is not the "
        "variance review level of counts. No order is ever placed from this list."
    ]
    report.detail_links = [("Reorder review", "/stock/reorder/")]
    report.empty_text = "No active item is in the catalogue."
    return report


register(
    Metric(
        key="reorder-review",
        title="Items at or below review level",
        group="purchasing",
        needs=(("report.stock",),),
        version="1",
        basis="On-hand against the item's optional reorder review level, with open order quantity.",
        display_rule=(
            "Shows 'review level not set' for every item until the catalogue field exists."
        ),
        build=build_reorder,
        historic=False,
    )
)
