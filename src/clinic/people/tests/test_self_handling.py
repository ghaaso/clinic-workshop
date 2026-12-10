"""S08 review round 1, finding 2: nobody prepares or reverses a document of their own pay
(D08-08, D08-20), in the service and in the database.

The generic reversal had no own-record check, so a person linked to a staff record who held the
reversal capability could reverse a reduction of their own pay, or their own pay payment.
"""

from __future__ import annotations

import uuid
from datetime import date

import pytest
from django.db import IntegrityError, transaction

from clinic.finance.testing import make_person
from clinic.identity.models import User
from clinic.operations.models import PostedDocument
from clinic.operations.reversal import reverse_document
from clinic.operations.testing import context_for
from clinic.people import accruals, staff
from clinic.people.models import Employee, PayAccrual, PayPayment
from clinic.people.testing import PayWorld, accrue, correct, draft_accrual, pay
from clinic.shared.errors import ClinicError, ErrorCode

pytestmark = pytest.mark.django_db

ALL = ["payroll.read", "payroll.approve", "payroll.pay", "cash.full", "audit.read"]


def _linked(world: PayWorld, name: str) -> tuple[User, Employee, PayAccrual]:
    """A person holding every reversal grant, linked to a staff record with a posted accrual."""
    person = make_person(name, ALL, world.at)
    employee = staff.create_employee(
        world.authority(),
        staff_code=f"SYN-EMP-{name[-4:].upper()}",
        label=f"SYN Staff {name}",
        person_id=person.pk,
    )
    period = staff.add_period(
        world.authority(), employee_id=employee.pk, start=date(2026, 10, 1), end=date(2026, 10, 31)
    )
    return person, employee, accrue(world, 30_000, period=period)


def _reverse(world: PayWorld, person: User, document_id: uuid.UUID | None) -> ClinicError:
    assert document_id is not None
    with pytest.raises(ClinicError) as refused:
        reverse_document(
            context_for(person, world.at), key=uuid.uuid4(), document_id=document_id, reason="SYN"
        )
    return refused.value


def test_nobody_reverses_their_own_accrual_correction_or_payment(pay_world: PayWorld) -> None:
    pay_world.fund(100_000)
    person, _employee, original = _linked(pay_world, "syn-self-revr")
    pay(pay_world, original, 10_000)
    reduction = correct(pay_world, original, 25_000)
    payment = PayPayment.objects.get()
    # Gate G08-10: the original accrual (PAC) too, not only the correction and the payment.
    for document_id in (
        reduction.posted_document_id,
        payment.document_id,
        original.posted_document_id,
    ):
        refused = _reverse(pay_world, person, document_id)
        assert refused.code is ErrorCode.FORBIDDEN
        assert "own pay" in refused.message
    assert not PostedDocument.objects.filter(purpose="reverse").exists()
    other = make_person("syn-other-revr", ALL, pay_world.at)
    reverse_document(
        context_for(other, pay_world.at),
        key=uuid.uuid4(),
        document_id=reduction.posted_document_id,  # type: ignore[arg-type]
        reason="SYN posted in error",
    )
    assert accruals.figures(original).approved == 30_000


def test_the_database_refuses_a_reversal_of_ones_own_pay(pay_world: PayWorld) -> None:
    person, _employee, original = _linked(pay_world, "syn-self-dbrv")
    assert original.posted_document is not None
    with pytest.raises(IntegrityError, match="own pay"), transaction.atomic():
        PostedDocument.objects.create(
            number="REV-T00001",
            doc_type="reversal",
            classification="restricted",
            source_kind="document",
            source_id=original.posted_document.pk,
            purpose="reverse",
            reversal_of=original.posted_document,
            occurred_at=pay_world.at,
            posting_date=pay_world.at.date(),
            posted_at=pay_world.at,
            created_by=person,
            posted_by=person,
            policy_version="x",
            operation_key=uuid.uuid4(),
        )


def test_the_database_refuses_a_draft_of_ones_own_pay(pay_world: PayWorld) -> None:
    person, employee, _original = _linked(pay_world, "syn-self-dbdr")
    november = staff.add_period(
        pay_world.authority(),
        employee_id=employee.pk,
        start=date(2026, 11, 1),
        end=date(2026, 11, 30),
    )
    draft = draft_accrual(pay_world, 1_000, period=november)
    accruals.abandon(pay_world.authority(), draft.pk, draft.version, reason="SYN redo")
    draft.pk = uuid.uuid4()
    draft.status = "draft"
    draft.created_by = person
    draft.source_reference = "SYN-PAYSHEET-OWN"
    with pytest.raises(IntegrityError, match="their own pay"), transaction.atomic():
        draft.save(force_insert=True)


def test_an_accrual_or_correction_is_reversed_by_neither_its_maker_nor_its_approver(
    pay_world: PayWorld,
) -> None:
    """Gate G08-02: reversing a reduction raises what is due again, so it needs a second
    person; the maker and the approver are refused, a third holder may reverse."""
    original = accrue(pay_world, 30_000)
    reduction = correct(pay_world, original, 25_000)
    both = make_person("syn-maker-approver", ALL, pay_world.at)
    # The maker and the approver also receive every reversal grant (make_person adds grants).
    makers = [
        make_person(user.username, ALL, pay_world.at)
        for user in (pay_world.maker, pay_world.approver)
    ]
    for document_id in (reduction.posted_document_id, original.posted_document_id):
        for person in makers:
            refused = _reverse(pay_world, person, document_id)
            assert refused.code is ErrorCode.FORBIDDEN, refused
            assert "prepared or approved" in refused.message
    assert not PostedDocument.objects.filter(purpose="reverse").exists()
    reverse_document(
        context_for(both, pay_world.at),
        key=uuid.uuid4(),
        document_id=reduction.posted_document_id,  # type: ignore[arg-type]
        reason="SYN posted in error",
    )
    assert accruals.figures(original).approved == 30_000


def test_the_database_refuses_a_reversal_by_the_approver(pay_world: PayWorld) -> None:
    original = accrue(pay_world, 30_000)
    assert original.posted_document is not None
    with (
        pytest.raises(IntegrityError, match="neither its maker nor its approver"),
        transaction.atomic(),
    ):
        PostedDocument.objects.create(
            number="REV-T00002",
            doc_type="reversal",
            classification="restricted",
            source_kind="document",
            source_id=original.posted_document.pk,
            purpose="reverse",
            reversal_of=original.posted_document,
            occurred_at=pay_world.at,
            posting_date=pay_world.at.date(),
            posted_at=pay_world.at,
            created_by=pay_world.approver,
            posted_by=pay_world.approver,
            policy_version="x",
            operation_key=uuid.uuid4(),
        )
