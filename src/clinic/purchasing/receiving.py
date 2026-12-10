"""The delivery check: the receiver's saved draft of a delivery (S03 two-step receiving, T22).

The receiver (``receipt.create``) records the delivery in four steps that each save the draft,
so the work can be resumed: (1) supplier, actual delivery date and the supplier's delivery
reference; (2) per line the item and pack, then offered, accepted and rejected quantities with
a rejection reason; (3) batch and expiry at the precision printed, and where rejected goods
are; (4) invoice reference and file (both may be pending) and a payment noted as a draft.
"Save delivery check" submits it; it then awaits verification by someone else
(``clinic.purchasing.posting``). Until it is posted nothing here is stock, cost, payable or
cash: a saved check is a draft (Q-18 PROPOSED answer).

Only the receiver who started a check edits it, so the maker recorded on the posted receipt is
the one person who entered it and can never be its verifier. Every edit locks the draft and
compares the version the person saw (``operations.drafts``).
"""

from __future__ import annotations

import uuid
from datetime import date
from decimal import Decimal
from typing import IO, Final

from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone

from clinic.catalogue.models import Item, UnitConversion
from clinic.documents import services as documents
from clinic.identity.permissions import Authority
from clinic.operations import drafts
from clinic.purchasing import orders, units
from clinic.purchasing.models import (
    CUSTODY_NAMES,
    REJECTION_REASON_NAMES,
    DeliveryCheck,
    DeliveryCheckLine,
    PurchaseOrder,
    PurchaseOrderLine,
    Supplier,
    reference_key,
)
from clinic.purchasing.orders import actor
from clinic.shared.errors import ClinicError, ErrorCode
from clinic.shared.quantity import exact_decimal

RECEIVE: Final = "receipt.create"
INVOICE_PURPOSE: Final = "supplier_invoice"
MAX_MINOR: Final = 10**15  # far above any delivery; keeps the amount inside BigIntegerField


def _invalid(message: str, **field_errors: str) -> ClinicError:
    return ClinicError(
        ErrorCode.INVALID_VALUE,
        message,
        field_errors={k: [v] for k, v in field_errors.items()} or None,
    )


def _clean(text: str, limit: int, field: str) -> str:
    cleaned = " ".join(text.split())
    if len(cleaned) > limit:
        raise _invalid(f"At most {limit} characters.", **{field: f"At most {limit} characters."})
    return cleaned


# --- reading ----------------------------------------------------------------------------------


def awaiting_verification() -> list[DeliveryCheck]:
    """Saved delivery checks not yet posted: goods may be on the shelf but are not on-hand."""
    return list(
        DeliveryCheck.objects.filter(status="draft", submitted_at__isnull=False)
        .select_related("supplier", "created_by")
        .order_by("submitted_at", "number")
    )


# --- editing ----------------------------------------------------------------------------------


def _own_draft(authority: Authority, check_id: uuid.UUID | str, version: int) -> DeliveryCheck:
    authority.require(RECEIVE)
    check = drafts.lock_draft(DeliveryCheck, check_id, version)
    if check.created_by_id != actor(authority).pk:
        raise ClinicError(
            ErrorCode.FORBIDDEN,
            "Only the person who started this delivery check edits it.",
            suggested_next_action="Ask them to finish it, or abandon it and start a new one.",
        )
    return check


def _check_delivery(
    authority: Authority, supplier: Supplier, delivery_date: date, order: PurchaseOrder | None
) -> None:
    if not supplier.is_active:
        raise _invalid("That supplier is not active.", supplier="Choose an active supplier.")
    if delivery_date > authority_date(authority):
        raise _invalid(
            "The delivery date cannot be in the future.", delivery_date="Use the actual date."
        )
    if order is not None:
        if order.supplier_id != supplier.pk:
            raise _invalid("That order is for another supplier.", purchase_order="Wrong order.")
        if order.status != "ordered":
            raise _invalid(
                "Only an order sent to the supplier can be received against.",
                purchase_order="Choose an ordered request, or none.",
            )


def authority_date(authority: Authority) -> date:
    return timezone.localdate(authority.at)


def _invoice_of_another(
    supplier: Supplier, key: str, *, excluding: DeliveryCheck | None = None
) -> DeliveryCheck | None:
    """A check of this supplier (not abandoned, not ``excluding``) whose invoice reference has
    this key."""
    others = (
        DeliveryCheck.objects.filter(supplier=supplier)
        .exclude(status="abandoned")
        .exclude(invoice_reference="")
        .order_by("number")
    )
    if excluding is not None:
        others = others.exclude(pk=excluding.pk)
    return next((c for c in others if reference_key(c.invoice_reference) == key), None)


