"""S06 supplier commands: invoices matched to receipts, and the money settled against them.

Implementation plan S06; data model "Monetary engine"; S06 decision record (D06-xx). Every
posting runs through :func:`clinic.operations.kernel.run_command` and writes money only through
:mod:`clinic.finance.ledger` (and, for payments, S07's :func:`clinic.finance.cash.pay_out`); the
typed rows here say what a posted journal was for and never replace it. Journals:

==============================  ===============================  ===============================
Command                         Debit                            Credit
==============================  ===============================  ===============================
Supplier invoice                purchases control                supplier payable (obligation)
==============================  ===============================  ===============================

Matching is zero tolerance (S06 acceptance): an invoice's lines add up to the total printed on
it exactly, or it is not posted; a line without a receipt, a quantity beyond what is still
unbilled on the receipt line (a replacement linked to a return is not billable), a receipt
line billed at a total that differs from its quantity at the receipt line's reference cost, or
a receipt line with no reference cost yet (its first price: receipts carry no cost, root gate
round 2 Z1) is a variance, and a variance is posted only by a second person who holds
``invoice.post`` and confirms the variance they saw. There is no rounding adjustment: a
difference becomes an explicit charge line with its reason, or the invoice waits. Nothing
dated on or before a standing opening balance's cutoff is posted for that supplier: the
opening already contains it (root gate G06-01).

Locks, in the S02 global order (D02-08): the invoice draft; the supplier row (it serializes the
supplier's invoice postings, so two invoices cannot both bill the same unbilled quantity or
reuse one reference); the receipts it matches (FOR SHARE, so a receipt is not reversed while it
is being billed); then the document's period and number counter; the matched receipt layers
(FOR SHARE, the cost revision reads their quantities); then accounts and obligations.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Final

from django.db import connection, transaction
from django.db.models import Sum
from django.utils import timezone

from clinic.finance import ledger
from clinic.finance.cash import control_account
from clinic.finance.ledger import Entry
from clinic.finance.models import (
    CostRevision,
    InvoiceMatch,
    ReturnSettlementLink,
    SupplierInvoice,
    SupplierInvoiceLine,
    SupplierOpening,
)
from clinic.identity.models import User
from clinic.identity.permissions import Authority
from clinic.inventory.models import StockLayer
from clinic.operations import drafts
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
    DeliveryCheckLine,
    Supplier,
    SupplierReturnLine,
    reference_key,
)
from clinic.shared.errors import ClinicError, ErrorCode
from clinic.shared.money import Money
from clinic.shared.quantity import Quantity

SUPPLIER_INVOICE: Final = register_document_type(
    DocumentType(
        "finance.supplier_invoice", "SIV", "finance", "invoice.post", label="Supplier invoice"
    )
)
INVOICE_POST: Final = "invoice.post"
SUPPLIER: Final = "supplier"
SIX: Final = Decimal("0.000001")
REFERENCE_LIMIT: Final = 64
MATCHES_RECEIPT: Final = "matches_receipt"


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


def _actor(authority: Authority) -> User:
    if authority.user is None or not authority.authenticated:
        raise ClinicError(ErrorCode.AUTH_EXPIRED, "Sign in again to continue.")
    return authority.user


def _plain(value: Decimal) -> str:
    return "0" if value == 0 else f"{value.normalize():f}"


def reversed_ids() -> Any:
    """Ids of documents that have been reversed (a subquery)."""
    return PostedDocument.objects.filter(reversal_of__isnull=False).values("reversal_of_id")


def live(rows: Any) -> Any:
    """Rows whose own document has not been reversed."""
    return rows.exclude(document_id__in=reversed_ids())


def supplier_named(supplier_id: uuid.UUID | str) -> Supplier:
    supplier = Supplier.objects.filter(pk=supplier_id).first()
    if supplier is None:
        raise _invalid("Choose one of the listed suppliers.", "supplier")
    return supplier


def opening_covering(supplier: Supplier, dated: date) -> PostedDocument | None:
    """The standing posted opening of ``supplier`` whose cutoff is on or after ``dated``: it
    already contains whatever happened by then (call under the supplier's row lock)."""
    found = (
        SupplierOpening.objects.filter(supplier=supplier, status="posted", cutoff_date__gte=dated)
        .exclude(posted_document_id__in=reversed_ids())
        .select_related("posted_document")
        .order_by("cutoff_date")
        .first()
    )
    return found.posted_document if found is not None else None


def refuse_before_opening(supplier: Supplier, dated: date, field_name: str) -> None:
    """An invoice, credit, payment or refund dated on or before a standing opening's cutoff
    would count twice: the opening balance already contains it (root gate G06-01)."""
    opening = opening_covering(supplier, dated)
    if opening is not None:
        raise ClinicError(
            ErrorCode.INVALID_VALUE,
            f"{supplier.name}'s opening balance {opening.number} already contains everything "
            f"dated on or before its cutoff {opening.source_date}; nothing was posted.",
            field_errors={field_name: ["On or before the opening balance's cutoff."]},
            suggested_next_action=(
                "Date it after the cutoff if it happened after, or leave it out: the opening "
                "balance already counts it."
            ),
        )


# --- receipts that can be billed --------------------------------------------------------------


def billed_quantity(receipt_line: DeliveryCheckLine) -> Decimal:
    """Quantity of ``receipt_line`` matched by invoices that stand (not reversed)."""
    total = live(InvoiceMatch.objects.filter(receipt_line=receipt_line)).aggregate(
        q=Sum("quantity")
    )["q"]
    return Decimal(total or 0)


def replaced_quantity(receipt_line: DeliveryCheckLine) -> Decimal:
    """Quantity of ``receipt_line`` that standing links count as replacement goods: the
    supplier sent it in place of goods returned, so it is not billable (root gate G06-03)."""
    total = live(ReturnSettlementLink.objects.filter(replacement_line=receipt_line)).aggregate(
        q=Sum("quantity")
    )["q"]
    return Decimal(total or 0)


def unbilled_quantity(receipt_line: DeliveryCheckLine) -> Decimal:
    """Accepted quantity neither billed nor counted as a replacement (negative after a
    reviewed over-billing)."""
    return (
        (receipt_line.accepted_base or Decimal(0))
        - billed_quantity(receipt_line)
        - replaced_quantity(receipt_line)
    )


def unit_value(
    receipt_line: DeliveryCheckLine, *, excluding: PostedDocument | None = None
) -> Decimal | None:
    """Minor units per base unit of ``receipt_line``: the price the standing invoices billed
    for it (amount / quantity, six decimals), else its layer's cost, else ``None`` (unknown,
    never zero). An invoice's price is compared with it (G06-04), and a credit or refund link
    counts returned units at it (G06-02)."""
    matches = live(InvoiceMatch.objects.filter(receipt_line=receipt_line))
    if excluding is not None:
        matches = matches.exclude(document=excluding)
    totals = matches.aggregate(q=Sum("quantity"), a=Sum("amount_minor"))
    quantity = Decimal(totals["q"] or 0)
    if quantity > 0:
        return (Decimal(int(totals["a"] or 0)) / quantity).quantize(SIX, rounding=ROUND_HALF_UP)
    layer = receipt_layer(receipt_line)
    return layer.unit_cost if layer is not None else None


def value_of(quantity: Decimal, unit: Decimal) -> int:
    """``quantity`` base units at ``unit`` minor units each, rounded once to a minor unit."""
    return int((quantity * unit).quantize(Decimal(1), rounding=ROUND_HALF_UP))


def _receipt_lines(supplier: Supplier) -> Any:
    return (
        DeliveryCheckLine.objects.filter(
            check_document__supplier=supplier, check_document__status="posted"
        )
        .exclude(check_document__posted_document_id__in=reversed_ids())
        .select_related("item", "check_document", "check_document__posted_document")
        .order_by("check_document__delivery_date", "check_document__number", "line_no")
    )


def billable_lines(supplier: Supplier) -> list[tuple[DeliveryCheckLine, Decimal]]:
    """Posted receipt lines of the supplier with accepted quantity still unbilled."""
    rows = []
    for line in _receipt_lines(supplier).filter(accepted_base__gt=0):
        open_quantity = unbilled_quantity(line)
        if open_quantity > 0:
            rows.append((line, open_quantity))
    return rows


def _receipt_line(supplier: Supplier, receipt_line_id: uuid.UUID | str) -> DeliveryCheckLine:
    line: DeliveryCheckLine | None = _receipt_lines(supplier).filter(pk=receipt_line_id).first()
    if line is None:
        raise _invalid(
            "Choose a line of a posted receipt from this supplier.",
            "receipt_line",
            "Only goods received from this supplier and still standing can be matched.",
        )
    return line


# --- references -------------------------------------------------------------------------------


def _reference(text: str) -> tuple[str, str]:
    cleaned = _clean(text, REFERENCE_LIMIT, "reference")
    key = reference_key(cleaned) if cleaned else ""
    if not key:
        raise _invalid("Enter the supplier's invoice reference (letters or digits).", "reference")
    return cleaned, key


def posted_reference(
    supplier: Supplier, key: str, *, exclude: uuid.UUID | None = None
) -> PostedDocument | None:
    """The standing posted invoice, or detailed opening payable (D06-08), of ``supplier`` with
    this reference key, if any: one supplier reference is owed once."""
    rows = SupplierInvoice.objects.filter(supplier=supplier, reference_key=key, status="posted")
    rows = rows.exclude(posted_document_id__in=reversed_ids())
    if exclude is not None:
        rows = rows.exclude(pk=exclude)
    found = rows.select_related("posted_document").first()
    if found is not None:
        return found.posted_document
    item = (
        SupplierOpening.objects.filter(
            supplier=supplier, reference_key=key, status="posted", kind="payable",
            basis="detailed",
        )
        .exclude(posted_document_id__in=reversed_ids())
        .select_related("posted_document")
        .first()
    )  # fmt: skip
    return item.posted_document if item is not None else None


def duplicate_warning(invoice: SupplierInvoice) -> str:
    """The UI-33 duplicate-reference warning: another posted invoice or open draft of the same
    supplier with the same reference (a draft may duplicate; posting refuses a posted one)."""
    posted = posted_reference(invoice.supplier, invoice.reference_key, exclude=invoice.pk)
    if posted is not None:
        return (
            f"This supplier's reference {invoice.reference} is already posted as "
            f"{posted.number}; this invoice cannot be posted under it."
        )
    other = (
        SupplierInvoice.objects.filter(
            supplier=invoice.supplier, reference_key=invoice.reference_key, status="draft"
        )
        .exclude(pk=invoice.pk)
        .exists()
    )
    if other:
        return (
            f"Another draft invoice uses the reference {invoice.reference}; check before posting."
        )
    return ""


# --- the draft --------------------------------------------------------------------------------


def _money(amount: object, field_name: str = "amount") -> Money:
    if not isinstance(amount, Money):
        raise _invalid("Enter an amount.", field_name)
    if amount.minor <= 0:
        raise _invalid("Enter an amount above zero.", field_name)
    ledger.require_ledger_money(amount, ledger.ledger_currency())
    return amount


def _own_draft(authority: Authority, invoice_id: uuid.UUID | str, version: int) -> SupplierInvoice:
    authority.require(INVOICE_POST)
    invoice = drafts.lock_draft(SupplierInvoice, invoice_id, version)
    if invoice.created_by_id != _actor(authority).pk:
        raise ClinicError(
            ErrorCode.FORBIDDEN,
            "Only the person who entered this invoice changes it.",
            suggested_next_action="Ask them, or review its variance when it is ready to post.",
        )
    return invoice


def start_invoice(
    authority: Authority,
    *,
    supplier: Supplier,
    reference: str,
    invoice_date: date,
    stated_total: Money,
    due_date: date | None = None,
) -> SupplierInvoice:
    """Step 1 (UI-33): a draft with the supplier's reference, dates and printed total."""
    authority.require(INVOICE_POST)
    cleaned, key = _reference(reference)
    total = _money(stated_total, "stated_total")
    if invoice_date > timezone.localdate(authority.at):
        raise _invalid("The invoice date cannot be in the future.", "invoice_date")
    if due_date is not None and due_date < invoice_date:
        raise _invalid("The due date is not before the invoice date.", "due_date")
    return SupplierInvoice.objects.create(
        supplier=supplier,
        reference=cleaned,
        reference_key=key,
        invoice_date=invoice_date,
        due_date=due_date,
        stated_total_minor=total.minor,
        currency_code=total.currency.code,
        created_by=_actor(authority),
        created_at=authority.at,
        updated_at=authority.at,
    )


def edit_identity(
    authority: Authority,
    invoice_id: uuid.UUID | str,
    version: int,
    *,
    reference: str,
    invoice_date: date,
    stated_total: Money,
    due_date: date | None = None,
) -> SupplierInvoice:
    """Correct step 1 of the maker's own draft."""
    with transaction.atomic():
        invoice = _own_draft(authority, invoice_id, version)
        cleaned, key = _reference(reference)
        total = _money(stated_total, "stated_total")
        if invoice_date > timezone.localdate(authority.at):
            raise _invalid("The invoice date cannot be in the future.", "invoice_date")
        if due_date is not None and due_date < invoice_date:
            raise _invalid("The due date is not before the invoice date.", "due_date")
        invoice.reference, invoice.reference_key = cleaned, key
        invoice.invoice_date, invoice.due_date = invoice_date, due_date
        invoice.stated_total_minor = total.minor
        drafts.save_edit(
            invoice,
            at=authority.at,
            fields=["reference", "reference_key", "invoice_date", "due_date", "stated_total_minor"],
        )
        return invoice


def add_line(
    authority: Authority,
    invoice_id: uuid.UUID | str,
    version: int,
    *,
    amount: Money,
    receipt_line_id: uuid.UUID | str | None = None,
    quantity: object = None,
    description: str = "",
) -> SupplierInvoiceLine:
    """Step 2 (UI-34): an amount line matched to a receipt line (quantity in base units), or a
    charge without a receipt line (description; a variance reviewed at posting)."""
    with transaction.atomic():
        invoice = _own_draft(authority, invoice_id, version)
        money = _money(amount)
        number = (invoice.lines.order_by("-line_no").values_list("line_no", flat=True).first()
                  or 0) + 1  # fmt: skip
        if receipt_line_id:
            receipt_line = _receipt_line(invoice.supplier, receipt_line_id)
            item = receipt_line.item
            billed = Quantity.of(quantity, item.base_unit).require_multiple_of(item.quantum)
            if billed.amount <= 0:
                raise _invalid("Enter the quantity billed, in base units.", "quantity")
            line = SupplierInvoiceLine.objects.create(
                invoice=invoice,
                line_no=number,
                kind="receipt",
                receipt_line=receipt_line,
                quantity=billed.amount,
                amount_minor=money.minor,
                description=_clean(description, 120, "description"),
            )
        else:
            text = _clean(description, 120, "description")
            if not text:
                raise _invalid(
                    "Describe a charge that matches no receipt (for example a delivery fee).",
                    "description",
                )
            if quantity not in (None, ""):
                raise _invalid("A charge without a receipt line has no quantity.", "quantity")
            line = SupplierInvoiceLine.objects.create(
                invoice=invoice, line_no=number, kind="charge", amount_minor=money.minor,
                description=text,
            )  # fmt: skip
        drafts.save_edit(invoice, at=authority.at, fields=[])
        return line


def remove_line(
    authority: Authority, invoice_id: uuid.UUID | str, version: int, *, line_id: uuid.UUID | str
) -> None:
    with transaction.atomic():
        invoice = _own_draft(authority, invoice_id, version)
        deleted, _ = SupplierInvoiceLine.objects.filter(invoice=invoice, pk=line_id).delete()
        if not deleted:
            raise _invalid("That line is not on this invoice.", "line")
        drafts.save_edit(invoice, at=authority.at, fields=[])


def set_mismatch_reason(
    authority: Authority, invoice_id: uuid.UUID | str, version: int, *, reason: str
) -> SupplierInvoice:
    with transaction.atomic():
        invoice = _own_draft(authority, invoice_id, version)
        invoice.mismatch_reason = _clean(reason, 300, "mismatch_reason")
        drafts.save_edit(invoice, at=authority.at, fields=["mismatch_reason"])
        return invoice


def abandon_invoice(
    authority: Authority, invoice_id: uuid.UUID | str, version: int, *, reason: str
) -> None:
    with transaction.atomic():
        invoice = _own_draft(authority, invoice_id, version)
        drafts.abandon(invoice, at=authority.at, reason=reason)


# --- variance ---------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class LineCheck:
    line: SupplierInvoiceLine
    unbilled_before: Decimal = Decimal(0)
    over_quantity: Decimal = Decimal(0)
    reference: Decimal | None = None
    price_difference: int = 0


FIRST_PRICE_REASON: Final = (
    "First price for this delivery: no expected cost is recorded, so a second person accepted "
    "the price."
)


@dataclass(frozen=True, slots=True)
class PriceCheck:
    """One receipt line's lines on an invoice against its reference cost (G06-04, Z1, Z2).

    The total billed for the receipt line is compared with its quantity at the reference, so
    rounding each line on its own cannot hide a difference; a line that differs on its own is
    reviewed too. With no reference the price is the delivery's first, and is reviewed.
    """

    line_nos: tuple[int, ...]
    reference: Decimal | None
    difference: int = 0
    line_differs: bool = False

    @property
    def needs_review(self) -> bool:
        return self.reference is None or self.difference != 0 or self.line_differs

    @property
    def seen(self) -> str:
        lines = "+".join(str(number) for number in self.line_nos)
        return f"{lines}:" + ("first" if self.reference is None else f"{self.difference:+d}")


@dataclass(frozen=True, slots=True)
class Variance:
    """How an invoice compares with its receipts right now (zero tolerance)."""

    stated_total: int
    lines_total: int
    charge_total: int
    over_quantity: Decimal
    lines: tuple[LineCheck, ...] = field(default_factory=tuple)
    prices: tuple[PriceCheck, ...] = field(default_factory=tuple)

    @property
    def price_lines(self) -> int:
        """Receipt lines whose price is reviewed: a difference, or a first price."""
        return sum(1 for check in self.prices if check.needs_review)

    @property
    def first_prices(self) -> tuple[PriceCheck, ...]:
        return tuple(check for check in self.prices if check.reference is None)

    @property
    def first_price_only(self) -> bool:
        """The only variance is first prices: the reason is then :data:`FIRST_PRICE_REASON`."""
        return (
            self.charge_total == 0
            and self.over_quantity <= 0
            and all(c.reference is None for c in self.prices if c.needs_review)
            and bool(self.first_prices)
        )

    @property
    def difference(self) -> int:
        """Printed total less the lines: anything but zero blocks posting."""
        return self.stated_total - self.lines_total

    @property
    def needs_review(self) -> bool:
        return self.charge_total > 0 or self.over_quantity > 0 or self.price_lines > 0

    @property
    def token(self) -> str:
        """What the reviewer saw; posting compares it so a variance cannot change unseen."""
        seen = f"charges={self.charge_total};over={_plain(self.over_quantity)}"
        if self.price_lines:
            seen += ";price=" + ",".join(check.seen for check in self.prices if check.needs_review)
        return seen


def variance(invoice: SupplierInvoice) -> Variance:
    """The draft's lines against the receipts as they stand (read again under the supplier lock
    when posting)."""
    lines = list(
        invoice.lines.select_related("receipt_line", "receipt_line__item").order_by("line_no")
    )
    checks: list[LineCheck] = []
    groups: dict[uuid.UUID, list[LineCheck]] = {}
    taken: dict[uuid.UUID, Decimal] = {}
    charges = 0
    over_total = Decimal(0)
    for line in lines:
        if line.kind == "charge":
            charges += line.amount_minor
            checks.append(LineCheck(line))
            continue
        receipt_line, quantity = line.receipt_line, line.quantity
        if receipt_line is None or quantity is None:
            raise RuntimeError("A receipt line carries its receipt line and quantity.")
        before = unbilled_quantity(receipt_line) - taken.get(receipt_line.pk, Decimal(0))
        over = max(Decimal(0), quantity - max(Decimal(0), before))
        taken[receipt_line.pk] = taken.get(receipt_line.pk, Decimal(0)) + quantity
        over_total += over
        # The reference is the receipt line's cost as the other standing invoices give it; the
        # first invoice on a receipt without a cost has none (receipts carry no price yet).
        reference = unit_value(receipt_line)
        difference = 0 if reference is None else line.amount_minor - value_of(quantity, reference)
        check = LineCheck(line, before, over, reference, difference)
        checks.append(check)
        groups.setdefault(receipt_line.pk, []).append(check)
    prices = []
    for group in groups.values():
        reference = group[0].reference
        total = sum(c.line.amount_minor for c in group)
        quantity = sum((c.line.quantity or Decimal(0) for c in group), Decimal(0))
        prices.append(
            PriceCheck(
                line_nos=tuple(c.line.line_no for c in group),
                reference=reference,
                difference=0 if reference is None else total - value_of(quantity, reference),
                line_differs=any(c.price_difference for c in group),
            )
        )
    return Variance(
        stated_total=invoice.stated_total_minor,
        lines_total=sum(line.amount_minor for line in lines),
        charge_total=charges,
        over_quantity=over_total,
        lines=tuple(checks),
        prices=tuple(prices),
    )


# --- cost revisions ---------------------------------------------------------------------------


def receipt_layer(receipt_line: DeliveryCheckLine) -> StockLayer | None:
    """The cost layer the receipt line's accepted quantity created (none if all rejected)."""
    document_id = receipt_line.check_document.posted_document_id
    return StockLayer.objects.filter(
        created_by__document_id=document_id,
        created_by__line_no=receipt_line.line_no,
        created_by__kind="receipt",
    ).first()


def current_unit_cost(
    layer: StockLayer, *, excluding: PostedDocument | None = None
) -> Decimal | None:
    """The layer's estimate from the invoice matches that stand (amount / quantity), else its
    own cost (``None``: unknown, never zero). Measured from the matches, not from the newest
    revision, so reversing an invoice gives back the estimate of the invoices that remain
    (review R6); the revisions stay as history."""
    matches = live(InvoiceMatch.objects.filter(layer=layer))
    if excluding is not None:
        matches = matches.exclude(document=excluding)
    totals = matches.aggregate(q=Sum("quantity"), a=Sum("amount_minor"))
    quantity = Decimal(totals["q"] or 0)
    if quantity > 0:
        return (Decimal(int(totals["a"] or 0)) / quantity).quantize(SIX, rounding=ROUND_HALF_UP)
    return layer.unit_cost


# Each share-locked table and the order its rows are locked in: documents by id; layers in the
# FIFO order the stock ledger locks them in (D02-08: "layers FIFO"), so an invoice reading two
# layers never waits on them in the opposite order to an issue consuming both (review R9).
_SHARE_LOCKABLE: Final = {
    "clinic_operations_posteddocument": "id",
    "clinic_inventory_stocklayer": "origin_sequence, id",
}


def lock_for_share(table: str, ids: Sequence[uuid.UUID]) -> None:
    """Rows read by this command and changed by no other while it runs (FOR SHARE)."""
    order = _SHARE_LOCKABLE.get(table)
    if order is None:
        raise RuntimeError(f"{table} is not share-locked here.")
    if not ids:
        return
    with connection.cursor() as cursor:
        cursor.execute(
            f"SELECT id FROM {table} WHERE id = ANY(%s::uuid[]) ORDER BY {order} FOR SHARE",  # noqa: S608
            [sorted(str(pk) for pk in ids)],
        )


def layer_family(layer: StockLayer) -> list[StockLayer]:
    """``layer`` and every layer transferred out of it, at any depth (a transfer makes a child
    layer at the target that keeps the parent's cost)."""
    family, frontier = [layer], [layer.pk]
    while frontier:
        children = list(StockLayer.objects.filter(parent_id__in=frontier).order_by("id"))
        family += children
        frontier = [child.pk for child in children]
    return family


def returned_from(layers: Sequence[StockLayer]) -> Decimal:
    """Quantity taken out of ``layers`` by standing supplier returns."""
    total = (
        SupplierReturnLine.objects.filter(layer__in=layers)
        .exclude(supplier_return__document_id__in=reversed_ids())
        .aggregate(q=Sum("quantity"))["q"]
    )
    return Decimal(total or 0)


def _revise_costs(
    posting: Posting, document: PostedDocument, layers: Sequence[StockLayer], reason: str
) -> list[CostRevision]:
    revisions = []
    for layer in layers:
        layer.refresh_from_db(fields=["remaining"])
        matches = live(InvoiceMatch.objects.filter(layer=layer))
        totals = matches.aggregate(q=Sum("quantity"), a=Sum("amount_minor"))
        quantity, amount = Decimal(totals["q"] or 0), int(totals["a"] or 0)
        if quantity <= 0:
            continue
        new = (Decimal(amount) / quantity).quantize(SIX, rounding=ROUND_HALF_UP)
        previous = current_unit_cost(layer, excluding=document)
        if previous is not None and previous == new:
            continue
        # Units transferred to another location are still held, in child layers, and units
        # sent back to the supplier left without being consumed (G06-04; gate round 2, Z5).
        family = layer_family(layer)
        remaining = sum((member.remaining for member in family), Decimal(0))
        consumed = layer.original - remaining - returned_from(family)
        deltas: dict[str, Decimal | None] = {"remaining": None, "consumed": None}
        if previous is not None:
            step = new - previous
            deltas = {
                "remaining": (step * remaining).quantize(SIX, rounding=ROUND_HALF_UP),
                "consumed": (step * consumed).quantize(SIX, rounding=ROUND_HALF_UP),
            }
        revisions.append(
            CostRevision.objects.create(
                document=document,
                layer=layer,
                previous_unit_cost_minor=previous,
                unit_cost_minor=new,
                matched_quantity=quantity,
                matched_amount_minor=amount,
                remaining_at=remaining,
                consumed_at=consumed,
                remaining_delta_minor=deltas["remaining"],
                consumed_delta_minor=deltas["consumed"],
                reason=reason[:120],
            )
        )
    posting.checkpoint("after_cost_revisions")
    return revisions


# --- posting ----------------------------------------------------------------------------------


def _refuse_variance(found: Variance, invoice: SupplierInvoice, ctx: CommandContext,
                     seen: str | None) -> None:  # fmt: skip
    if found.difference:
        raise ClinicError(
            ErrorCode.INVALID_VALUE,
            f"The lines add up to {found.lines_total} minor units but the invoice says "
            f"{found.stated_total}; nothing was posted.",
            field_errors={"lines": ["The lines must add up to the invoice total exactly."]},
            suggested_next_action=(
                "Correct the lines, or add the difference as a charge line with its reason; "
                "there is no rounding tolerance."
            ),
        )
    if not found.needs_review:
        return
    if not invoice.mismatch_reason and not found.first_price_only:
        raise _invalid(
            "This invoice differs from its receipts: give the mismatch reason first.",
            "mismatch_reason",
        )
    if invoice.created_by_id == ctx.actor.pk:
        raise ClinicError(
            ErrorCode.FORBIDDEN,
            "An invoice with a variance is posted by a second person who reviews it.",
            suggested_next_action="Ask another person who posts supplier invoices.",
        )
    if seen != found.token:
        raise ClinicError(
            ErrorCode.VERSION_CONFLICT,
            "The variance changed since you reviewed it; nothing was posted.",
            suggested_next_action="Reload the invoice and review the variance again.",
        )


def post_invoice(
    ctx: CommandContext,
    *,
    key: object,
    invoice_id: uuid.UUID | str,
    version: int,
    variance_seen: str | None = None,
    posting_date: date | None = None,
) -> Outcome:
    """Post a supplier invoice once: one obligation, its journal, its receipt matches and the
    cost revisions they imply. An exact match may be posted by its maker; a variance needs a
    second person confirming ``variance_seen`` (``Variance.token``)."""
    invoice_uuid = uuid.UUID(str(invoice_id))
    payload = {
        "invoice": invoice_uuid,
        "version": version,
        "variance_seen": variance_seen or "",
        "posting_date": posting_date,
    }

    def body(posting: Posting) -> Mapping[str, Any]:
        invoice = drafts.lock_draft(SupplierInvoice, invoice_uuid, version)
        supplier = Supplier.objects.select_for_update(no_key=True).get(pk=invoice.supplier_id)
        refuse_before_opening(supplier, invoice.invoice_date, "invoice_date")
        lines = list(
            invoice.lines.select_related(
                "receipt_line", "receipt_line__item", "receipt_line__check_document"
            ).order_by("line_no")
        )
        if not lines:
            raise _invalid("Add the invoice's lines first.", "lines")
        receipt_docs = sorted(
            {line.receipt_line.check_document.posted_document_id
             for line in lines
             if line.receipt_line is not None
             and line.receipt_line.check_document.posted_document_id is not None},
            key=str,
        )  # fmt: skip
        lock_for_share("clinic_operations_posteddocument", receipt_docs)
        if PostedDocument.objects.filter(reversal_of_id__in=receipt_docs).exists():
            raise _invalid(
                "A receipt on this invoice was reversed; remove its lines first.", "lines"
            )
        found = variance(invoice)
        _refuse_variance(found, invoice, ctx, variance_seen)
        taken = posted_reference(supplier, invoice.reference_key, exclude=invoice.pk)
        if taken is not None:
            raise ClinicError(
                ErrorCode.INVALID_VALUE,
                f"This supplier's reference is already posted as {taken.number}.",
                field_errors={"reference": ["Already posted."]},
                suggested_next_action="Open the posted invoice instead of posting it twice.",
            )
        document = posting.open_document(
            SUPPLIER_INVOICE,
            source_kind=SUPPLIER_INVOICE.code,
            source_id=invoice.pk,
            source_date=invoice.invoice_date,
            posting_date=posting_date,
            created_by=invoice.created_by,
            reason=f"Invoice {invoice.reference} from {supplier.name}",
        )
        layers: dict[uuid.UUID, StockLayer] = {}
        for check in found.lines:
            if check.line.receipt_line is not None:
                layer = receipt_layer(check.line.receipt_line)
                if layer is not None:
                    layers[layer.pk] = layer
        lock_for_share("clinic_inventory_stocklayer", list(layers))
        amount = Money(invoice.stated_total_minor, ledger.ledger_currency())
        payable = control_account("supplier_payable")
        purchases = control_account("purchases_control")
        obligation = ledger.recognize_obligation(
            posting,
            document,
            kind="supplier_invoice",
            counterparty_kind=SUPPLIER,
            counterparty_id=supplier.pk,
            amount=amount,
            due_date=invoice.due_date,
        )
        ledger.post_journal(
            posting,
            document,
            purpose="supplier_invoice",
            entries=[
                Entry(purchases, debit=amount, counterparty_kind=SUPPLIER,
                      counterparty_id=supplier.pk),
                Entry(payable, credit=amount, obligation=obligation, counterparty_kind=SUPPLIER,
                      counterparty_id=supplier.pk),
            ],
        )  # fmt: skip
        invoice.obligation = obligation
        update = ["obligation"]
        if found.needs_review:
            invoice.reviewed_by = ctx.actor
            invoice.reviewed_at = ctx.at
            update += ["reviewed_by", "reviewed_at"]
            if not invoice.mismatch_reason:
                invoice.mismatch_reason = FIRST_PRICE_REASON
                update.append("mismatch_reason")
        invoice.save(update_fields=update)
        touched: list[StockLayer] = []
        for check in found.lines:
            receipt_line = check.line.receipt_line
            if receipt_line is None or check.line.quantity is None:
                continue
            layer = receipt_layer(receipt_line)
            InvoiceMatch.objects.create(
                document=document,
                invoice_line=check.line,
                receipt_line=receipt_line,
                layer=layer,
                quantity=check.line.quantity,
                amount_minor=check.line.amount_minor,
                currency_code=amount.currency.code,
                unbilled_before=check.unbilled_before,
                over_quantity=check.over_quantity,
                reference_unit_cost=check.reference,
                price_difference_minor=check.price_difference,
            )
            receipt_doc = receipt_line.check_document.posted_document
            if receipt_doc is None:
                raise RuntimeError("A matched receipt line has no posted receipt.")
            posting.depends_on(document, receipt_doc, MATCHES_RECEIPT)
            if layer is not None and all(layer.pk != t.pk for t in touched):
                touched.append(layer)
        posting.checkpoint("after_matches")
        revisions = _revise_costs(
            posting, document, sorted(touched, key=lambda t: str(t.pk)),
            f"Invoice {invoice.reference}",
        )  # fmt: skip
        drafts.mark_posted(invoice, document, at=ctx.at)
        return {
            "invoice": document.number,
            "amount_minor": str(amount.minor),
            "variance_reviewed": found.needs_review,
            "cost_revisions": len(revisions),
            "stock_effect": "none",
        }

    return run_command(
        ctx,
        operation="finance.supplier_invoice.post",
        key=key,
        payload=payload,
        capabilities=(INVOICE_POST,),
        classification="finance",
        body=body,
    )
