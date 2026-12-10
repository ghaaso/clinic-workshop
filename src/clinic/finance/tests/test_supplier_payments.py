"""S06 supplier payments, advances, later applications and refunds (T08, T09, T13).

Payments go through S07's ``cash.pay_out``. Expected values are worked by hand from the
synthetic inputs (LCU/2); every supplier, reference and amount is synthetic.
"""

from __future__ import annotations

import uuid
from datetime import date
from typing import Any

import pytest
from django.db import DatabaseError, transaction

from clinic.finance import cash, reports, supplier_money, suppliers
from clinic.finance.models import (
    Journal,
    JournalLine,
    Obligation,
    Payment,
    SettlementApplication,
    SupplierInvoice,
    SupplierRefund,
)
from clinic.finance.supplier_testing import SupplierWorld
from clinic.identity.models import User
from clinic.identity.permissions import Authority
from clinic.operations import reversal
from clinic.operations.kernel import Outcome
from clinic.operations.models import PostedDocument
from clinic.operations.testing import lcu
from clinic.shared.errors import ClinicError, ErrorCode

pytestmark = pytest.mark.django_db


def invoice(world: SupplierWorld, total: int, reference: str) -> Obligation:
    line = world.receive("10")
    draft = suppliers.start_invoice(
        world.authority(), supplier=world.supplier, reference=reference,
        invoice_date=date(2026, 11, 3), stated_total=lcu(total),
    )  # fmt: skip
    suppliers.add_line(world.authority(), draft.pk, draft.version, amount=lcu(total),
                       receipt_line_id=line.pk, quantity="10")  # fmt: skip
    draft.refresh_from_db()
    world.post_invoice(draft)
    obligation = SupplierInvoice.objects.get(pk=draft.pk).obligation
    assert obligation is not None
    return obligation


def pay(
    world: SupplierWorld,
    amount: int,
    allocations: Any = (),
    *,
    advance: bool = False,
    by: User | None = None,
    **extra: Any,
) -> Outcome:
    return supplier_money.pay_supplier(
        world.ctx(by), key=uuid.uuid4(), supplier_id=world.supplier.pk,
        cash_account_id=extra.pop("cash_account_id", world.cash.till.pk), amount=lcu(amount),
        allocations=[(o.pk, lcu(m)) for o, m in allocations], advance=advance, **extra,
    )  # fmt: skip


def credit(world: SupplierWorld, amount: int, reference: str = "SYN-CN-1") -> Outcome:
    return supplier_money.post_credit(
        world.ctx(), key=uuid.uuid4(), supplier_id=world.supplier.pk, reference=reference,
        credit_date=date(2026, 11, 3), amount=lcu(amount), basis="return",
        evidence="SYN credit note",
    )  # fmt: skip


def apply(world: SupplierWorld, outcome: Outcome, allocations: Any, by: User | None = None) -> Any:
    settlement = supplier_money.settlement_of(outcome.document_id)
    return supplier_money.apply_unapplied(
        world.ctx(by), key=uuid.uuid4(), settlement_id=settlement.pk,
        allocations=[(o.pk, lcu(m)) for o, m in allocations],
    )  # fmt: skip


def balance(world: SupplierWorld, category: str) -> int:
    """Credit minus debit on the supplier's lines of a control account."""
    rows = JournalLine.objects.filter(
        account=world.controls[category], counterparty_id=world.supplier.pk
    )
    return sum(r.credit_minor - r.debit_minor for r in rows)


def till(world: SupplierWorld) -> int:
    rows = JournalLine.objects.filter(account=world.cash.till.account)
    return sum(r.debit_minor - r.credit_minor for r in rows)


