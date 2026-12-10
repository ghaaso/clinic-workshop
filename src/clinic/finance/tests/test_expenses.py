"""S07 expenses: accrual once, payment separately or explicitly combined (T10, T18).

Amounts are minor units of the synthetic LCU/2 currency written out by hand; the expected
journal effects are worked out here from the data model's posting table, not by calling the
code under test.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import date, timedelta

import pytest
from django.db import IntegrityError, connection, transaction

from clinic.finance import cash
from clinic.finance.cash import ExpenseInput
from clinic.finance.models import (
    Account,
    Expense,
    Journal,
    JournalLine,
    Obligation,
    Payment,
)
from clinic.finance.testing import CashWorld, make_person
from clinic.operations import periods
from clinic.operations.kernel import Outcome
from clinic.operations.models import AuditEvent, PostedDocument
from clinic.operations.reversal import reverse_document
from clinic.operations.testing import context_for, lcu, random_tag, without_identifiers
from clinic.shared.errors import ClinicError, ErrorCode

pytestmark = pytest.mark.django_db


def net(account: Account) -> int:
    """Debits less credits on one account, summed straight from the journal lines."""
    total = 0
    for line in JournalLine.objects.filter(account=account):
        total += line.debit_minor - line.credit_minor
    return total


def fund(world: CashWorld, minor: int) -> None:
    """Put recorded cash in the till with an ordinary sales receipt."""
    cash.receive_cash(
        world.ctx(),
        key=uuid.uuid4(),
        cash_account_id=world.till.pk,
        amount=lcu(minor),
        reference_source="bill_book",
        reference=f"SYN-BB-{random_tag(8)}",
    )


def expense(world: CashWorld, minor: int, **kwargs: object) -> ExpenseInput:
    return ExpenseInput(
        category_id=kwargs.pop("category", world.utilities.pk),  # type: ignore[arg-type]
        payee=str(kwargs.pop("payee", "SYN Power Company")),
        amount=lcu(minor),
        **kwargs,  # type: ignore[arg-type]
    )


def test_expense_50_accrued_once_and_paid_once_is_50_expense_and_50_cash_out(
    cash_world: CashWorld,
) -> None:
    fund(cash_world, 10_000)
    opex = cash_world.utilities.expense_account
    payable = cash_world.controls["expense_payable"]
    till_before = net(cash_world.till.account)

    accrued = cash.post_expense(cash_world.ctx(), key=uuid.uuid4(), expense=expense(cash_world, 50))
    row = Expense.objects.get(document_id=accrued.document_id)
    paid = cash.pay_expense(
        cash_world.ctx(),
        key=uuid.uuid4(),
        expense_id=row.pk,
        cash_account_id=cash_world.till.pk,
        amount=lcu(50),
    )

    assert net(opex) == 50  # expense recognized once
    assert net(payable) == 0  # owed 50, paid 50
    assert till_before - net(cash_world.till.account) == 50  # cash out once, not 100
    assert accrued.document_number.startswith("EXP-")
    assert paid.document_number.startswith("PAY-")
    # The payment is not another expense: its journal never touches an expense account.
    payment_lines = JournalLine.objects.filter(journal__document_id=paid.document_id)
    assert {line.account.category for line in payment_lines} == {"expense_payable", "cash"}
    assert Obligation.objects.get(pk=row.obligation_id).amount_minor == 50


def test_combined_expense_and_payment_are_two_linked_documents_with_the_same_effect(
    cash_world: CashWorld,
) -> None:
    fund(cash_world, 10_000)
    till_before = net(cash_world.till.account)
    outcome = cash.post_expense(
        cash_world.ctx(),
        key=uuid.uuid4(),
        expense=expense(cash_world, 4_500, due_date=date(2026, 11, 20)),
        pay_from=cash_world.till.pk,
    )
    assert outcome.result["expense"].startswith("EXP-")
    assert outcome.result["payment"].startswith("PAY-")
    payment = Payment.objects.get(pk=outcome.result["payment_id"])
    assert payment.purpose == "expense" and payment.amount_minor == 4_500
    assert net(cash_world.utilities.expense_account) == 4_500
    assert net(cash_world.controls["expense_payable"]) == 0
    assert till_before - net(cash_world.till.account) == 4_500
    # Two posted documents, one audit event each, one operation record.
    documents = PostedDocument.objects.filter(operation_key=outcome.key)
    assert documents.count() == 2
    assert AuditEvent.objects.filter(operation_key=outcome.key, outcome="ok").count() == 2


def test_partial_payments_then_overpayment_is_refused(cash_world: CashWorld) -> None:
    fund(cash_world, 10_000)
    accrued = cash.post_expense(
        cash_world.ctx(), key=uuid.uuid4(), expense=expense(cash_world, 300)
    )
    row = Expense.objects.get(document_id=accrued.document_id)
    for part in (100, 150):
        cash.pay_expense(
            cash_world.ctx(),
            key=uuid.uuid4(),
            expense_id=row.pk,
            cash_account_id=cash_world.till.pk,
            amount=lcu(part),
        )
    assert cash.remaining_due(row.obligation) == 50
    with pytest.raises(ClinicError) as refused:
        cash.pay_expense(
            cash_world.ctx(),
            key=uuid.uuid4(),
            expense_id=row.pk,
            cash_account_id=cash_world.till.pk,
            amount=lcu(51),
        )
    assert refused.value.code is ErrorCode.ALLOCATION_EXCEEDS_DUE
    assert net(cash_world.controls["expense_payable"]) == -50  # 50 still owed (credit balance)


def test_insufficient_till_balance_blocks_an_unreviewed_payment(cash_world: CashWorld) -> None:
    fund(cash_world, 40)
    accrued = cash.post_expense(cash_world.ctx(), key=uuid.uuid4(), expense=expense(cash_world, 50))
    row = Expense.objects.get(document_id=accrued.document_id)
    documents_before = PostedDocument.objects.count()
    with pytest.raises(ClinicError) as refused:
        cash.pay_expense(
            cash_world.ctx(),
            key=uuid.uuid4(),
            expense_id=row.pk,
            cash_account_id=cash_world.till.pk,
            amount=lcu(50),
        )
    assert refused.value.code is ErrorCode.INVALID_VALUE
    assert "does not cover" in refused.value.message
    assert "40" not in without_identifiers(refused.value.message)  # the balance is not disclosed
    assert PostedDocument.objects.count() == documents_before
    assert net(cash_world.till.account) == 40
    # The combined action is refused as a whole: no expense either.
    with pytest.raises(ClinicError):
        cash.post_expense(
            cash_world.ctx(),
            key=uuid.uuid4(),
            expense=expense(cash_world, 41),
            pay_from=cash_world.till.pk,
        )
    assert PostedDocument.objects.count() == documents_before


def test_the_database_refuses_a_till_below_zero_written_around_the_service(
    cash_world: CashWorld,
) -> None:
    """A raw journal that bypasses the balance check still fails at commit (deferred)."""
    from clinic.finance import ledger
    from clinic.operations.testing import SYN_MONEY, post_reference

    with pytest.raises(IntegrityError, match="clinic: cash account"):
        post_reference(
            cash_world.ctx(),
            uuid.uuid4(),
            doc_type=SYN_MONEY,
            capability="money.pay",
            entries=[
                ledger.Entry(cash_world.controls["expense_payable"], debit=lcu(1)),
                ledger.Entry(cash_world.till.account, credit=lcu(1)),
            ],
        )


def test_a_backdated_payment_cannot_spend_cash_received_later(cash_world: CashWorld) -> None:
    """Review finding F5: today's receipt covers a payment today, not one dated yesterday,
    when the till held nothing yesterday; the database refuses it at commit as well."""
    from clinic.finance import ledger
    from clinic.operations.testing import SYN_MONEY, post_reference

    yesterday = cash_world.at.date() - timedelta(days=1)
    fund(cash_world, 1_000)
    accrued = cash.post_expense(
        cash_world.ctx(), key=uuid.uuid4(), expense=expense(cash_world, 500), posting_date=yesterday
    )
    with pytest.raises(ClinicError) as refused:
        cash.pay_expense(
            cash_world.ctx(),
            key=uuid.uuid4(),
            expense_id=Expense.objects.get(document_id=accrued.document_id).pk,
            cash_account_id=cash_world.till.pk,
            amount=lcu(500),
            posting_date=yesterday,
        )
    assert refused.value.code is ErrorCode.INVALID_VALUE
    assert not Payment.objects.exists()
    with pytest.raises(IntegrityError, match="clinic: cash account"):
        post_reference(
            cash_world.ctx(),
            uuid.uuid4(),
            doc_type=SYN_MONEY,
            capability="money.pay",
            posting_date=yesterday,
            entries=[
                ledger.Entry(cash_world.controls["expense_payable"], debit=lcu(500)),
                ledger.Entry(cash_world.till.account, credit=lcu(500)),
            ],
        )


def test_the_same_payee_reference_is_recorded_once_until_reversed(cash_world: CashWorld) -> None:
    first = cash.post_expense(
        cash_world.ctx(),
        key=uuid.uuid4(),
        expense=expense(cash_world, 700, reference="SYN-INV-0042"),
    )
    with pytest.raises(ClinicError) as duplicate:
        cash.post_expense(
            cash_world.ctx(),
            key=uuid.uuid4(),
            expense=expense(cash_world, 700, reference=" syn-inv-0042 "),
        )
    assert duplicate.value.code is ErrorCode.INVALID_VALUE
    assert first.document_number in duplicate.value.message
    # Another payee may use the same reference text.
    cash.post_expense(
        cash_world.ctx(),
        key=uuid.uuid4(),
        expense=expense(cash_world, 700, reference="SYN-INV-0042", payee="SYN Water Board"),
    )
    reverse_document(
        cash_world.ctx(), key=uuid.uuid4(), document_id=first.document_id, reason="SYN wrong amount"
    )
    cash.post_expense(
        cash_world.ctx(),
        key=uuid.uuid4(),
        expense=expense(cash_world, 650, reference="SYN-INV-0042"),
    )


def test_a_paid_expense_is_reversed_only_after_its_payment(cash_world: CashWorld) -> None:
    fund(cash_world, 1_000)
    outcome = cash.post_expense(
        cash_world.ctx(),
        key=uuid.uuid4(),
        expense=expense(cash_world, 250),
        pay_from=cash_world.till.pk,
    )
    expense_doc = PostedDocument.objects.get(number=outcome.result["expense"])
    payment_doc = PostedDocument.objects.get(number=outcome.result["payment"])
    with pytest.raises(ClinicError) as blocked:
        reverse_document(
            cash_world.ctx(), key=uuid.uuid4(), document_id=expense_doc.pk, reason="SYN error"
        )
    assert blocked.value.code is ErrorCode.DEPENDENT_POSTINGS
    reverse_document(
        cash_world.ctx(), key=uuid.uuid4(), document_id=payment_doc.pk, reason="SYN error"
    )
    reverse_document(
        cash_world.ctx(), key=uuid.uuid4(), document_id=expense_doc.pk, reason="SYN error"
    )
    # Original and reversal both stay; their signed sum is zero (report contract).
    assert net(cash_world.utilities.expense_account) == 0
    assert net(cash_world.controls["expense_payable"]) == 0
    assert net(cash_world.till.account) == 1_000
    assert Journal.objects.filter(reversal_of__document=expense_doc).count() == 1


def test_an_expense_needs_expense_post_and_a_refusal_is_audited(cash_world: CashWorld) -> None:
    clerk = make_person("syn-clerk", ["money.receive"], cash_world.at)
    with pytest.raises(ClinicError) as refused:
        cash.post_expense(
            context_for(clerk, cash_world.at), key=uuid.uuid4(), expense=expense(cash_world, 10)
        )
    assert refused.value.code is ErrorCode.FORBIDDEN
    assert AuditEvent.objects.filter(
        action="finance.expense.post", outcome="denied", actor=clerk
    ).exists()
    # Paying it at the same time also needs money.pay.
    spender = make_person("syn-spender", ["expense.post"], cash_world.at)
    with pytest.raises(ClinicError) as refused_combined:
        cash.post_expense(
            context_for(spender, cash_world.at),
            key=uuid.uuid4(),
            expense=expense(cash_world, 10),
            pay_from=cash_world.till.pk,
        )
    assert refused_combined.value.code is ErrorCode.FORBIDDEN


def test_same_key_replays_and_changed_content_conflicts(cash_world: CashWorld) -> None:
    key = uuid.uuid4()
    first = cash.post_expense(cash_world.ctx(), key=key, expense=expense(cash_world, 120))
    again = cash.post_expense(cash_world.ctx(), key=key, expense=expense(cash_world, 120))
    assert again.replayed and again.document_id == first.document_id
    assert Expense.objects.count() == 1
    with pytest.raises(ClinicError) as conflict:
        cash.post_expense(cash_world.ctx(), key=key, expense=expense(cash_world, 121))
    assert conflict.value.code is ErrorCode.IDEMPOTENCY_CONFLICT


def test_expense_and_payment_in_a_closed_period_are_refused(cash_world: CashWorld) -> None:
    fund(cash_world, 1_000)
    accrued = cash.post_expense(cash_world.ctx(), key=uuid.uuid4(), expense=expense(cash_world, 90))
    row = Expense.objects.get(document_id=accrued.document_id)
    yesterday = cash_world.at.date() - timedelta(days=1)
    periods.close_period(cash_world.ctx().authority, through=yesterday, reason="SYN month end")
    attempts: tuple[Callable[[], Outcome], ...] = (
        lambda: cash.post_expense(
            cash_world.ctx(),
            key=uuid.uuid4(),
            expense=expense(cash_world, 90),
            posting_date=yesterday,
        ),
        lambda: cash.pay_expense(
            cash_world.ctx(),
            key=uuid.uuid4(),
            expense_id=row.pk,
            cash_account_id=cash_world.till.pk,
            amount=lcu(90),
            posting_date=yesterday,
        ),
    )
    for attempt in attempts:
        with pytest.raises(ClinicError) as closed:
            attempt()
        assert closed.value.code is ErrorCode.PERIOD_CLOSED
    # The event date may be in the closed period; the posting goes in the open one.
    late = cash.post_expense(
        cash_world.ctx(),
        key=uuid.uuid4(),
        expense=expense(cash_world, 90, documented_date=yesterday),
    )
    document = PostedDocument.objects.get(pk=late.document_id)
    assert document.source_date == yesterday and document.posting_date == cash_world.at.date()


def test_s07_rows_are_append_only_for_the_runtime_role(cash_world: CashWorld) -> None:
    accrued = cash.post_expense(cash_world.ctx(), key=uuid.uuid4(), expense=expense(cash_world, 75))
    for statement in (
        "UPDATE clinic_finance_expense SET amount_minor = 1 WHERE document_id = %s",
        "DELETE FROM clinic_finance_expense WHERE document_id = %s",
    ):
        with (
            pytest.raises(Exception, match=r"permission denied|append-only"),
            transaction.atomic(),
            connection.cursor() as cursor,
        ):
            cursor.execute(statement, [str(accrued.document_id)])
    assert Expense.objects.get(document_id=accrued.document_id).amount_minor == 75