def _require_delivery_reference(
    reference: str, supplier: Supplier, *, excluding: DeliveryCheck | None = None
) -> None:
    """A delivery reference with a letter or digit that is not another check's invoice
    reference of the same supplier (D03-21; steps 1 and 1 again)."""
    if not reference_key(reference):
        raise _invalid(
            "Give the supplier's delivery reference (delivery note or invoice number), so the "
            "same delivery cannot be received twice.",
            delivery_reference="Required.",
        )
    other = _invoice_of_another(supplier, reference_key(reference), excluding=excluding)
    if other is not None:
        raise _invalid(
            f"This reference is the invoice reference of {other.number} from this supplier; the "
            "same delivery is received once.",
            delivery_reference=f"Already the invoice reference of {other.number}.",
        )


def _duplicate(supplier: Supplier, reference: str) -> ClinicError:
    earlier = (
        DeliveryCheck.objects.filter(
            supplier=supplier, delivery_reference_key=reference_key(reference)
        )
        .exclude(status="abandoned")
        .first()
    )
    where = f" as {earlier.number}" if earlier is not None else ""
    return _invalid(
        f"This supplier delivery was already recorded{where}; the same delivery is received once.",
        delivery_reference="Already recorded for this supplier.",
    )


def start(
    authority: Authority,
    *,
    supplier: Supplier,
    delivery_date: date,
    delivery_reference: str,
    purchase_order: PurchaseOrder | None = None,
) -> DeliveryCheck:
    """Step 1: start a delivery check (a draft) for one supplier delivery."""
    authority.require(RECEIVE)
    reference = _clean(delivery_reference, 64, "delivery_reference")
    _check_delivery(authority, supplier, delivery_date, purchase_order)
    _require_delivery_reference(reference, supplier)
    try:
        with transaction.atomic():
            return DeliveryCheck.objects.create(
                number=orders.next_number("DC"),
                supplier=supplier,
                purchase_order=purchase_order,
                delivery_date=delivery_date,
                delivery_reference=reference,
                created_by=actor(authority),
                created_at=authority.at,
                updated_at=authority.at,
            )
    except IntegrityError:
        raise _duplicate(supplier, reference) from None


def update_delivery(
    authority: Authority,
    check_id: uuid.UUID | str,
    version: int,
    *,
    delivery_date: date,
    delivery_reference: str,
) -> DeliveryCheck:
    """Step 1 again: correct the delivery date or reference of one's own draft."""
    reference = _clean(delivery_reference, 64, "delivery_reference")
    try:
        with transaction.atomic():
            check = _own_draft(authority, check_id, version)
            _check_delivery(authority, check.supplier, delivery_date, check.purchase_order)
            _require_delivery_reference(reference, check.supplier, excluding=check)
            check.delivery_date = delivery_date
            check.delivery_reference = reference
            drafts.save_edit(check, at=authority.at, fields=["delivery_date", "delivery_reference"])
            return check
    except IntegrityError:
        check = DeliveryCheck.objects.get(pk=check_id)
        raise _duplicate(check.supplier, reference) from None


def add_line(
    authority: Authority,
    check_id: uuid.UUID | str,
    version: int,
    *,
    item: Item,
    conversion: UnitConversion | None,
    order_line: PurchaseOrderLine | None = None,
) -> DeliveryCheckLine:
    """Step 2, first part: which item arrived and in which pack (no pack is forced)."""
    with transaction.atomic():
        check = _own_draft(authority, check_id, version)
        if conversion is not None and conversion.item_id != item.pk:
            raise _invalid("That pack belongs to another item.", conversion="Choose its pack.")
        if order_line is not None and (
            check.purchase_order_id is None
            or order_line.order_id != check.purchase_order_id
            or order_line.item_id != item.pk
        ):
            raise _invalid(
                "That order line is not this item on this delivery's order.",
                order_line="Choose a line of the order, or none.",
            )
        number = check.lines.order_by("-line_no").values_list("line_no", flat=True).first()
        line = DeliveryCheckLine.objects.create(
            check_document=check,
            line_no=(number or 0) + 1,
            item=item,
            conversion=conversion,
            unit_label=conversion.unit_label if conversion else item.base_unit,
            ratio_numerator=conversion.numerator if conversion else 1,
            ratio_denominator=conversion.denominator if conversion else 1,
            order_line=order_line,
        )
        drafts.save_edit(check, at=authority.at, fields=[])
    return line


def _line(check: DeliveryCheck, line_id: uuid.UUID | str) -> DeliveryCheckLine:
    line = (
        check.lines.select_for_update(of=("self",))
        .select_related("item", "conversion", "order_line")
        .filter(pk=line_id)
        .first()
    )
    if line is None:
        raise _invalid("That line is not on this delivery check.")
    return line


