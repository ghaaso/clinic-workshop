"""Verify and post a saved delivery check: the second step of receiving (T22; Q-18 PROPOSED).

The verifier (``receipt.verify``), never the receiver who saved the check, posts it through the
S02 kernel as one receipt document (``RCV-``). In one transaction, in the kernel's lock order:

1. the delivery check (``operations.drafts``: still a draft, at the version the verifier saw,
   saved by its receiver), then the order lines it receives against, in id order, so the
   accepted quantity is compared with what is still open while no other receipt or
   disposition can change it;
2. the posted-document header (maker = the receiver, poster = the verifier; source = the
   delivery check, so a new key cannot post it twice);
3. the batches of the accepted lines, under the item locks taken in item order: an existing
   batch with the same lot and expiry is reused; otherwise a new one is recorded verified,
   unverified (no lot or no expiry) or quarantined (the same lot with another expiry), as S01
   registers batches;
4. through the stock ledger only, one receipt movement and one cost layer per line with
   accepted quantity (cost unknown: the invoice is matched later, S06), into the usable
   pharmacy location when the batch is verified and into HOLD otherwise.

Rejected quantity never reaches the ledger: it stays a record on the posted (now frozen)
delivery-check line with its reason and custody. A check whose every line was rejected posts a
receipt document with no movement. Nothing here writes finance: a receipt creates no payable,
cost or cash, and a payment noted by the receiver remains a payment draft.
"""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Any, Final

from clinic.catalogue.models import Item
from clinic.catalogue.services import freeze_item_units
from clinic.identity import services as identity
from clinic.inventory import ledger
from clinic.inventory.models import Batch, Location
from clinic.inventory.services import hold_location, pharmacy_location
from clinic.operations import cutoffs, drafts
from clinic.operations.kernel import (
    CommandContext,
    DocumentType,
    Outcome,
    Posting,
    register_document_type,
    run_command,
)
from clinic.purchasing import orders
from clinic.purchasing.models import (
    DeliveryCheck,
    DeliveryCheckLine,
    PurchaseOrder,
    PurchaseOrderLine,
)
from clinic.shared.errors import ClinicError, ErrorCode
from clinic.shared.text import normalize_text

VERIFY: Final = "receipt.verify"
OPERATION: Final = "receipt.verify_and_post"
SOURCE_KIND: Final = "purchasing.delivery_check"
RECEIPT = register_document_type(
    DocumentType("receipt", "RCV", "stock", "stock.reverse", label="Receipt")
)
SIX: Final = Decimal("0.000001")


def _text(quantity: Decimal) -> str:
    return str(quantity.quantize(SIX))


def _require_verifiable(ctx: CommandContext, check: DeliveryCheck) -> None:
    if check.submitted_at is None:
        raise ClinicError(
            ErrorCode.INVALID_VALUE,
            "This delivery check has not been saved for verification yet.",
            suggested_next_action="Ask the receiver to finish and save it.",
        )
    if check.created_by_id == ctx.actor.pk:
        raise ClinicError(
            ErrorCode.FORBIDDEN,
            "The person who received the delivery cannot verify it.",
            suggested_next_action="Ask another person who verifies receipts.",
        )


def _lock_order(check: DeliveryCheck) -> None:
    """The order the check receives against, locked FOR UPDATE; it must still be ordered.

    This row lock is what serializes receipts with each other and with dispositions and
    cancellation: every writer of an order's lines (``orders.set_disposition``,
    ``orders.cancel_order``, line edits) locks the order first. A check with no order links no
    order line (``receiving.add_line``), so it needs no lock here (S03 gate G03-02, D03-13)."""
    if check.purchase_order_id is None:
        return
    order = PurchaseOrder.objects.select_for_update().get(pk=check.purchase_order_id)
    if order.status != "ordered":
        raise ClinicError(
            ErrorCode.VERSION_CONFLICT,
            f"Order {order.number} is no longer open ({order.status}); nothing was posted.",
            suggested_next_action="Ask the receiver to abandon the check or record it without "
            "the order.",
        )


def _check_open_quantity(lines: list[DeliveryCheckLine]) -> dict[uuid.UUID, PurchaseOrderLine]:
    """Re-read the order lines after ``_lock_order`` and refuse what is no longer open."""
    ids = sorted({line.order_line_id for line in lines if line.order_line_id is not None}, key=str)
    locked = {
        row.pk: row for row in PurchaseOrderLine.objects.select_related("item").filter(pk__in=ids)
    }
    received = orders.received_by_line(ids)
    wanted: dict[uuid.UUID, Decimal] = {}
    for line in lines:
        if line.order_line_id is not None:
            wanted[line.order_line_id] = wanted.get(line.order_line_id, Decimal(0)) + (
                line.accepted_base or Decimal(0)
            )
    for line_id, accepted in wanted.items():
        order_line = locked[line_id]
        open_now = orders.open_quantity(order_line, received)
        if accepted > 0 and (
            order_line.disposition in {"carried_forward", "cancelled"} or accepted > open_now
        ):
            raise ClinicError(
                ErrorCode.VERSION_CONFLICT,
                f"Order line {order_line.line_no} now has only {_text(open_now)} "
                f"{order_line.item.base_unit} open; nothing was posted.",
                suggested_next_action="Ask the receiver to correct the check against the order.",
            )
    return locked


