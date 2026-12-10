"""S06 supplier statement and timeline: one view that explains a supplier's balance (UI-31).

Read-only. Totals come from the finance ledger's obligations, settlements and allocations,
and are reconciled with the supplier's lines on the two control accounts:

    gross payable = remaining due on standing invoices and payable openings
    advances      = unapplied payment remainders and opening advances
    credits       = unapplied supplier credits and opening credits
    net           = gross payable - advances - credits

    supplier payable control (credit - debit) = gross payable - credits
    supplier advance control (debit - credit) = advances

The timeline lists every event the supplier's balance and goods rest on, each labelled with
what it moved: goods received and returned (stock, no money), invoices, openings and credits
(payable, no cash), payments and refunds (cash), applications and return settlements (no new
money or stock), and reversals. Nothing is inferred: a return without a linked credit shows as
"settlement pending", and the return policy shows as unknown until one is confirmed.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Final

from django.db.models import Sum
from django.utils import timezone

from clinic.finance import supplier_money, supplier_returns
from clinic.finance.models import (
    CREDIT_BASES,
    OPENING_KINDS,
    Account,
    JournalLine,
    Payment,
    ReturnSettlementLink,
    SettlementApplication,
    SupplierCredit,
    SupplierInvoice,
    SupplierOpening,
    SupplierRefund,
)
from clinic.finance.reports import in_snapshot
from clinic.finance.suppliers import SUPPLIER, current_unit_cost, receipt_layer
from clinic.identity.permissions import Authority
from clinic.operations.models import PostedDocument
from clinic.purchasing import orders, returns
from clinic.purchasing.models import DeliveryCheck, Supplier, SupplierReturn, SupplierReturnLine

READ: Final = "supplier.read"


@dataclass(frozen=True, slots=True)
class Totals:
    gross_payable: int
    advances: int
    credits: int
    payable_control: int
    advance_control: int

    @property
    def net(self) -> int:
        return self.gross_payable - self.advances - self.credits

    @property
    def reconciled(self) -> bool:
        return (
            self.payable_control == self.gross_payable - self.credits
            and self.advance_control == self.advances
        )


@dataclass(frozen=True, slots=True)
class OpenItem:
    number: str
    label: str
    due_date: date | None
    amount_minor: int
    remaining_minor: int
    obligation_id: Any


@dataclass(frozen=True, slots=True)
class Unapplied:
    number: str
    kind: str
    amount_minor: int
    settlement_id: Any


@dataclass(frozen=True, slots=True)
class Event:
    """One line of the timeline. ``effect`` names what the event moved, in words."""

    on: date
    posted_at: datetime
    number: str
    kind: str
    label: str
    effect: str
    amount_minor: int | None = None
    quantity: str = ""
    reversed: bool = False


@dataclass(frozen=True, slots=True)
class PendingReturn:
    line: SupplierReturnLine
    pending: Decimal
    period_label: str


@dataclass(frozen=True, slots=True)
class Statement:
    supplier: Supplier
    totals: Totals
    open_items: list[OpenItem]
    unapplied: list[Unapplied]
    pending_returns: list[PendingReturn]
    timeline: list[Event]
    policy_label: str
    reported_notice: str = returns.REPORTED_PERIOD
    notes: list[str] = field(default_factory=list)


def _plain(value: Decimal) -> str:
    return "0" if value == 0 else f"{value.normalize():f}"


def _control(category: str, supplier: Supplier) -> int:
    rows = JournalLine.objects.filter(
        account__category=category, counterparty_kind=SUPPLIER, counterparty_id=supplier.pk
    ).aggregate(d=Sum("debit_minor"), c=Sum("credit_minor"))
    return int(rows["c"] or 0) - int(rows["d"] or 0)


def totals(supplier: Supplier) -> Totals:
    gross = sum(
        supplier_money.remaining_due(o) for o in supplier_money.payable_obligations(supplier)
    )
    advances = credits = 0
    for _, kind, free in supplier_money.unapplied_settlements(supplier):
        if kind == "advance":
            advances += free
        else:
            credits += free
    return Totals(
        gross_payable=gross,
        advances=advances,
        credits=credits,
        payable_control=_control("supplier_payable", supplier),
        advance_control=-_control("supplier_advance", supplier),
    )


def control_totals() -> tuple[int, int, int, int]:
    """(payable control, sum over suppliers of gross - credits, advance control, sum of
    advances) across every supplier: the supplier controls tie when the pairs are equal. Read
    in one snapshot, so a posting committed meanwhile is either in both sides or in neither
    (review R7)."""
    return in_snapshot(_control_totals)


def _control_totals() -> tuple[int, int, int, int]:
    payable = advance = expected_payable = expected_advance = 0
    for account in Account.objects.filter(category__in=("supplier_payable", "supplier_advance")):
        net = JournalLine.objects.filter(account=account).aggregate(
            d=Sum("debit_minor"), c=Sum("credit_minor")
        )
        balance = int(net["c"] or 0) - int(net["d"] or 0)
        if account.category == "supplier_payable":
            payable += balance
        else:
            advance -= balance
    for supplier in Supplier.objects.all():
        row = totals(supplier)
        expected_payable += row.gross_payable - row.credits
        expected_advance += row.advances
    return payable, expected_payable, advance, expected_advance


def _reversed_ids() -> set[Any]:
    return set(
        PostedDocument.objects.filter(reversal_of__isnull=False).values_list(
            "reversal_of_id", flat=True
        )
    )


def _documents(ids: Iterable[Any]) -> dict[Any, PostedDocument]:
    return {d.pk: d for d in PostedDocument.objects.filter(pk__in=list(ids))}


def policy_label(supplier: Supplier, on: date) -> str:
    policy = orders.current_policy(supplier, on)
    if policy is None or policy.status != "confirmed":
        return returns.POLICY_UNKNOWN
    terms = (
        f"{policy.duration_days} days from delivery (version {policy.version}, from "
        f"{policy.effective_from:%d %b %Y})"
    )
    if policy.eligible_items.strip():
        # The per-line rule applies no policy that lists items (review R8), so this label must
        # not read as a confirmed period for every item (root gate G06-12).
        return (
            f"Confirmed for listed items only: {terms}; items: {policy.eligible_items}. Which "
            "stock items these are is not recorded, so each returned line shows the policy as "
            "unknown for its item."
        )
    return f"Confirmed: {terms}"


def _timeline(supplier: Supplier) -> list[Event]:
    gone = _reversed_ids()
    events: list[Event] = []

    def add(doc: PostedDocument, kind: str, label: str, effect: str, **extra: Any) -> None:
        events.append(
            Event(
                on=doc.source_date or doc.posting_date,
                posted_at=doc.posted_at,
                number=doc.number,
                kind=kind,
                label=label,
                effect=effect,
                reversed=doc.pk in gone,
                **extra,
            )
        )

    checks = DeliveryCheck.objects.filter(supplier=supplier, status="posted").prefetch_related(
        "lines"
    )
    docs = _documents(c.posted_document_id for c in checks)
    for check in checks:
        accepted = sum((ln.accepted_base or Decimal(0) for ln in check.lines.all()), Decimal(0))
        rejected = sum((ln.rejected_base or Decimal(0) for ln in check.lines.all()), Decimal(0))
        add(
            docs[check.posted_document_id], "goods",
            f"Goods received ({check.delivery_reference})", "Stock in; no money",
            quantity=f"accepted {_plain(accepted)}, rejected {_plain(rejected)}",
        )  # fmt: skip
    invoices = SupplierInvoice.objects.filter(supplier=supplier, status="posted")
    docs = _documents(i.posted_document_id for i in invoices)
    for invoice in invoices:
        reviewed = " (variance reviewed)" if invoice.reviewed_by_id else ""
        add(
            docs[invoice.posted_document_id], "invoice",
            f"Invoice {invoice.reference}{reviewed}", "Payable up; no stock, no cash",
            amount_minor=invoice.stated_total_minor,
        )  # fmt: skip
    openings = SupplierOpening.objects.filter(supplier=supplier, status="posted")
    docs = _documents(o.posted_document_id for o in openings)
    for opening in openings:
        label = dict(OPENING_KINDS)[opening.kind]
        add(
            docs[opening.posted_document_id], "opening",
            f"{label.capitalize()} at {opening.cutoff_date:%d %b %Y} (PROPOSED evidence)",
            "Opening balance; no stock, no cash", amount_minor=opening.amount_minor,
        )  # fmt: skip
    payments = Payment.objects.filter(
        purpose="supplier", settlement__counterparty_kind=SUPPLIER,
        settlement__counterparty_id=supplier.pk,
    ).select_related("settlement", "cash_account__account")  # fmt: skip
    docs = _documents(p.document_id for p in payments)
    for payment in payments:
        free = supplier_money.unapplied(payment.settlement)
        advance = f"; {free} unapplied (advance)" if free else ""
        add(
            docs[payment.document_id], "payment",
            f"Payment from {payment.cash_account.account.name}{advance}",
            "Cash out; payable or advance", amount_minor=payment.amount_minor,
        )  # fmt: skip
    credits = SupplierCredit.objects.filter(supplier=supplier)
    docs = _documents(c.document_id for c in credits)
    for credit in credits:
        basis = dict(CREDIT_BASES)[credit.basis]
        add(
            docs[credit.document_id], "credit", f"Credit {credit.reference} ({basis})",
            "Payable down; no stock, no cash", amount_minor=credit.amount_minor,
        )  # fmt: skip
    applications = SettlementApplication.objects.filter(supplier=supplier)
    docs = _documents(a.document_id for a in applications)
    for application in applications:
        add(
            docs[application.document_id], "application",
            f"{application.kind.capitalize()} applied to invoices",
            "Allocations only" if application.kind == "credit" else "Advance to payable",
            amount_minor=application.amount_minor,
        )  # fmt: skip
    refunds = SupplierRefund.objects.filter(supplier=supplier)
    docs = _documents(r.document_id for r in refunds)
    for refund in refunds:
        add(
            docs[refund.document_id], "refund", f"Refund of {refund.kind}",
            "Cash in; no stock", amount_minor=refund.amount_minor,
        )  # fmt: skip
    sent = SupplierReturn.objects.filter(supplier=supplier).prefetch_related("lines")
    docs = _documents(r.document_id for r in sent)
    for supplier_return in sent:
        quantity = sum((ln.quantity for ln in supplier_return.lines.all()), Decimal(0))
        add(
            docs[supplier_return.document_id], "return",
            f"Return dispatched ({supplier_return.reference})",
            "Stock out; no money until a credit or refund is linked",
            quantity=_plain(quantity),
        )  # fmt: skip
    links = ReturnSettlementLink.objects.filter(
        return_line__supplier_return__supplier=supplier
    ).select_related("return_line__supplier_return")
    docs = _documents(link.document_id for link in links)
    for link in links:
        add(
            docs[link.document_id], "return_settlement",
            f"{link.kind.capitalize()} linked to return "
            f"{link.return_line.supplier_return.reference}",
            "Record only; no stock, no money", quantity=_plain(link.quantity),
        )  # fmt: skip
    numbers = {event.number for event in events}
    for reversal in PostedDocument.objects.filter(reversal_of__number__in=numbers).select_related(
        "reversal_of"
    ):
        original = reversal.reversal_of
        if original is not None:
            add(
                reversal, "reversal", f"Reversal of {original.number}",
                "Undoes that document's effects",
            )  # fmt: skip
    # Posting order; a credit and the return links it made share a document and keep the
    # order they were added in (the sort is stable).
    events.sort(key=lambda e: (e.posted_at, e.number))
    return events


def _value(line: SupplierReturnLine) -> int | None:
    layer = receipt_layer(line.receipt_line)
    cost = current_unit_cost(layer) if layer is not None else None
    if cost is None:
        return None
    return int((cost * line.quantity).quantize(Decimal(1)))


def statement(authority: Authority, supplier: Supplier) -> Statement:
    """The supplier's statement and timeline as of now (needs ``supplier.read``), read in one
    snapshot so its totals and the control accounts are measured at the same moment (review
    R7)."""
    authority.require(READ)
    return in_snapshot(lambda: _statement(authority, supplier))


def _statement(authority: Authority, supplier: Supplier) -> Statement:
    items = []
    for obligation in supplier_money.payable_obligations(supplier).select_related("document"):
        remaining = supplier_money.remaining_due(obligation)
        if remaining <= 0:
            continue
        invoice = SupplierInvoice.objects.filter(obligation=obligation).first()
        label = f"Invoice {invoice.reference}" if invoice is not None else "Opening payable"
        items.append(
            OpenItem(obligation.document.number, label, obligation.due_date,
                     obligation.amount_minor, remaining, obligation.pk)
        )  # fmt: skip
    unapplied = [
        Unapplied(PostedDocument.objects.get(pk=s.document_id).number, kind, free, s.pk)
        for s, kind, free in supplier_money.unapplied_settlements(supplier)
    ]
    pending = []
    for line in SupplierReturnLine.objects.filter(
        supplier_return__supplier=supplier
    ).select_related("supplier_return", "receipt_line__check_document", "policy"):
        left = supplier_returns.pending_quantity(line)
        if left > 0:
            label = (
                returns.POLICY_UNKNOWN
                if line.deadline is None
                else f"Deadline {line.deadline:%d %b %Y}"
            )
            pending.append(PendingReturn(line, left, label))
    notes = []
    if any(_value(p.line) is None for p in pending):
        notes.append("Some returned goods have no known cost; their value is not shown.")
    return Statement(
        supplier=supplier,
        totals=totals(supplier),
        open_items=items,
        unapplied=unapplied,
        pending_returns=pending,
        timeline=_timeline(supplier),
        policy_label=policy_label(supplier, timezone.localdate(authority.at)),
        notes=notes,
    )
