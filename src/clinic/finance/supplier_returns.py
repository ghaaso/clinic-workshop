"""S06 return settlement: linking what a supplier gave to the goods sent back (D06-14).

A physical return (:mod:`clinic.purchasing.returns`) and its settlement are separate: the
credit, the refund and the replacement receipt each post their own money or stock, and a
:class:`ReturnSettlementLink` only says which returned quantity they settle. So a link never
adds stock, cash or a payable, and nothing is inferred: until linked, a returned quantity is
"settlement pending". A credit may be linked when it is recognized (in the same document) or
later; refunds and replacements are linked later, each by its own document.

A credit or refund link also counts part of that credit's or refund's value, and settles at
most the returned units that value covers at the receipt line's unit value (what its standing
invoices billed per unit, else its cost): a delivery with neither has no value to count units
at, so its returns are linked to money only after it is invoiced (root gate G06-02). The parts
counted against one credit, together with those counted against the refunds paid out of it,
never exceed what the supplier credited; a refund's own parts never exceed the refund. A
replacement counts only accepted quantity of the later delivery that is not billed, and once
counted that quantity is not billable either (root gate G06-03). Whether the supplier meant a
value for those goods is the clinic's judgment (Q-07).

Locks: the supplier row (it serializes the supplier's links, so two links cannot both use the
last pending quantity of a return line, of a replacement delivery or of a credit's value), then
the document, then FOR SHARE the return's document and the document that settles it, before
either is checked as standing: a reversal locks the document it reverses FOR UPDATE, so a link
and the reversal of what it rests on never both commit (review R1).
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from decimal import Decimal
from typing import Any, Final

from clinic.finance import ledger
from clinic.finance.models import (
    SETTLEMENT_LINK_KINDS,
    ReturnSettlementLink,
    SupplierCredit,
    SupplierRefund,
)
from clinic.finance.suppliers import lock_for_share, unbilled_quantity, unit_value, value_of
from clinic.operations.kernel import (
    CommandContext,
    DocumentType,
    Outcome,
    Posting,
    register_document_type,
    run_command,
)
from clinic.operations.models import PostedDocument
from clinic.purchasing.models import DeliveryCheckLine, Supplier, SupplierReturnLine
from clinic.shared.errors import ClinicError, ErrorCode
from clinic.shared.money import Money
from clinic.shared.quantity import Quantity

RETURN_SETTLEMENT: Final = register_document_type(
    DocumentType(
        "finance.return_settlement", "RSL", "finance", "credit.post", label="Return settlement"
    )
)
# Who links what: the capability of the document being linked (replacement goods use the
# interim stock.adjust guard of the PROPOSED return.dispatch).
LINK_CAPABILITY: Final = {
    "credit": "credit.post",
    "refund": "money.receive",
    "replacement": "stock.adjust",
}
SETTLES_RETURN: Final = "settles_return"


def _invalid(message: str, field_name: str | None = None, next_action: str = "") -> ClinicError:
    return ClinicError(
        ErrorCode.INVALID_VALUE,
        message,
        field_errors={field_name: [message]} if field_name else None,
        suggested_next_action=next_action,
    )


def _standing(document_id: uuid.UUID | None) -> bool:
    return not PostedDocument.objects.filter(reversal_of_id=document_id).exists()


def _live(rows: Any) -> Any:
    return rows.exclude(
        document_id__in=PostedDocument.objects.filter(reversal_of__isnull=False).values(
            "reversal_of_id"
        )
    )


def linked_quantity(return_line: SupplierReturnLine, kind: str | None = None) -> Decimal:
    rows = _live(ReturnSettlementLink.objects.filter(return_line=return_line))
    if kind is not None:
        rows = rows.filter(kind=kind)
    return sum((row.quantity for row in rows), Decimal(0))


def pending_quantity(return_line: SupplierReturnLine) -> Decimal:
    """Returned quantity no credit, refund or replacement has been linked to yet (zero once
    the return itself is reversed)."""
    if not _standing(return_line.supplier_return.document_id):
        return Decimal(0)
    return return_line.quantity - linked_quantity(return_line)


def value_linked(*, credit: SupplierCredit | None = None,
                 refund: SupplierRefund | None = None) -> int:  # fmt: skip
    """Minor units of ``credit`` (or ``refund``) that standing return links already count."""
    rows = _live(ReturnSettlementLink.objects.filter(credit=credit, refund=refund))
    return sum(int(row.amount_minor or 0) for row in rows)


def pooled_value(settlement_id: uuid.UUID) -> int:
    """Minor units that standing return links count against one settlement: the links of the
    credit that opened it and of every refund paid out of it (root gate G06-02)."""
    rows = _live(
        ReturnSettlementLink.objects.filter(credit__settlement_id=settlement_id)
        | ReturnSettlementLink.objects.filter(refund__settlement_id=settlement_id)
    )
    return sum(int(row.amount_minor or 0) for row in rows)


def _quantity(return_line: SupplierReturnLine, value: object) -> Decimal:
    item = return_line.receipt_line.item
    quantity = Quantity.of(value, item.base_unit).require_multiple_of(item.quantum).amount
    if quantity <= 0:
        raise _invalid("Enter the quantity settled, in base units.", "quantity")
    return quantity


def return_line_named(return_line_id: uuid.UUID | str) -> SupplierReturnLine:
    found: SupplierReturnLine | None = (
        SupplierReturnLine.objects.select_related(
            "supplier_return", "supplier_return__supplier", "receipt_line", "receipt_line__item"
        )
        .filter(pk=return_line_id)
        .first()
    )
    if found is None:
        raise _invalid("Choose one of the returned lines.", "return_line")
    return found


def _over_value(kind: str) -> ClinicError:
    return ClinicError(
        ErrorCode.INVALID_VALUE,
        f"More than this {kind} has left to count against returns; nothing was linked.",
        field_errors={"amount": ["More than is left."]},
        suggested_next_action=f"Count a smaller part of the {kind}, or link another one.",
    )


def _refuse_uncovered(return_line: SupplierReturnLine, quantity: Decimal, minor: int) -> None:
    """A credit or refund part settles at most the returned units it covers at the receipt
    line's unit value (root gate G06-02)."""
    unit = unit_value(return_line.receipt_line)
    if unit is None:
        raise _invalid(
            "This delivery has no invoice or cost yet, so what a returned unit is worth is "
            "unknown; nothing was linked.",
            "amount",
            "Link the credit or refund after the delivery's invoice is posted.",
        )
    if value_of(quantity, unit) > minor:
        raise ClinicError(
            ErrorCode.INVALID_VALUE,
            f"{quantity.normalize():f} returned units are worth {value_of(quantity, unit)} minor "
            f"units at this delivery's unit value; {minor} does not cover them. Nothing was "
            "linked.",
            field_errors={"amount": ["Covers fewer units."]},
            suggested_next_action="Link fewer units, or count a larger part of the credit.",
        )