def set_quantities(
    authority: Authority,
    check_id: uuid.UUID | str,
    version: int,
    *,
    line_id: uuid.UUID | str,
    offered: object,
    accepted: object,
    rejected: object,
    rejected_reason: str = "",
    rejected_note: str = "",
) -> DeliveryCheckLine:
    """Step 2, second part: offered = accepted + rejected in the line's pack (RECEIPT_SPLIT
    otherwise), converted to exact base units; a rejection needs a reason."""
    with transaction.atomic():
        check = _own_draft(authority, check_id, version)
        line = _line(check, line_id)
        item, pack = line.item, line.conversion
        got_offered = units.convert(item, pack, offered, field="offered")
        got_accepted = units.convert(item, pack, accepted, field="accepted", allow_zero=True)
        got_rejected = units.convert(item, pack, rejected, field="rejected", allow_zero=True)
        if got_accepted.entered + got_rejected.entered != got_offered.entered:
            raise ClinicError(
                ErrorCode.RECEIPT_SPLIT,
                "Accepted plus rejected must equal delivered.",
                field_errors={
                    "accepted": ["Accepted plus rejected must equal offered."],
                    "rejected": ["Accepted plus rejected must equal offered."],
                },
                suggested_next_action="Correct the quantities; nothing was saved.",
            )
        reason = rejected_reason if got_rejected.entered > 0 else ""
        if got_rejected.entered > 0 and reason not in REJECTION_REASON_NAMES:
            raise _invalid("Choose why goods were rejected.", rejected_reason="Required.")
        if line.order_line is not None:
            _require_within_open(line.order_line, got_accepted.base)
        line.offered, line.accepted, line.rejected = (
            got_offered.entered,
            got_accepted.entered,
            got_rejected.entered,
        )
        line.offered_base, line.accepted_base, line.rejected_base = (
            got_offered.base,
            got_accepted.base,
            got_rejected.base,
        )
        line.rejected_reason = reason
        line.rejected_note = _clean(rejected_note, 200, "rejected_note") if reason else ""
        if got_rejected.entered == 0:
            line.rejected_custody = ""
        elif not line.rejected_custody:
            line.batch_entered = False  # where the rejected goods are is asked at step 3
        line.save()
        drafts.save_edit(check, at=authority.at, fields=[])
    return line


def _require_within_open(order_line: PurchaseOrderLine, accepted_base: Decimal) -> None:
    received = orders.received_by_line([order_line.pk])
    open_now = orders.open_quantity(order_line, received)
    if accepted_base == 0:
        return
    if order_line.disposition in {"carried_forward", "cancelled"} or accepted_base > open_now:
        raise _invalid(
            "More is accepted than this order line still has open; record the extra on a line "
            "without an order line.",
            accepted=f"At most {units.show(open_now, order_line.item.base_unit)} on this line.",
        )


def set_batch(
    authority: Authority,
    check_id: uuid.UUID | str,
    version: int,
    *,
    line_id: uuid.UUID | str,
    lot: str,
    expiry_date: date | None,
    expiry_precision: str,
    rejected_custody: str = "",
) -> DeliveryCheckLine:
    """Step 3: the batch code and the expiry at the precision printed (a month-only expiry is
    stored as the first of that month; unknown has no date), and where rejected goods are.
    A missing batch or expiry is allowed: the stock is then held until verified (S01)."""
    if expiry_precision not in {"day", "month", "unknown"}:
        raise _invalid("Choose day, month or unknown.", expiry_precision="Required.")
    if expiry_precision == "unknown":
        expiry_date = None
    elif expiry_date is None:
        raise _invalid("Enter the expiry printed on the pack.", expiry_date="Required.")
    elif expiry_precision == "month":
        expiry_date = expiry_date.replace(day=1)
    with transaction.atomic():
        check = _own_draft(authority, check_id, version)
        line = _line(check, line_id)
        if line.offered is None:
            raise _invalid("Enter the quantities of this line first.")
        if (line.rejected or 0) > 0 and rejected_custody not in CUSTODY_NAMES:
            raise _invalid("Say where the rejected goods are.", rejected_custody="Required.")
        line.lot = _clean(lot, 64, "lot")
        line.expiry_date = expiry_date
        line.expiry_precision = expiry_precision
        line.rejected_custody = rejected_custody if (line.rejected or 0) > 0 else ""
        line.batch_entered = True
        line.save()
        drafts.save_edit(check, at=authority.at, fields=[])
    return line


def remove_line(
    authority: Authority, check_id: uuid.UUID | str, version: int, *, line_id: uuid.UUID | str
) -> None:
    with transaction.atomic():
        check = _own_draft(authority, check_id, version)
        _line(check, line_id).delete()
        drafts.save_edit(check, at=authority.at, fields=[])


