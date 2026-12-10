"""S06 physical returns to a supplier: return movements out of named receipt layers.

Implementation plan S06 ("physical returns ... independent of recognized settlement"); S06
decision record D06-12 to D06-14. A return is posted through
:func:`clinic.operations.kernel.run_command` and moves stock only through
:func:`clinic.inventory.ledger.post_lines` (kind ``return``); it has no journal, no payable and
no cash effect. What the supplier gives for it (a credit, a refund, replacement goods) is
recognized by its own document and linked to the return line afterwards
(:mod:`clinic.finance.supplier_returns`).

The return period: a supplier's policy version in force on the delivery date (S03's
``current_policy``). A confirmed policy gives the deadline, delivery date plus its days; with
no confirmed policy the line says "policy unknown" and there is no deadline. A confirmed
policy that lists eligible items (free text) is not applied to any item either: which items it
covers is not something the system can tell, so the line says the policy is unknown for it.
The REPORTED period (expired items within three months after delivery, counted from delivery,
not from expiry; supplier and item coverage unknown, PDF p.41 and the source audit) is shown
as a notice and never applied as a default (Q-07). A line outside a confirmed period or with
the policy unknown is dispatched only with evidence that the supplier takes it back. Goods go
back on or after the day they were delivered.

Layer choice: the person names the receipt layer. The stock ledger consumes a batch at a
location oldest delivery first, so a return that would take another delivery's stock is
refused rather than recorded against the wrong receipt (a selected-layer consumption is
proposed for the stock ledger, D06-13).
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import Any, Final

from django.utils import timezone

from clinic.inventory import ledger as stock_ledger
from clinic.inventory.models import LayerAllocation, StockLayer
from clinic.operations import cutoffs
from clinic.operations.kernel import (
    CommandContext,
    DocumentType,
    Outcome,
    Posting,
    register_document_type,
    run_command,
)
from clinic.operations.models import PostedDocument
from clinic.purchasing.models import (
    RETURN_REASONS,
    DeliveryCheckLine,
    ReturnPolicyVersion,
    Supplier,
    SupplierReturn,
    SupplierReturnLine,
)
from clinic.purchasing.orders import current_policy
from clinic.shared.errors import ClinicError, ErrorCode
from clinic.shared.quantity import Quantity

# Dispatch and reversal use stock.adjust until return.dispatch is registered (PROPOSED; the UI
# track's interim guard for UI-12).
DISPATCH: Final = "stock.adjust"
SUPPLIER_RETURN: Final = register_document_type(
    DocumentType("purchasing.supplier_return", "RTN", "stock", DISPATCH, label="Supplier return")
)
RETURNS_RECEIPT: Final = "returns_receipt"
REPORTED_PERIOD: Final = (
    "REPORTED: expired items may be returned within three months after delivery (counted "
    "from delivery, not from expiry). Which suppliers and items this covers is unknown; it is "
    "not confirmed and never applied to a supplier by default."
)
POLICY_UNKNOWN: Final = "Return policy unknown"
POLICY_UNKNOWN_FOR_ITEM: Final = "Return policy unknown for this item (the policy lists items)"


def _invalid(message: str, field_name: str | None = None, next_action: str = "") -> ClinicError:
    return ClinicError(
        ErrorCode.INVALID_VALUE,
        message,
        field_errors={field_name: [message]} if field_name else None,
        suggested_next_action=next_action,
    )


def _clean(text: str, limit: int, field_name: str) -> str:
    cleaned = " ".join((text or "").split())
    if len(cleaned) > limit:
        raise _invalid(f"At most {limit} characters.", field_name)
    return cleaned


# --- where a layer came from, and its return period ------------------------------------------


def root_layer(layer: StockLayer) -> StockLayer:
    """The receipt layer a (possibly transferred) layer descends from."""
    while layer.parent_id is not None:
        layer = StockLayer.objects.select_related("created_by").get(pk=layer.parent_id)
    return layer


def receipt_line_of(layer: StockLayer) -> DeliveryCheckLine | None:
    """The delivery-check line that received ``layer``'s stock, if it came from a receipt."""
    root = root_layer(layer)
    movement = root.created_by
    if movement.kind != "receipt":
        return None
    found: DeliveryCheckLine | None = (
        DeliveryCheckLine.objects.select_related("check_document", "check_document__supplier")
        .filter(check_document__posted_document_id=movement.document_id, line_no=movement.line_no)
        .first()
    )
    return found