def add_link(
    posting: Posting,
    document: PostedDocument,
    return_line: SupplierReturnLine,
    *,
    kind: str,
    quantity: object,
    credit: SupplierCredit | None = None,
    refund: SupplierRefund | None = None,
    replacement_line: DeliveryCheckLine | None = None,
    value: Money | None = None,
    note: str = "",
) -> ReturnSettlementLink:
    """Link part of ``return_line`` to what settles it, under ``document`` (call with the
    supplier row locked). A credit or refund link counts ``value`` of it. Refuses more than is
    pending, more units than the value covers, more value than the credit or refund (with the
    refunds drawn from that credit) has left, another supplier's documents, and a replacement
    that is not unbilled quantity of another delivery of the same item on or after the
    dispatch."""
    posting.require_own(document)
    supplier_id = return_line.supplier_return.supplier_id
    amount = _quantity(return_line, quantity)
    settling = (
        credit.document_id if kind == "credit" and credit is not None
        else refund.document_id if kind == "refund" and refund is not None
        else replacement_line.check_document.posted_document_id
        if kind == "replacement" and replacement_line is not None
        else None
    )  # fmt: skip
    lock_for_share(
        PostedDocument._meta.db_table,
        [d for d in (return_line.supplier_return.document_id, settling) if d is not None],
    )
    minor: int | None = None
    if kind in {"credit", "refund"}:
        if value is None:
            raise _invalid("Say how much of the credit or refund this returned line accounts for.",
                           "amount")  # fmt: skip
        minor = ledger.require_ledger_money(value, ledger.ledger_currency())
        if minor <= 0:
            raise _invalid("Enter a positive amount.", "amount")
    elif value is not None:
        raise _invalid("A replacement is goods, not money: leave the amount empty.", "amount")
    if not _standing(return_line.supplier_return.document_id):
        raise _invalid("That return was reversed.", "return_line")
    if amount > pending_quantity(return_line):
        raise ClinicError(
            ErrorCode.INVALID_VALUE,
            "More than is still pending for this returned line; nothing was linked.",
            field_errors={"quantity": [f"Pending: {pending_quantity(return_line)}."]},
            suggested_next_action="Refresh the return; it may already be settled.",
        )
    target: PostedDocument | None
    if kind == "credit" and credit is not None:
        if credit.supplier_id != supplier_id or not _standing(credit.document_id):
            raise _invalid("Choose a standing credit of this supplier.", "credit")
        if (minor or 0) > credit.amount_minor - pooled_value(credit.settlement_id):
            raise _over_value("credit")
        target = PostedDocument.objects.get(pk=credit.document_id)
    elif kind == "refund" and refund is not None:
        if refund.supplier_id != supplier_id or not _standing(refund.document_id):
            raise _invalid("Choose a standing refund from this supplier.", "refund")
        if (minor or 0) > refund.amount_minor - value_linked(refund=refund):
            raise _over_value("refund")
        source = SupplierCredit.objects.filter(settlement_id=refund.settlement_id).first()
        if source is not None and (minor or 0) > (
            source.amount_minor - pooled_value(refund.settlement_id)
        ):
            raise _over_value("refund's credit")
        target = PostedDocument.objects.get(pk=refund.document_id)
    elif kind == "replacement" and replacement_line is not None:
        check = replacement_line.check_document
        dispatched = return_line.supplier_return.dispatch_date
        if (
            check.status != "posted"
            or replacement_line.pk == return_line.receipt_line_id
            or check.pk == return_line.receipt_line.check_document_id
            or check.supplier_id != supplier_id
            or replacement_line.item_id != return_line.receipt_line.item_id
            or check.delivery_date < dispatched
            or check.posted_document_id is None
            or not _standing(check.posted_document_id)
        ):
            raise _invalid(
                "Choose another, later standing delivery of the same item from this supplier.",
                "replacement_line",
            )
        if amount > unbilled_quantity(replacement_line):
            raise _invalid(
                "That delivery does not have this much unbilled to count: billed goods are "
                "bought, not replaced.",
                "quantity",
            )
        target = check.posted_document
    else:
        raise _invalid("Choose what settles the return.", "kind")
    if minor is not None:
        _refuse_uncovered(return_line, amount, minor)
    link = ReturnSettlementLink.objects.create(
        document=document,
        return_line=return_line,
        kind=kind,
        quantity=amount,
        credit=credit,
        refund=refund,
        replacement_line=replacement_line,
        note=" ".join(note.split())[:300],
        amount_minor=minor,
        currency_code=ledger.ledger_currency().code if minor is not None else "",
    )
    posting.depends_on(
        document,
        PostedDocument.objects.get(pk=return_line.supplier_return.document_id),
        SETTLES_RETURN,
    )
    if target is not None:
        posting.depends_on(document, target, SETTLES_RETURN)
    return link


