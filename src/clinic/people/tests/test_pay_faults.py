"""S08 fault injection (T13): a failure at any checkpoint an S08 command passes rolls the whole
command back, its key stays free, and the same command then posts normally; a closed period
refuses every S08 posting.

The checkpoints each command passes are found by running it once with a recording hook inside
a transaction that is then rolled back, so the list cannot drift from the code.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import date
from typing import Any

import pytest
from django.db import transaction

from clinic.finance.models import (
    Allocation,
    Journal,
    JournalLine,
    Obligation,
    Payment,
    Settlement,
)
from clinic.finance.testing import make_person
from clinic.identity.permissions import Authority
from clinic.operations import faults, periods
from clinic.operations.models import AuditEvent, DocumentCounter, OperationRecord, PostedDocument
from clinic.operations.reversal import reverse_document
from clinic.operations.testing import context_for, lcu, random_tag
from clinic.people import accruals, payments
from clinic.people.models import PayAccrual, PayPayment, PayPaymentLine
from clinic.people.testing import PayWorld, accrue, balance, correct, draft_accrual, pay
from clinic.shared.errors import ClinicError, ErrorCode

pytestmark = pytest.mark.django_db

COUNTED = (
    PostedDocument, Journal, JournalLine, Obligation, Settlement, Allocation, Payment,
    PayPayment, PayPaymentLine, OperationRecord, DocumentCounter,
)  # fmt: skip


def counts() -> dict[str, Any]:
    found: dict[str, Any] = {model.__name__: model.objects.count() for model in COUNTED}
    found["audit ok"] = AuditEvent.objects.filter(outcome="ok").count()
    found["posted accruals"] = PayAccrual.objects.filter(status="posted").count()
    return found


class Rollback(Exception):
    pass


def reached(command: Callable[[uuid.UUID], Any]) -> list[str]:
    names: list[str] = []
    try:
        with transaction.atomic(), faults.inject(names.append):
            command(uuid.uuid4())
            raise Rollback
    except Rollback:
        pass
    return names


def _reviewer(world: PayWorld) -> Any:
    return make_person(
        f"syn-fault-reviewer-{random_tag(6)}",
        ["payroll.read", "payroll.approve", "payroll.pay", "cash.full", "audit.read"],
        world.at,
    )


def commands(world: PayWorld) -> dict[str, Callable[[uuid.UUID], Any]]:
    """Every S08 posting command, and the generic reversal of each S08 document type, ready to
    run once against a funded world with one paid accrual and one draft of each kind."""
    world.fund(100_000)
    paid = accrue(world, 30_000)
    pay(world, paid, 10_000)
    original = draft_accrual(world, 20_000, period=world.november)
    increase = accruals.start_correction(
        world.authority(world.maker), accrual_id=paid.pk, base=lcu(31_000), reason="SYN raise"
    )
    unpaid = accrue(
        world, 5_000, period=_period(world, world.other, date(2026, 10, 1), date(2026, 10, 31))
    )
    reduction = accruals.start_correction(
        world.authority(world.maker), accrual_id=unpaid.pk, base=lcu(4_000), reason="SYN fix"
    )
    payment = PayPayment.objects.get()
    raised = correct(
        world,
        accrue(
            world,
            6_000,
            period=_period(world, world.employee, date(2026, 9, 1), date(2026, 9, 30)),
        ),
        7_000,
    )
    lowered = correct(
        world,
        accrue(
            world, 8_000, period=_period(world, world.other, date(2026, 9, 1), date(2026, 9, 30))
        ),
        6_500,
    )
    reviewer = _reviewer(world)

    def approve(draft: PayAccrual) -> Callable[[uuid.UUID], Any]:
        return lambda key: accruals.approve(
            world.ctx(world.approver), key=key, accrual_id=draft.pk, version=draft.version
        )

    return {
        "approve original": approve(original),
        "approve increase": approve(increase),
        "approve reduction": approve(reduction),
        "payment": lambda key: payments.record_payment(
            world.ctx(world.payer),
            key=key,
            employee_id=paid.employee_id,
            cash_account_id=world.salary.pk,
            allocations=[(paid.pk, lcu(5_000))],
        ),
        "reverse payment": lambda key: reverse_document(
            context_for(reviewer, world.at),
            key=key,
            document_id=payment.document_id,
            reason="SYN undo",
        ),
        "reverse unpaid accrual": lambda key: reverse_document(
            context_for(reviewer, world.at),
            key=key,
            document_id=_document(unpaid),
            reason="SYN undo",
        ),
        # Gate G08-03: a correction's reversal has its own path (an increase's obligation; a
        # reduction's settlement and its pay_reduction allocations are released).
        "reverse increase": lambda key: reverse_document(
            context_for(reviewer, world.at), key=key, document_id=_document(raised), reason="SYN"
        ),
        "reverse reduction": lambda key: reverse_document(
            context_for(reviewer, world.at), key=key, document_id=_document(lowered), reason="SYN"
        ),
    }


def _period(world: PayWorld, employee: Any, start: date, end: date) -> Any:
    from clinic.people import staff

    return staff.add_period(world.authority(), employee_id=employee.pk, start=start, end=end)


def _document(accrual: PayAccrual) -> uuid.UUID:
    accrual.refresh_from_db()
    assert accrual.posted_document_id is not None
    return accrual.posted_document_id


NAMES = (
    "approve original",
    "approve increase",
    "approve reduction",
    "payment",
    "reverse payment",
    "reverse unpaid accrual",
    "reverse increase",
    "reverse reduction",
)


@pytest.mark.parametrize("name", NAMES)
def test_a_fault_at_any_checkpoint_of_an_s08_command_leaves_no_trace(
    name: str, pay_world: PayWorld
) -> None:
    command = commands(pay_world)[name]
    checkpoints = reached(command)
    assert checkpoints, "the command passes at least one checkpoint"
    if name.startswith("approve"):
        assert "after_pay_accrual" in checkpoints
    if name == "payment":
        assert "after_pay_payment" in checkpoints
    before = counts()
    expense = balance("payroll_expense")
    for checkpoint in sorted(set(checkpoints)):
        key = uuid.uuid4()
        with pytest.raises(faults.InjectedFault), faults.inject(faults.fail_at(checkpoint)):
            command(key)
        assert counts() == before, checkpoint
        assert balance("payroll_expense") == expense, checkpoint
        assert not OperationRecord.objects.filter(pk=key).exists(), checkpoint
    final = uuid.uuid4()
    outcome = command(final)
    assert OperationRecord.objects.filter(pk=final).exists()
    assert outcome.document_number


def test_a_closed_period_refuses_every_s08_posting(pay_world: PayWorld) -> None:
    built = commands(pay_world)
    closer = make_person("syn-pay-closer", ["cash.close"], pay_world.at)
    periods.close_period(
        Authority(closer, mfa_verified=True, at=pay_world.at),
        through=date(2026, 11, 2),
        reason="SYN month end",
    )
    yesterday = date(2026, 11, 2)
    draft = PayAccrual.objects.filter(status="draft", corrects__isnull=True).get()
    with pytest.raises(ClinicError) as refused:
        accruals.approve(
            pay_world.ctx(pay_world.approver),
            key=uuid.uuid4(),
            accrual_id=draft.pk,
            version=draft.version,
            posting_date=yesterday,
        )
    assert refused.value.code is ErrorCode.PERIOD_CLOSED
    # An original with something due, chosen deterministically: `.first()` over UUID keys could
    # pick a posted correction version, which the payment refuses before the period check
    # (root fix-up at the S08 merge, 4 November 2026).
    paid = (
        PayAccrual.objects.filter(
            status="posted", employee=pay_world.employee, corrects__isnull=True
        )
        .order_by("created_at")
        .first()
    )
    assert paid is not None
    with pytest.raises(ClinicError) as refused:
        payments.record_payment(
            pay_world.ctx(pay_world.payer),
            key=uuid.uuid4(),
            employee_id=paid.employee_id,
            cash_account_id=pay_world.salary.pk,
            allocations=[(paid.pk, lcu(1_000))],
            posting_date=yesterday,
        )
    assert refused.value.code is ErrorCode.PERIOD_CLOSED
    for correction in PayAccrual.objects.filter(status="draft", corrects__isnull=False):
        with pytest.raises(ClinicError) as refused:
            accruals.approve(
                pay_world.ctx(pay_world.approver),
                key=uuid.uuid4(),
                accrual_id=correction.pk,
                version=correction.version,
                posting_date=yesterday,
            )
        assert refused.value.code is ErrorCode.PERIOD_CLOSED
    assert set(built) == set(NAMES)