@dataclass(frozen=True, slots=True)
class ReturnPeriod:
    """The return period of one receipt line: confirmed (policy and deadline) or unknown."""

    delivery_date: date
    policy: ReturnPolicyVersion | None
    deadline: date | None
    listed_items: bool = False

    @property
    def known(self) -> bool:
        return self.policy is not None

    def within(self, on: date) -> bool | None:
        return None if self.deadline is None else on <= self.deadline

    @property
    def label(self) -> str:
        if self.deadline is None:
            return POLICY_UNKNOWN_FOR_ITEM if self.listed_items else POLICY_UNKNOWN
        return (
            f"Return by {self.deadline:%d %b %Y} ({self.policy.duration_days} days from delivery)"  # type: ignore[union-attr]
        )


def return_period(receipt_line: DeliveryCheckLine) -> ReturnPeriod:
    """The confirmed policy in force on the delivery date, and its deadline; else unknown. A
    policy limited to listed items is unknown for every item (review R8)."""
    check = receipt_line.check_document
    policy = current_policy(check.supplier, check.delivery_date)
    if policy is None or policy.status != "confirmed" or not policy.duration_days:
        return ReturnPeriod(check.delivery_date, None, None)
    if policy.eligible_items.strip():
        return ReturnPeriod(check.delivery_date, None, None, listed_items=True)
    deadline = check.delivery_date + timedelta(days=policy.duration_days)
    return ReturnPeriod(check.delivery_date, policy, deadline)


def _standing(document_id: uuid.UUID | None) -> bool:
    return not PostedDocument.objects.filter(reversal_of_id=document_id).exists()


@dataclass(frozen=True, slots=True)
class ReturnableLayer:
    layer: StockLayer
    receipt_line: DeliveryCheckLine
    period: ReturnPeriod


def returnable_layers(supplier: Supplier) -> list[ReturnableLayer]:
    """Layers with stock that came from the supplier's standing receipts (UI-11/UI-12): only
    the first layer of each batch and location in the stock ledger's order, since stock leaves
    a holding from its oldest layer first and a return out of a later one is refused (root
    gate G06-15)."""
    rows = []
    front: dict[tuple[uuid.UUID, uuid.UUID], StockLayer] = {}
    for layer in (
        StockLayer.objects.filter(remaining__gt=0)
        .select_related("batch", "batch__item", "location", "created_by")
        .order_by("origin_sequence", "id")
    ):
        front.setdefault((layer.batch_id, layer.location_id), layer)
    layers = sorted(
        front.values(),
        key=lambda layer: (layer.batch.item.display_name, layer.origin_date, layer.origin_sequence),
    )
    for layer in layers:
        line = receipt_line_of(layer)
        if line is None or line.check_document.supplier_id != supplier.pk:
            continue
        if not _standing(line.check_document.posted_document_id):
            continue
        rows.append(ReturnableLayer(layer, line, return_period(line)))
    return rows


# --- dispatch ---------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ReturnLineInput:
    layer_id: uuid.UUID | str
    quantity: object
    evidence: str = ""