def link_settlement(
    ctx: CommandContext,
    *,
    key: object,
    return_line_id: uuid.UUID | str,
    kind: str,
    quantity: object,
    credit_id: uuid.UUID | str | None = None,
    refund_id: uuid.UUID | str | None = None,
    replacement_line_id: uuid.UUID | str | None = None,
    amount: Money | None = None,
    note: str = "",
) -> Outcome:
    """Record that a credit, refund or replacement settles part of a returned line; a credit
    or refund link says how much of it (``amount``) the line accounts for."""
    if kind not in {name for name, _ in SETTLEMENT_LINK_KINDS}:
        raise _invalid("Choose a credit, a refund or a replacement.", "kind")
    line = return_line_named(return_line_id)
    payload = {
        "return_line": line.pk,
        "kind": kind,
        "quantity": str(quantity),
        "credit": uuid.UUID(str(credit_id)) if credit_id else None,
        "refund": uuid.UUID(str(refund_id)) if refund_id else None,
        "replacement_line": uuid.UUID(str(replacement_line_id)) if replacement_line_id else None,
        "amount": amount,
        "note": " ".join(note.split())[:300],
    }

    def body(posting: Posting) -> Mapping[str, Any]:
        Supplier.objects.select_for_update(no_key=True).get(pk=line.supplier_return.supplier_id)
        locked = return_line_named(line.pk)
        credit = SupplierCredit.objects.filter(pk=credit_id).first() if credit_id else None
        refund = SupplierRefund.objects.filter(pk=refund_id).first() if refund_id else None
        replacement = (
            DeliveryCheckLine.objects.select_related("check_document")
            .filter(pk=replacement_line_id)
            .first()
            if replacement_line_id
            else None
        )
        document = posting.open_document(
            RETURN_SETTLEMENT,
            source_kind=RETURN_SETTLEMENT.code,
            source_id=uuid.uuid4(),
            source_date=ctx.business_date,
            reason=f"{kind.capitalize()} for return {locked.supplier_return.reference}",
        )
        link = add_link(
            posting, document, locked, kind=kind, quantity=quantity, credit=credit,
            refund=refund, replacement_line=replacement, value=amount, note=note,
        )  # fmt: skip
        posting.checkpoint("after_return_link")
        return {
            "link": document.number,
            "kind": kind,
            "quantity": f"{link.quantity.normalize():f}",
            "pending": f"{pending_quantity(locked).normalize():f}",
            "stock_effect": "none",
            "cash_effect": "none",
        }

    return run_command(
        ctx,
        operation="finance.return_settlement.link",
        key=key,
        payload=payload,
        capabilities=(LINK_CAPABILITY[kind],),
        classification="finance",
        body=body,
    )
