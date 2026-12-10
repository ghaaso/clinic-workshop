"""Stock metrics (report.stock; the valuation estimate needs report.finance): on-hand,
valuation estimate, near expiry, return deadlines and days since each medicine's last count.

All of them read the stock ledger through one cutoff date: a movement counts when its document's
``posting_date`` is on or before ``as_of``. A reversal is its own movement with its own date, so
the original and its exact opposite net once, never twice and never zero-then-minus.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from django.db.models import Max, Q, Sum

from clinic.catalogue.models import Item
from clinic.finance.models import InvoiceMatch
from clinic.finance.reports import live_as_of
from clinic.identity.permissions import Authority
from clinic.inventory.models import Batch, LayerAllocation, StockLayer, StockMovement
from clinic.inventory.services import expiry_text
from clinic.purchasing.models import DeliveryCheck, DeliveryCheckLine, ReturnPolicyVersion
from clinic.purchasing.units import show
from clinic.reconciliation.models import Count
from clinic.reporting import envelope as env
from clinic.reporting.base import (
    NOT_SHOWN,
    document_links,
    fill_page,
    lines_link,
    local_date,
    local_day_end,
    metric_link,
    skeleton,
    withheld_ids,
)
from clinic.reporting.envelope import Column, Figure, Param, Params, Report, Row
from clinic.reporting.registry import Metric, register
from clinic.shared import clock

SIX = Decimal("0.000001")
DEFAULT_HORIZON_DAYS = 90  # near expiry (the catalogue's list uses the same 90 days)
DEFAULT_RETURN_WINDOW_DAYS = 30
DEFAULT_COUNT_OVERDUE_DAYS = 14  # two weekly cycles: a PROPOSED default (owner question)
HORIZON = Param(
    "horizon_days",
    "Days ahead",
    env.parse_positive_int(730),
    DEFAULT_HORIZON_DAYS,
    "Batches whose last day of use falls within this many days.",
)
ITEM = Param("item", "Item", env.parse_uuid, None, "Limit to one item.")
BATCH = Param("batch", "Batch", env.parse_uuid, None, "Limit to one batch.")


def item_name(item: Item) -> str:
    return str(item)


def _item_key(item: Item) -> tuple[str, str]:
    return (item.name_key, str(item.pk))


def last_day_of_use(batch: Batch) -> date | None:
    """The last day the batch may be issued (S01 rule: a day expiry is usable through that day;
    a month-only expiry ends at the start of its month, so the day before is the last)."""
    if batch.expiry_date is None:
        return None
    if batch.expiry_precision == "month":
        return batch.expiry_date - timedelta(days=1)
    return batch.expiry_date


def awaiting_verification_count() -> int:
    """Saved delivery checks not yet posted: goods may sit on the shelf but are not on-hand."""
    return DeliveryCheck.objects.filter(status="draft", submitted_at__isnull=False).count()


# --- on-hand ----------------------------------------------------------------------------------


def _movements(as_of: date) -> Any:
    return StockMovement.objects.filter(document__posting_date__lte=as_of)


def on_hand_by_item(
    as_of: date, item_id: str | None = None, batch_id: str | None = None
) -> dict[uuid.UUID, tuple[Decimal, Decimal]]:
    """(total, of which in HOLD) per item from the movements through the cutoff."""
    rows = _movements(as_of)
    if item_id:
        rows = rows.filter(item_id=item_id)
    if batch_id:
        rows = rows.filter(batch_id=batch_id)
    return {
        row["item_id"]: (Decimal(row["total"] or 0), Decimal(row["hold"] or 0))
        for row in rows.values("item_id").annotate(
            total=Sum("delta"), hold=Sum("delta", filter=Q(location__kind="hold"))
        )
    }


def build_on_hand(authority: Authority, params: Params, metric: Metric, started: object) -> Report:
    report = skeleton(authority, params, metric, started)
    item_id = params.filters.get("item")
    batch_id = params.filters.get("batch")
    if params.view == "transactions":
        return _movement_list(authority, params, report, item_id, batch_id)
    totals = on_hand_by_item(params.as_of, item_id, batch_id)
    items = Item.objects.in_bulk(list(totals))
    rows = []
    for pk, (total, hold) in totals.items():
        item = items[pk]
        rows.append(
            Row(
                {
                    "item": item_name(item),
                    "unit": item.base_unit,
                    "on_hand": total,
                    "in_hold": hold,
                },
                _item_key(item),
                metric_link(
                    "on-hand", view="transactions", item=pk, as_of=params.as_of.isoformat()
                ),
            )
        )
    fill_page(
        report,
        rows,
        params,
        [
            Column("item", "Item"),
            Column("unit", "Unit"),
            Column("on_hand", "On hand", "qty"),
            Column("in_hold", "Of which on hold", "qty"),
        ],
    )
    report.figures = [
        Figure("items_listed", "Items with stock records", "int", len(rows)),
        Figure(
            "items_with_stock",
            "Items with stock on hand",
            "int",
            sum(1 for row in rows if row.cells["on_hand"] > 0),
        ),
    ]
    report.notes = [
        "Each quantity is in its own item's base unit; quantities of different items are never "
        "added together.",
        "Opening stock plus signed movements through the as-of date; a reversal counts as its "
        "own opposite movement.",
    ]
    if params.as_of == clock.local_date():
        waiting = awaiting_verification_count()
        report.excluded_count = waiting
        report.excluded_note = (
            "Delivery checks saved but not yet verified and posted: goods may be on the shelf, "
            "but they are not on hand until posted."
        )
        report.detail_links = [
            ("Delivery checks awaiting verification", "/purchases/awaiting-verification/")
        ]
    report.empty_text = "No stock has been recorded yet."
    return report


def _movement_list(
    authority: Authority,
    params: Params,
    report: Report,
    item_id: str | None,
    batch_id: str | None = None,
) -> Report:
    moves = (
        _movements(params.as_of)
        .select_related("document", "item", "batch", "location")
        .order_by("posted_at", "id")
    )
    if item_id:
        moves = moves.filter(item_id=item_id)
    if batch_id:
        moves = moves.filter(batch_id=batch_id)
    documents = [move.document for move in moves]
    links = document_links(authority, documents)
    withheld = withheld_ids(authority, [d.pk for d in documents])
    rows = []
    for move in moves:
        doc = move.document
        number = NOT_SHOWN if doc.pk in withheld else doc.number
        rows.append(
            Row(
                {
                    "date": doc.posting_date,
                    "document": number,
                    "kind": move.kind,
                    "item": item_name(move.item),
                    "lot": move.batch.lot or "(no lot)",
                    "location": move.location.name,
                    "change": move.delta,
                },
                (move.posted_at.isoformat(), str(move.pk)),
                links.get(doc.pk, ""),
            )
        )
    fill_page(
        report,
        rows,
        params,
        [
            Column("date", "Posted on", "date"),
            Column("document", "Document"),
            Column("kind", "Kind"),
            Column("item", "Item"),
            Column("lot", "Lot"),
            Column("location", "Location"),
            Column("change", "Change", "qty"),
        ],
    )
    total = (
        sum((row.cells["change"] for row in rows), Decimal(0))
        if report.next_cursor == "" and not params.cursor
        else None
    )
    if item_id and total is not None:
        report.figures = [Figure("sum", "Sum of the movements listed", "qty", total)]
    report.notes = [
        "Every movement through the as-of date, a reversal as its own opposite line. "
        "Each row opens its document in History when you may see it."
    ]
    report.detail_links = [
        ("Back to on-hand", metric_link("on-hand", as_of=params.as_of.isoformat()))
    ]
    return report


register(
    Metric(
        key="on-hand",
        title="On-hand",
        group="stock",
        needs=(("report.stock",),),
        version="1",
        basis="Opening plus signed stock movements through the cutoff, by base unit.",
        display_rule="Never add incompatible units; batch and location drill-down.",
        build=build_on_hand,
        params=(ITEM, BATCH),
        transactions=True,
    )
)


# --- layers as at a cutoff --------------------------------------------------------------------


def layers_at(as_of: date, *, item_id: str | None = None) -> list[tuple[StockLayer, Decimal]]:
    """Each layer created on or before the cutoff with what remained of it then: its original
    quantity less every allocation of a movement on or before the cutoff (a reversal's give-back
    is a negative allocation, a reversal of its own receipt a positive one)."""
    layers = StockLayer.objects.filter(
        created_by__document__posting_date__lte=as_of
    ).select_related("batch__item", "created_by", "location")
    if item_id:
        layers = layers.filter(batch__item_id=item_id)
    taken = {
        row["layer_id"]: Decimal(row["q"] or 0)
        for row in LayerAllocation.objects.filter(movement__document__posting_date__lte=as_of)
        .values("layer_id")
        .annotate(q=Sum("quantity"))
    }
    found = []
    for layer in layers:
        remaining = layer.original - taken.get(layer.pk, Decimal(0))
        if remaining > 0:
            found.append((layer, remaining))
    return found


def layer_roots(layer_ids: Iterable[uuid.UUID]) -> dict[uuid.UUID, uuid.UUID]:
    """The receipt layer each layer descends from (a transfer makes a child layer that keeps its
    parent's cost and delivery, so cost and return deadline belong to the root)."""
    parents = dict(StockLayer.objects.filter(pk__in=list(layer_ids)).values_list("pk", "parent_id"))
    asked = set(parents)
    missing = {p for p in parents.values() if p and p not in parents}
    while missing:
        more = dict(StockLayer.objects.filter(pk__in=missing).values_list("pk", "parent_id"))
        parents.update(more)
        missing = {p for p in more.values() if p and p not in parents}

    def root(pk: uuid.UUID) -> uuid.UUID:
        while parents.get(pk):
            pk = parents[pk]
        return pk

    return {pk: root(pk) for pk in asked}


@dataclass(frozen=True, slots=True)
class Cost:
    """A layer's known cost at the cutoff as an exact ratio: ``amount`` minor units for
    ``quantity`` base units (the invoice matches standing on its root receipt layer, summed), or
    the receipt's own unit cost over one. Never rounded before it is multiplied (G09-10)."""

    amount: Decimal
    quantity: Decimal
    source: str  # "invoice" or "receipt"
    root: uuid.UUID

    def value_of(self, remaining: Decimal) -> Decimal:
        return remaining * self.amount / self.quantity

    @property
    def unit(self) -> Decimal:
        return (self.amount / self.quantity).quantize(SIX, rounding=ROUND_HALF_UP)


def unit_costs_at(layer_ids: list[uuid.UUID], as_of: date) -> dict[uuid.UUID, Cost]:
    """Known cost per layer at the cutoff: the quantity-weighted average of the invoice matches
    standing then on the layer's root receipt layer (S06's rule: their amounts over their
    quantities), else the root's own receipt cost. A layer with neither is absent (unknown, never
    zero)."""
    roots = layer_roots(layer_ids)
    matches = live_as_of(InvoiceMatch.objects.filter(layer_id__in=set(roots.values())), as_of)
    totals = {
        row["layer_id"]: (Decimal(row["q"] or 0), Decimal(int(row["a"] or 0)))
        for row in matches.values("layer_id").annotate(q=Sum("quantity"), a=Sum("amount_minor"))
    }
    own = dict(
        StockLayer.objects.filter(pk__in=set(layer_ids) | set(roots.values())).values_list(
            "pk", "unit_cost"
        )
    )
    costs: dict[uuid.UUID, Cost] = {}
    for pk in layer_ids:
        root = roots.get(pk, pk)
        quantity, amount = totals.get(root, (Decimal(0), Decimal(0)))
        if quantity > 0:
            costs[pk] = Cost(amount, quantity, "invoice", root)
        elif (own_cost := own.get(root, own.get(pk))) is not None:
            costs[pk] = Cost(Decimal(own_cost), Decimal(1), "receipt", root)
    return costs


def minor_units(value: Decimal) -> int:
    """Round once, half away from zero (D00-18), to whole minor units."""
    return int(value.quantize(Decimal(1), rounding=ROUND_HALF_UP))


VALUATION_BASIS = (
    "Remaining receipt-layer quantity at the as-of date times its known cost then: the "
    "quantity-weighted average of the invoice matches standing on its receipt (S06's rule), else "
    "the receipt's own cost."
)


def build_valuation(
    authority: Authority, params: Params, metric: Metric, started: object
) -> Report:
    report = skeleton(authority, params, metric, started)
    item_id = params.filters.get("item")
    found = layers_at(params.as_of, item_id=item_id)
    costs = unit_costs_at([layer.pk for layer, _ in found], params.as_of)
    if params.view == "transactions":
        return _layer_list(authority, params, report, found, costs)
    by_item: dict[uuid.UUID, dict[str, Any]] = {}
    for layer, remaining in found:
        item = layer.batch.item
        row = by_item.setdefault(
            item.pk,
            {
                "item": item,
                "known": Decimal(0),
                "unknown": Decimal(0),
                "value": Decimal(0),
                "layers": 0,
            },
        )
        if layer.pk in costs:
            row["known"] += remaining
            row["value"] += costs[layer.pk].value_of(remaining)
        else:
            row["unknown"] += remaining
            row["layers"] += 1
    rows = []
    total = 0
    unknown_layers = 0
    for pk, row in by_item.items():
        item = row["item"]
        value = minor_units(row["value"]) if row["known"] else None
        total += value or 0
        unknown_layers += row["layers"]
        rows.append(
            Row(
                {
                    "item": item_name(item),
                    "unit": item.base_unit,
                    "known_qty": row["known"],
                    "unknown_qty": row["unknown"],
                    "value": value,
                    "coverage": "Cost unknown"
                    if not row["known"]
                    else ("Complete" if not row["unknown"] else "Incomplete"),
                },
                _item_key(item),
                metric_link(
                    "valuation", view="transactions", item=pk, as_of=params.as_of.isoformat()
                ),
            )
        )
    fill_page(
        report,
        rows,
        params,
        [
            Column("item", "Item"),
            Column("unit", "Unit"),
            Column("known_qty", "Quantity with a known cost", "qty"),
            Column("unknown_qty", "Quantity with unknown cost", "qty"),
            Column("value", "Estimated value", "money"),
            Column("coverage", "Cost coverage", "status"),
        ],
    )
    report.figures = [
        Figure(
            "estimate",
            "Estimated value of stock with a known cost",
            "money",
            total if any(r.cells["value"] is not None for r in rows) else None,
            note="An operational estimate, not statutory stock value and not profit.",
            link=lines_link(metric, params),
        ),
        Figure("unknown_layers", "Receipt layers with unknown cost", "int", unknown_layers),
    ]
    report.unknown_count = unknown_layers
    report.unknown_note = (
        "Quantity whose cost is not known is not valued at zero: it is shown as incomplete "
        "coverage."
    )
    report.notes = [
        VALUATION_BASIS + " Each item's value is computed exactly and rounded once to minor "
        "units; the total is the sum of those rounded values."
    ]
    report.empty_text = "No stock layers are recorded yet."
    return report


def _layer_list(
    authority: Authority,
    params: Params,
    report: Report,
    found: list[tuple[StockLayer, Decimal]],
    costs: dict[uuid.UUID, Cost],
) -> Report:
    """The layers behind the estimate (G09-04): each remaining layer at the cutoff, the receipt it
    comes from, the matches standing on that receipt, its unit cost then and its value before the
    one rounding per item."""
    roots = layer_roots([layer.pk for layer, _ in found])
    receipts = {
        layer.pk: layer.created_by.document
        for layer in StockLayer.objects.filter(pk__in=set(roots.values())).select_related(
            "created_by__document"
        )
    }
    links = document_links(authority, list(receipts.values()))
    rows = []
    for layer, remaining in found:
        cost = costs.get(layer.pk)
        receipt = receipts.get(roots.get(layer.pk, layer.pk))
        rows.append(
            Row(
                {
                    "item": item_name(layer.batch.item),
                    "lot": layer.batch.lot or "(no lot)",
                    "location": layer.location.name,
                    "receipt": receipt.number if receipt else "",
                    "remaining": remaining,
                    "matched_qty": cost.quantity if cost and cost.source == "invoice" else None,
                    "matched_amount": int(cost.amount)
                    if cost and cost.source == "invoice"
                    else None,
                    "unit_cost": cost.unit if cost else None,
                    "basis": {"invoice": "Invoice matches", "receipt": "Receipt cost"}.get(
                        cost.source if cost else "", "Cost unknown"
                    ),
                    "value": cost.value_of(remaining).quantize(SIX, rounding=ROUND_HALF_UP)
                    if cost
                    else None,
                },
                (item_name(layer.batch.item), layer.batch.lot or "", str(layer.pk)),
                links.get(receipt.pk, "") if receipt else "",
            )
        )
    fill_page(
        report,
        rows,
        params,
        [
            Column("item", "Item"),
            Column("lot", "Lot"),
            Column("location", "Location"),
            Column("receipt", "Receipt"),
            Column("remaining", "Remaining", "qty"),
            Column("matched_qty", "Matched quantity", "qty"),
            Column("matched_amount", "Matched amount", "money"),
            Column("unit_cost", "Unit cost (minor units)", "qty"),
            Column("basis", "Cost from", "status"),
            Column("value", "Value before rounding (minor units)", "qty"),
        ],
    )
    report.unknown_count = sum(1 for layer, _ in found if layer.pk not in costs)
    report.unknown_note = "A layer with no known cost is listed with its value unknown."
    report.notes = [
        VALUATION_BASIS + " The unit cost is shown to six decimals for reading; the value uses "
        "the exact ratio and the summary rounds each item's sum once."
    ]
    report.detail_links = [
        ("Back to the valuation estimate", metric_link("valuation", as_of=params.as_of.isoformat()))
    ]
    report.empty_text = "No stock layer remains at this date."
    return report


register(
    Metric(
        key="valuation",
        title="Valuation estimate",
        group="stock",
        needs=(("report.finance",),),
        version="2",
        basis=VALUATION_BASIS,
        display_rule=(
            "Show known-cost coverage and unknown quantity; not statutory stock value or profit."
        ),
        build=build_valuation,
        params=(ITEM,),
        transactions=True,
    )
)


# --- near expiry ------------------------------------------------------------------------------


def build_near_expiry(
    authority: Authority, params: Params, metric: Metric, started: object
) -> Report:
    report = skeleton(authority, params, metric, started)
    horizon = int(params.filters.get("horizon_days", DEFAULT_HORIZON_DAYS))
    held = {
        row["batch_id"]: Decimal(row["q"] or 0)
        for row in _movements(params.as_of).values("batch_id").annotate(q=Sum("delta"))
        if Decimal(row["q"] or 0) > 0
    }
    batches = Batch.objects.select_related("item").in_bulk(list(held))
    rows = []
    near = unknown = 0
    for pk, quantity in held.items():
        batch = batches[pk]
        last = last_day_of_use(batch)
        key = (last.isoformat() if last else "9999-99-99", batch.item.name_key, str(batch.pk))
        if last is None:
            unknown += 1
            status, days = "Expiry unknown", None
        else:
            days = (last - params.as_of).days
            if days > horizon:
                continue
            status = "Expired" if days < 0 else "Near expiry"
            near += 1
        rows.append(
            Row(
                {
                    "item": item_name(batch.item),
                    "lot": batch.lot or "(no lot)",
                    "expiry": expiry_text(batch),
                    "quantity": f"{show(quantity, batch.item.base_unit)}",
                    "days_left": days,
                    "status": status,
                },
                key,
                metric_link(
                    "on-hand",
                    view="transactions",
                    item=batch.item_id,
                    batch=batch.pk,  # the batch itself, not the whole item (G09-11)
                    as_of=params.as_of.isoformat(),
                ),
            )
        )
    fill_page(
        report,
        rows,
        params,
        [
            Column("item", "Item"),
            Column("lot", "Lot"),
            Column("expiry", "Expiry as printed"),
            Column("quantity", "On hand", "measure"),
            Column("days_left", "Days of use left", "int"),
            Column("status", "Status", "status"),
        ],
    )
    report.figures = [
        Figure("near_expiry", f"Batches expired or within {horizon} days", "int", near),
    ]
    report.unknown_count = unknown
    report.unknown_note = "Batches with stock and no recorded expiry, listed after the others."
    report.notes = [
        f"Positive on-hand batches whose last day of use is within {horizon} days of "
        f"{params.as_of.isoformat()}. A day expiry is usable through that day; a month-only expiry "
        "ends at the start of its month. Expiry is not the supplier return deadline.",
    ]
    report.detail_links = [("Return deadlines", metric_link("return-deadlines"))]
    report.empty_text = "No batch with stock is near its expiry for these filters."
    return report


register(
    Metric(
        key="near-expiry",
        title="Near expiry",
        group="stock",
        needs=(("report.stock",),),
        version="1",
        basis="Positive on-hand batches with expiry within the selected horizon.",
        display_rule="Horizon configurable; expiry is distinct from return deadline.",
        build=build_near_expiry,
        params=(HORIZON,),
        transactions=False,
    )
)


# --- return deadlines -------------------------------------------------------------------------


def _policies(
    supplier_ids: Iterable[uuid.UUID], recorded_before: Any
) -> dict[uuid.UUID, list[ReturnPolicyVersion]]:
    """The return-policy versions of these suppliers recorded before ``recorded_before``, newest
    effective date (then version) first, from one query (query follow-up of S11 N1: it was one
    query per delivered layer)."""
    found: dict[uuid.UUID, list[ReturnPolicyVersion]] = defaultdict(list)
    for version in ReturnPolicyVersion.objects.filter(
        supplier_id__in=set(supplier_ids), recorded_at__lt=recorded_before
    ).order_by("-effective_from", "-version"):
        found[version.supplier_id].append(version)
    return found


def _policy_at(
    versions: dict[uuid.UUID, list[ReturnPolicyVersion]], supplier_id: uuid.UUID, delivery: date
) -> ReturnPolicyVersion | None:
    """The supplier's policy in force for a delivery: the first of its versions (newest
    effective date, then version, first) effective on or before the delivery date."""
    return next((v for v in versions.get(supplier_id, []) if v.effective_from <= delivery), None)


def build_return_deadlines(
    authority: Authority, params: Params, metric: Metric, started: object
) -> Report:
    report = skeleton(authority, params, metric, started)
    window = int(params.filters.get("within_days", DEFAULT_RETURN_WINDOW_DAYS))
    found = layers_at(params.as_of)
    root_of = layer_roots(layer.pk for layer, _ in found)
    roots: dict[uuid.UUID, list[tuple[StockLayer, Decimal]]] = {
        r: [] for r in set(root_of.values())
    }
    for layer, remaining in found:
        roots[root_of[layer.pk]].append((layer, remaining))
    root_layers = StockLayer.objects.filter(pk__in=list(roots)).select_related(
        "created_by__document", "batch__item"
    )
    wanted = {
        (layer.created_by.document_id, layer.created_by.line_no): layer
        for layer in root_layers
        if layer.created_by.kind == "receipt"
    }
    lines = {
        (line.check_document.posted_document_id, line.line_no): line
        for line in DeliveryCheckLine.objects.filter(
            check_document__posted_document_id__in=[d for d, _ in wanted]
        ).select_related("check_document__supplier")
    }
    end = local_day_end(params.as_of)
    versions = _policies((line.check_document.supplier_id for line in lines.values()), end)
    rows = []
    unknown = not_receipt = passed = 0
    upcoming = 0
    for layer in root_layers:
        pairs = roots[layer.pk]
        remaining = sum((r for _, r in pairs), Decimal(0))
        line = lines.get((layer.created_by.document_id, layer.created_by.line_no))
        if layer.created_by.kind != "receipt" or line is None:
            not_receipt += 1
            continue
        check = line.check_document
        policy = _policy_at(versions, check.supplier_id, check.delivery_date)
        deadline = None
        if (
            policy is not None
            and policy.status == "confirmed"
            and policy.duration_days
            and not policy.eligible_items.strip()
        ):
            deadline = check.delivery_date + timedelta(days=policy.duration_days)
        batch = layer.batch
        cells: dict[str, Any] = {
            "supplier": check.supplier.name,
            "item": item_name(batch.item),
            "lot": batch.lot or "(no lot)",
            "delivered": check.delivery_date,
            "quantity": show(remaining, batch.item.base_unit),
        }
        if deadline is None:
            unknown += 1
            cells |= {"deadline": None, "days_left": None, "status": "Policy unknown"}
            key = ("9999-12-31", check.supplier.name, str(layer.pk))
        else:
            days = (deadline - params.as_of).days
            if days < 0:
                passed += 1  # said so below: it is not listed, and not silently dropped
                continue
            if days > window:
                continue
            upcoming += 1
            cells |= {"deadline": deadline, "days_left": days, "status": "Return by"}
            key = (deadline.isoformat(), check.supplier.name, str(layer.pk))
        rows.append(Row(cells, key, f"/suppliers/{check.supplier_id}/"))
    fill_page(
        report,
        rows,
        params,
        [
            Column("supplier", "Supplier"),
            Column("item", "Item"),
            Column("lot", "Lot"),
            Column("delivered", "Delivered", "date"),
            Column("quantity", "Quantity still held", "measure"),
            Column("deadline", "Return by", "date"),
            Column("days_left", "Days left", "int"),
            Column("status", "Status", "status"),
        ],
    )
    report.figures = [
        Figure("deadlines", f"Return deadlines within {window} days", "int", upcoming),
        Figure("unknown_policy", "Stock under an unknown return policy", "int", unknown),
    ]
    report.unknown_count = unknown
    report.unknown_note = (
        "No confirmed return policy covers this stock, so no deadline is stated. The clinic's "
        "reported three months after delivery is not assumed for any supplier."
    )
    report.excluded_count = not_receipt + passed
    report.excluded_note = (
        "Held stock that did not come from a supplier delivery has no return deadline "
        f"({not_receipt}); stock whose confirmed deadline has already passed is not listed "
        f"({passed})."
    )
    report.notes = [
        "Delivery date plus the confirmed policy's calendar duration, for stock still held at the "
        "as-of date. Deadlines already passed are not listed."
    ]
    report.empty_text = "No stock has a return deadline in this window."
    return report


register(
    Metric(
        key="return-deadlines",
        title="Return deadlines",
        group="stock",
        needs=(("report.stock",),),
        version="1",
        basis="Delivery date plus the confirmed policy version's calendar duration.",
        display_rule="Unknown policy listed separately; no universal three-month assumption.",
        build=build_return_deadlines,
        params=(
            Param(
                "within_days",
                "Days ahead",
                env.parse_positive_int(365),
                DEFAULT_RETURN_WINDOW_DAYS,
                "Deadlines falling within this many days.",
            ),
        ),
    )
)


# --- days since the last count ----------------------------------------------------------------


def build_last_count(
    authority: Authority, params: Params, metric: Metric, started: object
) -> Report:
    report = skeleton(authority, params, metric, started)
    overdue = int(params.filters.get("overdue_days", DEFAULT_COUNT_OVERDUE_DAYS))
    end = local_day_end(params.as_of)
    stock = {
        item_id: total
        for item_id, (total, _hold) in on_hand_by_item(params.as_of).items()
        if total > 0
    }
    items = Item.objects.filter(pk__in=list(stock))  # active or not: stock held is counted
    latest = {
        row["item_id"]: row["last"]
        for row in Count.objects.filter(
            status="posted", observed_at__isnull=False, observed_at__lt=end
        )
        .exclude(set_aside__set_at__lt=end)
        .values("item_id")
        .annotate(last=Max("observed_at"))
    }
    later = defaultdict(int)
    for item_id, observed in latest.items():
        later[item_id] = StockMovement.objects.filter(
            item_id=item_id, posted_at__gt=observed, document__posting_date__lte=params.as_of
        ).count()

    rows = []
    exceptions = 0
    for item in items:
        observed = latest.get(item.pk)
        if observed is None:
            days, status, when = None, "Never counted", None
            exceptions += 1
            key = ("0", item.name_key, str(item.pk))
        else:
            when = local_date(observed)
            days = (params.as_of - when).days
            status = "Count overdue" if days > overdue else "Counted"
            exceptions += days > overdue
            key = (f"{1_000_000 - days:07d}", item.name_key, str(item.pk))
        rows.append(
            Row(
                {
                    "item": item_name(item),
                    "last_count": when,
                    "days_since": days,
                    "movements_since": later.get(item.pk, 0) if observed else None,
                    "status": status,
                },
                key,
                "/counts/",
            )
        )
    fill_page(
        report,
        rows,
        params,
        [
            Column("item", "Item"),
            Column("last_count", "Last counted", "date"),
            Column("days_since", "Days since", "int"),
            Column("movements_since", "Movements since", "int"),
            Column("status", "Status", "status"),
        ],
    )
    report.figures = [
        Figure(
            "never_or_overdue",
            f"Never counted or not counted for over {overdue} days",
            "int",
            exceptions,
        ),
        Figure("with_stock", "Medicines with stock", "int", len(rows)),
    ]
    report.excluded_count = Item.objects.filter(is_active=True).exclude(pk__in=list(stock)).count()
    report.excluded_note = "Active items with no stock recorded at the as-of date are not listed."
    report.notes = [
        "Medicines with stock, most overdue first. A medicine never counted shows no date rather "
        "than zero days. A set-aside count does not count.",
        f"Counted more than {overdue} days ago is flagged: this default is a proposal.",
    ]
    report.empty_text = "No medicine with stock is recorded yet."
    return report


register(
    Metric(
        key="last-count",
        title="Days since each medicine's last count",
        group="stock",
        needs=(("report.stock",),),
        version="1",
        basis="Latest accepted count per medicine with stock; later movements counted since.",
        display_rule="Blank is not zero: a medicine never counted shows no date.",
        build=build_last_count,
        params=(
            Param(
                "overdue_days",
                "Overdue after (days)",
                env.parse_positive_int(365),
                DEFAULT_COUNT_OVERDUE_DAYS,
                "Counted longer ago than this is flagged.",
            ),
        ),
    )
)