def dispatch_return(
    ctx: CommandContext,
    *,
    key: object,
    supplier_id: uuid.UUID | str,
    dispatch_date: date,
    reference: str,
    reason: str,
    lines: Sequence[ReturnLineInput],
    note: str = "",
    posting_date: date | None = None,
) -> Outcome:
    """Send goods back to a supplier (UI-12): one return movement per named layer."""
    cleaned = _clean(reference, 64, "reference")
    if not cleaned:
        raise _invalid("Enter the dispatch reference (return note or slip).", "reference")
    if reason not in {name for name, _ in RETURN_REASONS}:
        raise _invalid("Choose why the goods go back.", "reason")
    if dispatch_date > timezone.localdate(ctx.at):
        raise _invalid("The dispatch date cannot be in the future.", "dispatch_date")
    if not lines:
        raise _invalid("Choose at least one receipt layer to return from.", "lines")
    if len({str(line.layer_id) for line in lines}) != len(lines):
        raise _invalid("Each layer appears once in a return.", "lines")
    remark = _clean(note, 300, "note")
    payload = {
        "supplier": uuid.UUID(str(supplier_id)),
        "dispatch_date": dispatch_date,
        "reference": cleaned,
        "reason": reason,
        "note": remark,
        "lines": [
            [
                uuid.UUID(str(line.layer_id)),
                str(line.quantity),
                _clean(line.evidence, 300, "evidence"),
            ]
            for line in lines
        ],
        "posting_date": posting_date,
    }

    def body(posting: Posting) -> Mapping[str, Any]:
        supplier = Supplier.objects.filter(pk=supplier_id).first()
        if supplier is None:
            raise _invalid("Choose one of the listed suppliers.", "supplier")
        # The period is kept if the goods went back by the deadline and the return was recorded
        # by then: a typed dispatch date alone could be back-dated (root gate G06-14), and so
        # could a posting date within an open period, so "recorded" is the clinic-local date of
        # the instant it is posted (gate round 2, Z4).
        measured_on = max(dispatch_date, ctx.business_date)
        prepared = []
        for number, entry in enumerate(lines, start=1):
            field_name = f"line-{number}"
            layer = (
                StockLayer.objects.select_related("batch", "batch__item", "location", "created_by")
                .filter(pk=entry.layer_id)
                .first()
            )
            receipt_line = receipt_line_of(layer) if layer is not None else None
            if (
                layer is None
                or receipt_line is None
                or receipt_line.check_document.supplier_id != supplier.pk
                or not _standing(receipt_line.check_document.posted_document_id)
            ):
                raise _invalid(
                    "Choose stock received from this supplier on a standing receipt.", field_name
                )
            if dispatch_date < receipt_line.check_document.delivery_date:
                raise _invalid(
                    "Goods go back on or after the day they were delivered.", "dispatch_date"
                )
            item = layer.batch.item
            measured = Quantity.of(entry.quantity, item.base_unit).require_multiple_of(item.quantum)
            if measured.amount <= 0:
                raise _invalid("Enter the quantity sent back, in base units.", field_name)
            period = return_period(receipt_line)
            evidence = _clean(entry.evidence, 300, field_name)
            if period.within(measured_on) is not True and not evidence:
                raise _invalid(
                    "Outside a confirmed return period, or the policy is unknown: say what shows "
                    "the supplier takes it back.",
                    field_name,
                )
            prepared.append((number, layer, receipt_line, measured.amount, period, evidence))
        document = posting.open_document(
            SUPPLIER_RETURN,
            source_kind=SUPPLIER_RETURN.code,
            source_id=uuid.uuid4(),
            source_date=dispatch_date,
            posting_date=posting_date,
            reason=f"Return {cleaned} to {supplier.name}",
        )
        stock_ledger.lock_scopes(
            (layer.batch.item_id, layer.location_id) for _, layer, _, _, _, _ in prepared
        )
        for item_id in sorted({layer.batch.item_id for _, layer, _, _, _, _ in prepared}, key=str):
            # Goods sent back before the medicine's opening count were not on the counted
            # shelf: the opening already leaves them out (G10-20, D03-24).
            cutoffs.refuse_stock_before_opening(
                item_id, event_at=document.occurred_at,
                dates=[document.posting_date, dispatch_date], field="dispatch_date",
            )  # fmt: skip
        movements = stock_ledger.post_lines(
            posting,
            document,
            [
                stock_ledger.StockLine(
                    line_no=number, kind="return", batch=layer.batch, location=layer.location,
                    delta=-quantity, reason=reason,
                )
                for number, layer, _, quantity, _, _ in prepared
            ],
        )  # fmt: skip
        record = SupplierReturn.objects.create(
            document=document,
            supplier=supplier,
            dispatch_date=dispatch_date,
            reference=cleaned,
            reason=reason,
            note=remark,
        )
        unknown = 0
        for movement, (number, layer, receipt_line, quantity, period, evidence) in zip(
            movements, prepared, strict=True
        ):
            taken = list(LayerAllocation.objects.filter(movement=movement))
            if len(taken) != 1 or taken[0].layer_id != layer.pk:
                raise ClinicError(
                    ErrorCode.INVALID_VALUE,
                    "An earlier delivery of this batch is here; stock is taken from it first, so "
                    "this return cannot come out of the layer you chose. Nothing was posted.",
                    field_errors={f"line-{number}": ["Another delivery's stock comes first."]},
                    suggested_next_action="Return from the earliest delivery of this batch first.",
                )
            SupplierReturnLine.objects.create(
                supplier_return=record,
                line_no=number,
                movement=movement,
                layer=layer,
                receipt_line=receipt_line,
                quantity=quantity,
                delivery_date=period.delivery_date,
                policy=period.policy,
                deadline=period.deadline,
                within_period=period.within(measured_on),
                evidence=evidence,
            )
            receipt_doc = receipt_line.check_document.posted_document
            if receipt_doc is not None:
                posting.depends_on(document, receipt_doc, RETURNS_RECEIPT)
            unknown += 0 if period.known else 1
        posting.checkpoint("after_return_lines")
        return {
            "return": document.number,
            "lines": len(prepared),
            "policy_unknown_lines": unknown,
            "settlement": "pending",
            "financial_effect": "none",
        }

    return run_command(
        ctx,
        operation="purchasing.supplier_return.dispatch",
        key=key,
        payload=payload,
        capabilities=(DISPATCH,),
        classification="stock",
        body=body,
    )


def returned_quantity(receipt_line: DeliveryCheckLine) -> Decimal:
    """Quantity of ``receipt_line`` sent back on standing returns."""
    total = Decimal(0)
    for line in SupplierReturnLine.objects.filter(receipt_line=receipt_line).select_related(
        "supplier_return"
    ):
        if _standing(line.supplier_return.document_id):
            total += line.quantity
    return total