def test_a_1000_invoice_less_a_400_payment_leaves_600_due(
    supplier_world: SupplierWorld,
) -> None:
    world = supplier_world
    world.fund(2_000)
    owed = invoice(world, 1_000, "SYN-INV-1")
    outcome = pay(world, 400, [(owed, 400)]).to_wire()
    assert outcome["payment"].startswith("SPY-")
    assert (outcome["allocated_minor"], outcome["advance_minor"]) == ("400", "0")
    assert supplier_money.remaining_due(owed) == 600
    assert balance(world, "supplier_payable") == 600
    assert till(world) == 1_600
    payment = Payment.objects.get()
    assert (payment.purpose, payment.amount_minor) == ("supplier", 400)


def test_a_payment_across_two_invoices_and_an_advance_reconciles_exactly(
    supplier_world: SupplierWorld,
) -> None:
    world = supplier_world
    world.fund(5_000)
    first = invoice(world, 1_000, "SYN-INV-A")
    second = invoice(world, 500, "SYN-INV-B")
    paid = pay(world, 2_000, [(first, 1_000), (second, 300)], advance=True)
    assert paid.to_wire()["advance_minor"] == "700"
    assert (supplier_money.remaining_due(first), supplier_money.remaining_due(second)) == (0, 200)
    assert balance(world, "supplier_payable") == 200
    assert balance(world, "supplier_advance") == -700
    assert till(world) == 3_000
    [(settlement, kind, free)] = supplier_money.unapplied_settlements(world.supplier)
    assert (kind, free) == ("advance", 700)
    # Later: 200 of the advance settles the second invoice.
    applied = apply(world, paid, [(second, 200)]).to_wire()
    assert applied["application"].startswith("AAP-")
    assert supplier_money.remaining_due(second) == 0
    assert balance(world, "supplier_payable") == 0
    assert balance(world, "supplier_advance") == -500
    assert till(world) == 3_000
    assert supplier_money.unapplied(settlement) == 500


def test_an_unallocated_remainder_is_an_advance_only_when_chosen(
    supplier_world: SupplierWorld,
) -> None:
    world = supplier_world
    world.fund(2_000)
    owed = invoice(world, 1_000, "SYN-INV-1")
    with pytest.raises(ClinicError) as silent:
        pay(world, 500, [(owed, 400)])
    assert "advance" in silent.value.field_errors
    with pytest.raises(ClinicError) as pointless:
        pay(world, 400, [(owed, 400)], advance=True)
    assert "advance" in pointless.value.field_errors
    with pytest.raises(ClinicError) as over:
        pay(world, 300, [(owed, 400)])
    assert "allocations" in over.value.field_errors
    assert not Payment.objects.exists()


def test_a_payment_cannot_settle_more_than_is_due(supplier_world: SupplierWorld) -> None:
    world = supplier_world
    world.fund(2_000)
    owed = invoice(world, 1_000, "SYN-INV-1")
    with pytest.raises(ClinicError) as refused:
        pay(world, 1_200, [(owed, 1_200)])
    assert refused.value.code is ErrorCode.ALLOCATION_EXCEEDS_DUE
    assert not Payment.objects.exists()
    assert till(world) == 2_000


def test_a_payment_needs_recorded_cash(supplier_world: SupplierWorld) -> None:
    world = supplier_world
    world.fund(100)
    owed = invoice(world, 1_000, "SYN-INV-1")
    with pytest.raises(ClinicError) as refused:
        pay(world, 400, [(owed, 400)])
    assert "amount" in refused.value.field_errors
    assert supplier_money.remaining_due(owed) == 1_000


def test_supplier_money_avoids_salary_paying_accounts(supplier_world: SupplierWorld) -> None:
    world = supplier_world
    owed = invoice(world, 1_000, "SYN-INV-1")
    salary = cash.open_cash_account(
        Authority(world.cash.poster, mfa_verified=True, at=world.at), code="SYN-SAL",
        name="SYN Salary bank", kind="bank", pays_salaries=True,
    )  # fmt: skip
    with pytest.raises(ClinicError) as refused:
        pay(world, 400, [(owed, 400)], cash_account_id=salary.pk)
    assert "cash_account" in refused.value.field_errors


