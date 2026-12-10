"""S08 pay payments (T11): payments through S07's ``cash.pay_out`` from a salary-paying account,
allocated to approved accruals; due is approved minus allocated; payroll expense is recognized
once, by the accrual, and never again by the payment.

Expected values are written out by hand and read back from the journal lines (``balance``).
"""

from __future__ import annotations

import uuid
from datetime import date, timedelta

import pytest
from django.db import IntegrityError, ProgrammingError, connection, transaction

from clinic.finance import cash
from clinic.finance.models import JournalLine, Payment
from clinic.finance.testing import make_person
from clinic.operations.reversal import reverse_document
from clinic.operations.testing import context_for, lcu, without_identifiers
from clinic.people import accruals, payments, staff
from clinic.people.models import PayAccrual, PayPayment, PayPaymentLine
from clinic.people.testing import PayWorld, accrue, balance, draft_accrual, pay
from clinic.shared.errors import ClinicError, ErrorCode

pytestmark = pytest.mark.django_db


def _refused(call: object) -> ClinicError:
    with pytest.raises(ClinicError) as refused:
        call()  # type: ignore[operator]
    return refused.value


def test_accrue_300_pay_200_leaves_100_due_and_300_expense_never_500(pay_world: PayWorld) -> None:
    """T11: the payment settles the payable; the expense stays what the accrual recognized."""
    pay_world.fund(100_000)
    accrual = accrue(pay_world, 30_000)
    outcome = pay(pay_world, accrual, 20_000)
    assert outcome.document_number.startswith("PPY-")
    figures = accruals.figures(accrual)
    assert (figures.approved, figures.paid, figures.due, figures.state) == (
        30_000,
        20_000,
        10_000,
        "partly paid",
    )
    assert balance("payroll_expense") == 30_000
    assert balance("payroll_payable") == -10_000
    assert balance("payroll_payable", pay_world.employee.pk) == -10_000
    assert cash.recorded_balance(pay_world.salary) == 80_000
    record = PayPayment.objects.get()
    assert record.amount_minor == 20_000 and record.employee == pay_world.employee
    assert record.document.classification == "restricted"
    assert record.document.posted_by == pay_world.payer
    payment = Payment.objects.get(pk=record.payment_id)
    assert (payment.purpose, payment.restricted, payment.cash_account) == (
        "pay",
        True,
        pay_world.salary,
    )
    assert list(PayPaymentLine.objects.values_list("accrual_id", "amount_minor")) == [
        (accrual.pk, 20_000)
    ]
    # The payment's journal touches only the payable and the salary account, never the expense.
    lines = JournalLine.objects.filter(journal__document=record.document)
    assert {line.account.category for line in lines} == {"payroll_payable", "cash"}
    assert {line.account.restricted for line in lines} == {True}


def test_paying_the_rest_settles_it_and_one_more_unit_is_refused_without_amounts(
    pay_world: PayWorld,
) -> None:
    pay_world.fund(100_000)
    accrual = accrue(pay_world, 30_000)
    pay(pay_world, accrual, 20_000)
    pay(pay_world, accrual, 10_000)
    figures = accruals.figures(accrual)
    assert (figures.paid, figures.due, figures.state) == (30_000, 0, "paid")
    error = _refused(lambda: pay(pay_world, accrual, 1))
    assert error.code is ErrorCode.ALLOCATION_EXCEEDS_DUE
    body = without_identifiers(
        f"{error.message} {error.field_errors} {error.suggested_next_action}"
    )
    for figure in ("300", "30000", "30,000", "0.01", "100.00"):
        assert figure not in body
    assert balance("payroll_payable") == 0 and balance("payroll_expense") == 30_000
    assert [
        line.amount_minor
        for line in payments.payment_history(pay_world.authority(pay_world.payer), accrual)
    ] == [
        20_000,
        10_000,
    ]


def test_one_payment_can_settle_two_accruals_of_the_same_person(pay_world: PayWorld) -> None:
    pay_world.fund(100_000)
    october = accrue(pay_world, 30_000)
    november = accrue(pay_world, 25_000, period=pay_world.november)
    payments.record_payment(
        pay_world.ctx(pay_world.payer),
        key=uuid.uuid4(),
        employee_id=pay_world.employee.pk,
        cash_account_id=pay_world.salary.pk,
        allocations=[(october.pk, lcu(30_000)), (november.pk, lcu(5_000))],
    )
    assert accruals.figures(october).due == 0
    assert accruals.figures(november).due == 20_000
    assert cash.recorded_balance(pay_world.salary) == 65_000


def test_pay_is_paid_only_from_a_salary_paying_account(pay_world: PayWorld) -> None:
    accrual = accrue(pay_world, 30_000)
    for account in (pay_world.cash.till, pay_world.cash.bank):
        error = _refused(
            lambda account=account: payments.record_payment(
                pay_world.ctx(pay_world.payer),
                key=uuid.uuid4(),
                employee_id=pay_world.employee.pk,
                cash_account_id=account.pk,
                allocations=[(accrual.pk, lcu(1_000))],
            )
        )
        assert error.code is ErrorCode.INVALID_VALUE
    assert balance("payroll_payable") == -30_000