def _minor_units(text: str) -> int:
    amount = exact_decimal(text, what="Amount")
    minor = amount.scaleb(settings.CLINIC_CURRENCY.exponent)
    if minor != minor.to_integral_value() or minor <= 0 or minor >= MAX_MINOR:
        raise _invalid(
            f"Enter an amount above zero with at most {settings.CLINIC_CURRENCY.exponent} "
            "decimals.",
            payment_noted="Not a valid amount.",
        )
    return int(minor)


def set_invoice_and_payment(
    authority: Authority,
    check_id: uuid.UUID | str,
    version: int,
    *,
    invoice_reference: str = "",
    upload: IO[bytes] | None = None,
    upload_name: str = "",
    payment_noted: str = "",
    payment_note: str = "",
) -> DeliveryCheck:
    """Step 4 fields: the invoice reference and file may stay pending; a payment noted here is
    a payment draft only (amount and note), which nothing posts."""
    authority.require(RECEIVE)
    reference = _clean(invoice_reference, 64, "invoice_reference")
    if reference and not reference_key(reference):
        raise _invalid(
            "An invoice reference needs a letter or digit.", invoice_reference="Invalid."
        )
    note = _clean(payment_note, 200, "payment_note")
    minor = _minor_units(payment_noted) if payment_noted.strip() else None
    if minor is None and note:
        raise _invalid("A payment note needs the amount noted.", payment_noted="Required.")
    staged = None
    if upload is not None:
        with transaction.atomic():  # refuse before writing any file
            if _own_draft(authority, check_id, version).invoice_attachment_id is not None:
                raise _invalid(
                    "An invoice file is already attached; it is kept as recorded.",
                    invoice_attachment="Already attached.",
                )
        staged = documents.stage_upload(
            upload,
            source_name=upload_name,
            purpose=INVOICE_PURPOSE,
            uploaded_by=actor(authority),
            at=authority.at,
        )
    with transaction.atomic():
        check = _own_draft(authority, check_id, version)
        if reference:
            key = reference_key(reference)
            same = DeliveryCheck.objects.filter(
                supplier_id=check.supplier_id, delivery_reference_key=key
            )
            other = same.exclude(status="abandoned").exclude(pk=check.pk).order_by("number").first()
            if other is not None:
                raise _invalid(
                    f"This invoice reference is the delivery reference of {other.number} from "
                    "this supplier; the same delivery is received once.",
                    invoice_reference=f"Already the delivery reference of {other.number}.",
                )
        fields = ["invoice_reference", "payment_noted_minor", "payment_currency", "payment_note"]
        if staged is not None:
            if check.invoice_attachment_id is not None:
                raise _invalid(
                    "An invoice file is already attached; it is kept as recorded.",
                    invoice_attachment="Already attached.",
                )
            documents.attach(
                staged.pk, by=actor(authority), at=authority.at, purpose=INVOICE_PURPOSE
            )
            check.invoice_attachment = staged
            fields.append("invoice_attachment")
        check.invoice_reference = reference
        check.payment_noted_minor = minor
        check.payment_currency = settings.CLINIC_CURRENCY.code if minor is not None else ""
        check.payment_note = note if minor is not None else ""
        drafts.save_edit(check, at=authority.at, fields=fields)
    return check


def incomplete_lines(check: DeliveryCheck) -> list[str]:
    """Why a check cannot be submitted yet, line by line (empty: it can)."""
    problems: list[str] = []
    lines = list(check.lines.order_by("line_no"))
    if not lines:
        problems.append("Add at least one line.")
    for line in lines:
        if line.offered is None:
            problems.append(f"Line {line.line_no}: enter the quantities.")
        elif not line.batch_entered:
            problems.append(f"Line {line.line_no}: enter the batch and expiry.")
    return problems


def submit(authority: Authority, check_id: uuid.UUID | str, version: int) -> DeliveryCheck:
    """Save delivery check: it now awaits verification. Still a draft, still no stock."""
    with transaction.atomic():
        check = _own_draft(authority, check_id, version)
        problems = incomplete_lines(check)
        if problems:
            raise _invalid(" ".join(problems))
        check.submitted_at = authority.at
        drafts.save_edit(check, at=authority.at, fields=["submitted_at"])
    return check


def abandon(
    authority: Authority, check_id: uuid.UUID | str, version: int, *, reason: str
) -> DeliveryCheck:
    """Abandon one's own unposted check (kept with its reason; its reference is free again)."""
    with transaction.atomic():
        check = _own_draft(authority, check_id, version)
        drafts.abandon(check, at=authority.at, reason=reason)
    return check