def test_a_credit_applied_later_has_no_journal(supplier_world: SupplierWorld) -> None:
    world = supplier_world
    owed = invoice(world, 1_000, "SYN-INV-1")
    recognized = credit(world, 300)
    assert balance(world, "supplier_payable") == 700
    applied = apply(world, recognized, [(owed, 300)]).to_wire()
    assert applied["application"].startswith("CAP-")
    document = PostedDocument.objects.get(number=applied["application"])
    assert not Journal.objects.filter(document=document).exists()
    assert supplier_money.remaining_due(owed) == 700
    assert balance(world, "supplier_payable") == 700
    assert SettlementApplication.objects.get().kind == "credit"


def test_applying_more_than_is_unapplied_is_refused(supplier_world: SupplierWorld) -> None:
    world = supplier_world
    owed = invoice(world, 1_000, "SYN-INV-1")
    recognized = credit(world, 100)
    with pytest.raises(ClinicError) as refused:
        apply(world, recognized, [(owed, 200)])
    assert refused.value.code is ErrorCode.ALLOCATION_EXCEEDS_DUE
    assert not SettlementApplication.objects.exists()


def test_applying_a_credit_needs_credit_post(supplier_world: SupplierWorld) -> None:
    world = supplier_world
    owed = invoice(world, 1_000, "SYN-INV-1")
    recognized = credit(world, 100)
    with pytest.raises(ClinicError) as refused:
        apply(world, recognized, [(owed, 100)], by=world.keeper)
    assert refused.value.code is ErrorCode.FORBIDDEN


def test_a_refunded_advance_is_cash_in_and_no_longer_unapplied(
    supplier_world: SupplierWorld,
) -> None:
    world = supplier_world
    world.fund(1_000)
    paid = pay(world, 500, advance=True)
    settlement = supplier_money.settlement_of(paid.document_id)
    with pytest.raises(ClinicError) as too_much:
        supplier_money.receive_refund(
            world.ctx(), key=uuid.uuid4(), settlement_id=settlement.pk,
            cash_account_id=world.cash.till.pk, amount=lcu(600), evidence="SYN bank slip",
        )  # fmt: skip
    assert too_much.value.code is ErrorCode.ALLOCATION_EXCEEDS_DUE
    outcome = supplier_money.receive_refund(
        world.ctx(), key=uuid.uuid4(), settlement_id=settlement.pk,
        cash_account_id=world.cash.till.pk, amount=lcu(200), evidence="SYN bank slip",
    ).to_wire()  # fmt: skip
    assert outcome["refund"].startswith("SRF-")
    assert balance(world, "supplier_advance") == -300
    assert supplier_money.unapplied(settlement) == 300
    assert till(world) == 700
    refund = SupplierRefund.objects.get()
    assert (refund.kind, refund.amount_minor) == ("advance", 200)


def test_a_refunded_credit_restores_the_payable(supplier_world: SupplierWorld) -> None:
    world = supplier_world
    invoice(world, 1_000, "SYN-INV-1")
    recognized = credit(world, 300)
    settlement = supplier_money.settlement_of(recognized.document_id)
    supplier_money.receive_refund(
        world.ctx(), key=uuid.uuid4(), settlement_id=settlement.pk,
        cash_account_id=world.cash.till.pk, amount=lcu(300), evidence="SYN cheque",
    )  # fmt: skip
    # payable = remaining due 1000 - unapplied credits 0
    assert balance(world, "supplier_payable") == 1_000
    assert supplier_money.unapplied_settlements(world.supplier) == []
    assert till(world) == 300