def test_the_salary_account_must_cover_the_payment_and_the_refusal_states_no_balance(
    pay_world: PayWorld,
) -> None:
    pay_world.fund(5_000)
    accrual = accrue(pay_world, 30_000)
    error = _refused(lambda: pay(pay_world, accrual, 20_000))
    assert error.code is ErrorCode.INVALID_VALUE
    # The refusal may name the account, whose synthetic name and code end in a random hex tag
    # that can hold "50" (seen as da8250): mask them before looking for the balance (root
    # fix-up, 5 November 2026; the same masking as test_restriction.py).
    message = error.message
    for label in (pay_world.salary.account.name, pay_world.salary.account.code):
        message = message.replace(label, "SYN-ACCOUNT")
    assert "50" not in without_identifiers(message)
    assert "5000" not in without_identifiers(str(error.field_errors))
    assert accruals.figures(accrual).due == 30_000


@pytest.mark.parametrize(
    "capabilities",
    [
        ["payroll.read", "payroll.pay"],  # no cash.full: the salary guard (D07-12)
        ["payroll.read", "cash.full"],
        ["payroll.pay", "cash.full"],
        ["payroll.read", "payroll.approve", "payroll.write", "cash.close", "report.finance"],
    ],
)
def test_recording_pay_needs_payroll_pay_read_and_cash_full(
    pay_world: PayWorld, capabilities: list[str]
) -> None:
    pay_world.fund(100_000)
    accrual = accrue(pay_world, 30_000)
    person = make_person(
        f"syn-pay-try-{len(capabilities)}-{capabilities[-1]}", capabilities, pay_world.at
    )
    error = _refused(
        lambda: payments.record_payment(
            context_for(person, pay_world.at),
            key=uuid.uuid4(),
            employee_id=pay_world.employee.pk,
            cash_account_id=pay_world.salary.pk,
            allocations=[(accrual.pk, lcu(1_000))],
        )
    )
    assert error.code is ErrorCode.FORBIDDEN
    assert accruals.figures(accrual).paid == 0


def test_only_approved_accruals_of_the_same_person_are_paid(pay_world: PayWorld) -> None:
    pay_world.fund(100_000)
    draft = draft_accrual(pay_world, 30_000)
    other_period = staff.add_period(
        pay_world.authority(),
        employee_id=pay_world.other.pk,
        start=date(2026, 10, 1),
        end=date(2026, 10, 31),
    )
    others = accrue(pay_world, 30_000, period=other_period)
    for target in (draft, others):
        error = _refused(
            lambda target=target: payments.record_payment(
                pay_world.ctx(pay_world.payer),
                key=uuid.uuid4(),
                employee_id=pay_world.employee.pk,
                cash_account_id=pay_world.salary.pk,
                allocations=[(target.pk, lcu(1_000))],
            )
        )
        assert error.code is ErrorCode.INVALID_VALUE
    assert PayPayment.objects.count() == 0


def test_nobody_records_a_payment_of_their_own_pay(pay_world: PayWorld) -> None:
    pay_world.fund(100_000)
    linked = staff.create_employee(
        pay_world.authority(),
        staff_code="SYN-EMP-PAYER",
        label="SYN Staff Payer",
        person_id=pay_world.payer.pk,
    )
    period = staff.add_period(
        pay_world.authority(),
        employee_id=linked.pk,
        start=date(2026, 10, 1),
        end=date(2026, 10, 31),
    )
    accrual = accrue(pay_world, 30_000, period=period)
    error = _refused(
        lambda: payments.record_payment(
            pay_world.ctx(pay_world.payer),
            key=uuid.uuid4(),
            employee_id=linked.pk,
            cash_account_id=pay_world.salary.pk,
            allocations=[(accrual.pk, lcu(1_000))],
        )
    )
    assert error.code is ErrorCode.FORBIDDEN


def test_a_future_payment_date_is_refused(pay_world: PayWorld) -> None:
    pay_world.fund(100_000)
    accrual = accrue(pay_world, 30_000)
    error = _refused(
        lambda: payments.record_payment(
            pay_world.ctx(pay_world.payer),
            key=uuid.uuid4(),
            employee_id=pay_world.employee.pk,
            cash_account_id=pay_world.salary.pk,
            allocations=[(accrual.pk, lcu(1_000))],
            paid_date=pay_world.at.date() + timedelta(days=1),
        )
    )
    assert error.code is ErrorCode.INVALID_VALUE


def test_the_same_key_replays_the_payment_once(pay_world: PayWorld) -> None:
    pay_world.fund(100_000)
    accrual = accrue(pay_world, 30_000)
    key = uuid.uuid4()
    pay(pay_world, accrual, 20_000, key=key)
    assert pay(pay_world, accrual, 20_000, key=key).replayed
    assert accruals.figures(accrual).paid == 20_000
    assert PayPayment.objects.count() == 1


