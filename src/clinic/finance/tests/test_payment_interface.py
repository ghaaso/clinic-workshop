"""The settlement path S06 and S08 pay through (D07-12; gate G07-05), exercised from synthetic
document types that are not S07's: a finance one, as an S06 supplier payment would be, and a
restricted one, as an S08 pay run would be. Nothing here builds a supplier payment or a pay
run; the obligation paid is an S07 expense, the only one S07 has.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from clinic.finance import cash
from clinic.finance.cash import ExpenseInput
from clinic.finance.models import CashAccount, Expense, Payment
from clinic.finance.testing import CashWorld, make_person
from clinic.finance.tests.test_expenses import fund, net
from clinic.operations.kernel import CommandContext, DocumentType, Outcome, Posting, run_command
from clinic.operations.testing import SYN_MONEY, SYN_PAY, context_for, lcu
from clinic.shared.errors import ClinicError, ErrorCode

pytestmark = pytest.mark.django_db


def accrued(world: CashWorld, minor: int) -> Expense:
    outcome = cash.post_expense(
        world.ctx(),
        key=uuid.uuid4(),
        expense=ExpenseInput(world.utilities.pk, "SYN Foreign Payee", lcu(minor)),
    )
    return Expense.objects.get(document_id=outcome.document_id)


def pay_under(
    world: CashWorld,
    doc_type: DocumentType,
    account: CashAccount,
    expense: Expense,
    ctx: CommandContext | None = None,
) -> Outcome:
    """Another slice's command: its own document carries the payment row."""

    def body(posting: Posting) -> dict[str, Any]:
        document = posting.open_document(
            doc_type, source_kind="syn", source_id=uuid.uuid4(), reason="SYN foreign payment"
        )
        payable = world.controls["expense_payable"]
        cash.lock_accounts([payable, account.account])
        payment = cash.pay_out(
            posting,
            document,
            cash=account,
            purpose="pay" if doc_type.classification == "restricted" else "supplier",
            counterparty_kind="payee",
            counterparty_id=expense.payee_id,
            amount=lcu(300),
            payable=payable,
            allocations=[(expense.obligation, lcu(300))],
            paid_date=world.at.date(),
        )
        return {"payment": str(payment.pk)}

    return run_command(
        ctx or world.ctx(),
        operation="syn.foreign.pay",
        key=uuid.uuid4(),
        payload={"doc_type": doc_type.code, "cash": account.pk, "expense": expense.pk},
        capabilities=("money.pay",),
        classification=doc_type.classification,
        body=body,
        restricted=doc_type.classification == "restricted",
    )


def test_another_slice_document_type_carries_its_payment(cash_world: CashWorld) -> None:
    fund(cash_world, 1_000)
    expense = accrued(cash_world, 300)
    outcome = pay_under(cash_world, SYN_MONEY, cash_world.till, expense)
    payment = Payment.objects.get(document_id=outcome.document_id)
    assert (payment.document.doc_type, payment.restricted, payment.purpose) == (
        "syn.money",
        False,
        "supplier",
    )
    assert net(cash_world.till.account) == 700
    assert cash.remaining_due(expense.obligation) == 0


def test_a_restricted_document_makes_a_restricted_payment(cash_world: CashWorld) -> None:
    fund(cash_world, 1_000)
    expense = accrued(cash_world, 300)
    outcome = pay_under(cash_world, SYN_PAY, cash_world.till, expense)
    payment = Payment.objects.select_related("settlement").get(document_id=outcome.document_id)
    assert (payment.restricted, payment.settlement.restricted, payment.purpose) == (
        True,
        True,
        "pay",
    )


def test_a_salary_paying_account_needs_a_restricted_document_and_cash_full(
    cash_world: CashWorld,
) -> None:
    payroll = cash.open_cash_account(
        cash_world.ctx().authority,
        code="SYN-PAYROLL",
        name="SYN Payroll Account",
        kind="bank",
        pays_salaries=True,
    )
    cash.receive_cash(cash_world.ctx(), key=uuid.uuid4(), cash_account_id=payroll.pk,
                      amount=lcu(1_000))  # fmt: skip
    expense = accrued(cash_world, 600)
    with pytest.raises(ClinicError) as finance_document:
        pay_under(cash_world, SYN_MONEY, payroll, expense)
    assert finance_document.value.code is ErrorCode.INVALID_VALUE
    payer = make_person("syn-payer", ["money.pay", "expense.post"], cash_world.at)
    with pytest.raises(ClinicError) as without_full:
        pay_under(cash_world, SYN_PAY, payroll, expense, ctx=context_for(payer, cash_world.at))
    assert without_full.value.code is ErrorCode.FORBIDDEN
    assert net(payroll.account) == 1_000
    pay_under(cash_world, SYN_PAY, payroll, expense)
    assert net(payroll.account) == 700