def test_reversing_a_refund_restores_the_unapplied_credit_and_takes_the_cash_back(
    supplier_world: SupplierWorld,
) -> None:
    """Gate G06-10/G06-18: a refund of 120 of a 300 credit, reversed, leaves the 300 unapplied
    and the till where it was; the payable is 1000 due less 300 unapplied again."""
    world = supplier_world
    invoice(world, 1_000, "SYN-INV-1")
    settlement = supplier_money.settlement_of(credit(world, 300).document_id)
    refunded = supplier_money.receive_refund(
        world.ctx(), key=uuid.uuid4(), settlement_id=settlement.pk,
        cash_account_id=world.cash.till.pk, amount=lcu(120), evidence="SYN cheque",
    )  # fmt: skip
    assert (supplier_money.unapplied(settlement), till(world)) == (180, 120)
    reversal.reverse_document(world.ctx(), key=uuid.uuid4(), document_id=refunded.document_id,
                              reason="SYN cheque bounced")  # fmt: skip
    assert (supplier_money.unapplied(settlement), till(world)) == (300, 0)
    assert balance(world, "supplier_payable") == 700


def test_a_payment_whose_advance_was_applied_is_reversed_after_the_application(
    supplier_world: SupplierWorld,
) -> None:
    world = supplier_world
    world.fund(1_000)
    owed = invoice(world, 1_000, "SYN-INV-1")
    paid = pay(world, 600, [(owed, 100)], advance=True)
    applied = apply(world, paid, [(owed, 500)])
    with pytest.raises(ClinicError) as blocked:
        reversal.reverse_document(world.ctx(), key=uuid.uuid4(), document_id=paid.document_id,
                                  reason="SYN wrong supplier")  # fmt: skip
    assert blocked.value.code is ErrorCode.DEPENDENT_POSTINGS
    reversal.reverse_document(world.ctx(), key=uuid.uuid4(), document_id=applied.document_id,
                              reason="SYN undo")  # fmt: skip
    reversal.reverse_document(world.ctx(), key=uuid.uuid4(), document_id=paid.document_id,
                              reason="SYN undo")  # fmt: skip
    assert supplier_money.remaining_due(owed) == 1_000
    assert balance(world, "supplier_payable") == 1_000
    assert balance(world, "supplier_advance") == 0
    assert till(world) == 1_000


def test_application_and_refund_rows_are_append_only(supplier_world: SupplierWorld) -> None:
    world = supplier_world
    owed = invoice(world, 1_000, "SYN-INV-1")
    recognized = credit(world, 300)
    apply(world, recognized, [(owed, 100)])
    settlement = supplier_money.settlement_of(recognized.document_id)
    supplier_money.receive_refund(
        world.ctx(), key=uuid.uuid4(), settlement_id=settlement.pk,
        cash_account_id=world.cash.till.pk, amount=lcu(50), evidence="SYN cheque",
    )  # fmt: skip
    for change in (
        lambda: SettlementApplication.objects.update(amount_minor=1),
        lambda: SupplierRefund.objects.all().delete(),
    ):
        with (
            pytest.raises(DatabaseError, match=r"permission denied|append-only"),
            transaction.atomic(),
        ):
            change()


def test_supplier_cash_ties_in_the_control_reconciliation(supplier_world: SupplierWorld) -> None:
    """No hidden cash effect (T13): a supplier payment and a refund appear in the till's typed
    records exactly as in its journal."""
    world = supplier_world
    world.fund(1_000)
    owed = invoice(world, 1_000, "SYN-INV-1")
    paid = pay(world, 700, [(owed, 400)], advance=True)
    supplier_money.receive_refund(
        world.ctx(), key=uuid.uuid4(), settlement_id=supplier_money.settlement_of(
            paid.document_id).pk, cash_account_id=world.cash.till.pk, amount=lcu(100),
        evidence="SYN bank slip",
    )  # fmt: skip
    rows = {r.name: r for r in reports.control_reconciliation(world.authority(), world.at.date())}
    row = rows[world.cash.till.account.name]
    assert (row.journal, row.records, row.difference) == (400, 400, 0)