def test_reversing_a_payment_restores_what_is_due(pay_world: PayWorld) -> None:
    pay_world.fund(100_000)
    accrual = accrue(pay_world, 30_000)
    pay(pay_world, accrual, 20_000)
    record = PayPayment.objects.get()
    reviewer = make_person(
        "syn-pay-reverser",
        ["payroll.read", "payroll.pay", "cash.full", "audit.read"],
        pay_world.at,
    )
    reverse_document(
        context_for(reviewer, pay_world.at),
        key=uuid.uuid4(),
        document_id=record.document_id,
        reason="SYN recorded against the wrong month",
    )
    figures = accruals.figures(accrual)
    assert (figures.paid, figures.due, figures.state) == (0, 30_000, "unpaid")
    assert balance("payroll_payable") == -30_000 and balance("payroll_expense") == 30_000
    assert cash.recorded_balance(pay_world.salary) == 100_000
    history = payments.payment_history(pay_world.authority(pay_world.payer), accrual)
    assert [payments.is_reversed_line(line) for line in history] == [True]


def test_a_salary_payment_is_not_reversed_without_cash_full(pay_world: PayWorld) -> None:
    pay_world.fund(100_000)
    accrual = accrue(pay_world, 30_000)
    pay(pay_world, accrual, 20_000)
    record = PayPayment.objects.get()
    reviewer = make_person(
        "syn-pay-reverser-nofull", ["payroll.read", "payroll.pay", "audit.read"], pay_world.at
    )
    error = _refused(
        lambda: reverse_document(
            context_for(reviewer, pay_world.at),
            key=uuid.uuid4(),
            document_id=record.document_id,
            reason="SYN try",
        )
    )
    assert error.code is ErrorCode.FORBIDDEN
    assert accruals.figures(accrual).paid == 20_000


def test_an_accrual_with_an_allocated_payment_is_not_reversed(pay_world: PayWorld) -> None:
    """The ledger refuses DEPENDENT_POSTINGS while a payment is allocated to the accrual."""
    pay_world.fund(100_000)
    accrual = accrue(pay_world, 30_000)
    pay(pay_world, accrual, 20_000)
    reviewer = make_person(
        "syn-pay-reviewer-dep", ["payroll.read", "payroll.approve", "audit.read"], pay_world.at
    )
    assert accrual.posted_document is not None
    error = _refused(
        lambda: reverse_document(
            context_for(reviewer, pay_world.at),
            key=uuid.uuid4(),
            document_id=accrual.posted_document.pk,
            reason="SYN try",
        )
    )
    assert error.code is ErrorCode.DEPENDENT_POSTINGS
    shown = without_identifiers(error.message)
    assert "200" not in shown and "300" not in shown
    assert balance("payroll_expense") == 30_000


def test_pay_payments_and_their_lines_are_append_only(pay_world: PayWorld) -> None:
    pay_world.fund(100_000)
    accrual = accrue(pay_world, 30_000)
    pay(pay_world, accrual, 20_000)
    for statement in (
        "UPDATE clinic_people_paypayment SET amount_minor = 1",
        "DELETE FROM clinic_people_paypayment",
        "UPDATE clinic_people_paypaymentline SET amount_minor = 1",
        "DELETE FROM clinic_people_paypaymentline",
    ):
        with pytest.raises(ProgrammingError, match="permission denied"):
            _raw(statement)
    assert PayPayment.objects.get().amount_minor == 20_000


def test_the_database_refuses_lines_that_do_not_add_up(pay_world: PayWorld) -> None:
    pay_world.fund(100_000)
    accrual = accrue(pay_world, 30_000)
    pay(pay_world, accrual, 20_000)
    record = PayPayment.objects.get()
    november = accrue(pay_world, 10_000, period=pay_world.november)
    with pytest.raises(IntegrityError, match="add up"):
        _line_then_check(record, november)
    assert PayPaymentLine.objects.count() == 1


def _raw(statement: str) -> None:
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute(statement)


def _line_then_check(record: PayPayment, accrual: PayAccrual) -> None:
    with transaction.atomic(), connection.cursor() as cursor:
        PayPaymentLine.objects.create(pay_payment=record, accrual=accrual, amount_minor=1)
        cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")


def test_a_payment_is_never_posted_before_the_approval_it_pays(pay_world: PayWorld) -> None:
    """Gate G08-09: a payment dated before its accrual would be an advance (D08-13)."""
    pay_world.fund(100_000)
    draft = draft_accrual(pay_world, 30_000)
    accruals.approve(
        pay_world.ctx(pay_world.approver),
        key=uuid.uuid4(),
        accrual_id=draft.pk,
        version=draft.version,
        posting_date=pay_world.at.date(),
    )
    error = _refused(
        lambda: payments.record_payment(
            pay_world.ctx(pay_world.payer),
            key=uuid.uuid4(),
            employee_id=draft.employee_id,
            cash_account_id=pay_world.salary.pk,
            allocations=[(draft.pk, lcu(1_000))],
            posting_date=pay_world.at.date() - timedelta(days=1),
        )
    )
    assert error.code is ErrorCode.INVALID_VALUE and "posting_date" in error.field_errors
    assert not PayPayment.objects.exists()