def _batch_for(line: DeliveryCheckLine, at: Any, actor: Any) -> Batch:
    """The batch for an accepted line (the item is already locked by the caller)."""
    key = normalize_text(line.lot)
    precision = line.expiry_precision
    if key:
        same = Batch.objects.filter(
            item_id=line.item_id,
            lot_key=key,
            expiry_date=line.expiry_date,
            expiry_precision=precision,
        ).first()
        if same is not None:
            return same
    status, note = "unverified", ""
    if key and line.expiry_date is not None:
        status = "verified"
        other = (
            Batch.objects.filter(item_id=line.item_id, lot_key=key)
            .exclude(expiry_date=line.expiry_date, expiry_precision=precision)
            .first()
        )
        if other is not None:
            status = "quarantined"
            note = f"Same lot recorded with a different expiry ({other.expiry_date or 'unknown'})."
    batch = Batch.objects.create(
        item_id=line.item_id,
        lot=line.lot,
        expiry_date=line.expiry_date,
        expiry_precision=precision,
        provenance_status=status,
        conflict_note=note,
    )
    identity.record_event(
        "inventory.batch.register",
        actor=actor,
        detail={"batch": str(batch.pk), "item": str(line.item_id), "status": status,
                "source": "receipt"},
        at=at,
    )  # fmt: skip
    return batch


def _locations() -> tuple[Location, Location]:
    usable = pharmacy_location()
    if usable is None:
        raise ClinicError(
            ErrorCode.INVALID_VALUE,
            "No usable pharmacy location is configured; nothing was posted.",
            suggested_next_action="Configure the pharmacy location in Settings first.",
        )
    return usable, hold_location()


def verify_and_post(
    ctx: CommandContext, *, key: object, check_id: uuid.UUID | str, version: int
) -> Outcome:
    """Post another person's saved delivery check once; replays return the first result."""
    check_uuid = uuid.UUID(str(check_id))

    def body(posting: Posting) -> dict[str, Any]:
        check = drafts.lock_draft(DeliveryCheck, check_uuid, version)
        _require_verifiable(ctx, check)
        lines = list(check.lines.select_related("item", "conversion").order_by("line_no"))
        if not lines or any(line.offered is None or not line.batch_entered for line in lines):
            raise ClinicError(ErrorCode.INVALID_VALUE, "This delivery check is incomplete.")
        _lock_order(check)
        _check_open_quantity(lines)
        document = posting.open_document(
            RECEIPT,
            source_kind=SOURCE_KIND,
            source_id=check.pk,
            occurred_at=check.submitted_at,
            source_date=check.delivery_date,
            created_by=check.created_by,
            reason=f"Delivery {check.delivery_reference} from {check.supplier.name}",
        )
        accepted = [line for line in lines if (line.accepted_base or 0) > 0]
        stock_lines: list[ledger.StockLine] = []
        if accepted:
            usable, hold = _locations()
            item_ids = sorted({line.item_id for line in accepted}, key=str)
            # FOR NO KEY UPDATE, not FOR UPDATE (kernel follow-up, G04-18): a writer that holds
            # one of these medicines' stock scopes checks its foreign keys to the item at commit
            # with FOR KEY SHARE, which FOR UPDATE blocks; this command then waits on that scope,
            # so a receipt and a reversal of the same medicine deadlocked. FOR NO KEY UPDATE
            # still serializes two receipts of the item (as freeze_conversion and S04's issue do).
            list(Item.objects.select_for_update(no_key=True).filter(pk__in=item_ids).order_by("id"))
            for line in accepted:
                batch = _batch_for(line, ctx.at, ctx.actor)
                freeze_item_units(line.item, at=ctx.at)
                stock_lines.append(
                    ledger.StockLine(
                        line_no=line.line_no,
                        kind="receipt",
                        batch=batch,
                        location=usable if batch.provenance_status == "verified" else hold,
                        delta=line.accepted_base,
                        unit_cost=None,
                        origin_date=check.delivery_date,
                        entered_quantity=line.accepted,
                        conversion=line.conversion,
                    )
                )
            posting.checkpoint("after_batches")
            # Stock tier first (the ledger's order), then the opening cutoff of each medicine:
            # a delivery before its opening count is on the counted shelf (G10-20, D03-24).
            ledger.lock_scopes((line.batch.item_id, line.location.pk) for line in stock_lines)
            for item_id in sorted({line.batch.item_id for line in stock_lines}, key=str):
                cutoffs.refuse_stock_before_opening(
                    item_id, event_at=document.occurred_at,
                    dates=[document.posting_date, check.delivery_date],
                    drafted_at=check.created_at, field="delivery_date",
                )  # fmt: skip
            ledger.post_lines(posting, document, stock_lines)
        check.verified_by = ctx.actor
        check.verified_at = ctx.at
        check.save(update_fields=["verified_by", "verified_at"])
        drafts.mark_posted(check, document, at=ctx.at)
        accepted_total = sum((line.accepted_base or Decimal(0) for line in lines), Decimal(0))
        rejected_total = sum((line.rejected_base or Decimal(0) for line in lines), Decimal(0))
        return {
            "delivery_check": check.number,
            "received_by": check.created_by.username,
            "verified_by": ctx.actor.username,
            "accepted_base_qty": _text(accepted_total),
            "rejected_base_qty": _text(rejected_total),
            "movements": len(stock_lines),
            "held_lines": sum(1 for s in stock_lines if s.location.kind == "hold"),
            "financial_effect": "none",
            "payment_draft_posted": False,
        }

    return run_command(
        ctx,
        operation=OPERATION,
        key=key,
        payload={"check_id": check_uuid, "version": version},
        capabilities=(VERIFY,),
        classification="stock",
        body=body,
    )
