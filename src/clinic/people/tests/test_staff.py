"""S08 staff records and pay periods: synthetic only, append-only, no overlap, restricted."""

from __future__ import annotations

from datetime import date

import pytest
from django.db import IntegrityError, ProgrammingError, connection, transaction

from clinic.finance.testing import make_person
from clinic.identity.permissions import Authority
from clinic.operations.models import AuditEvent
from clinic.people import staff
from clinic.people.models import Employee, PayPeriod
from clinic.people.testing import PayWorld
from clinic.shared.errors import ClinicError, ErrorCode

pytestmark = pytest.mark.django_db


def test_only_synthetic_staff_records_are_accepted_by_the_service_and_the_database(
    pay_world: PayWorld,
) -> None:
    authority = pay_world.authority()
    with pytest.raises(ClinicError) as refused:
        staff.create_employee(authority, staff_code="EMP-7", label="SYN Staff C")
    assert refused.value.code is ErrorCode.INVALID_VALUE
    with pytest.raises(ClinicError):
        staff.create_employee(authority, staff_code="SYN-EMP-C", label="Real Looking Name")
    with pytest.raises(IntegrityError), transaction.atomic():
        Employee.objects.create(
            staff_code="EMP-8", label="Someone", created_at=pay_world.at, created_by=pay_world.maker
        )


def test_staff_records_state_no_role_and_no_headcount() -> None:
    names = {field.name for field in Employee._meta.get_fields()}
    assert names == {"id", "staff_code", "label", "person", "created_at", "created_by", "periods"}


def test_periods_of_one_person_do_not_overlap_but_another_person_may_share_dates(
    pay_world: PayWorld,
) -> None:
    authority = pay_world.authority()
    with pytest.raises(ClinicError) as overlap:
        staff.add_period(
            authority,
            employee_id=pay_world.employee.pk,
            start=date(2026, 10, 15),
            end=date(2026, 11, 14),
        )
    assert overlap.value.code is ErrorCode.INVALID_VALUE
    staff.add_period(
        authority, employee_id=pay_world.other.pk, start=date(2026, 10, 15), end=date(2026, 11, 14)
    )
    # The database refuses it too, whatever the service does.
    with pytest.raises(IntegrityError), transaction.atomic():
        PayPeriod.objects.create(
            employee=pay_world.employee,
            start=date(2026, 10, 31),
            end=date(2026, 11, 1),
            created_at=pay_world.at,
            created_by=pay_world.maker,
        )
    with pytest.raises(ClinicError):
        staff.add_period(
            authority,
            employee_id=pay_world.other.pk,
            start=date(2026, 12, 2),
            end=date(2026, 12, 1),
        )


def test_staff_records_and_periods_are_append_only(pay_world: PayWorld) -> None:
    with pytest.raises(IntegrityError), transaction.atomic():
        Employee.objects.filter(pk=pay_world.employee.pk).update(label="SYN Renamed")
    # The runtime role has no UPDATE on periods at all (narrowed), and the trigger backs it up.
    with pytest.raises(ProgrammingError), transaction.atomic():
        PayPeriod.objects.filter(pk=pay_world.october.pk).update(end=date(2026, 10, 30))
    with pytest.raises(ProgrammingError), transaction.atomic(), connection.cursor() as cursor:
        cursor.execute("DELETE FROM clinic_people_payperiod")


@pytest.mark.parametrize(
    "capabilities",
    [
        [],
        ["payroll.read"],
        ["payroll.write"],
        ["user.manage", "clinic.configure", "audit.read", "report.finance", "cash.full"],
    ],
)
def test_staff_changes_need_payroll_read_and_write(
    pay_world: PayWorld, capabilities: list[str]
) -> None:
    person = make_person(f"syn-staff-{len(capabilities)}", capabilities, pay_world.at)
    authority = Authority(person, mfa_verified=True, at=pay_world.at)
    with pytest.raises(ClinicError) as refused:
        staff.create_employee(authority, staff_code="SYN-EMP-X", label="SYN Staff X")
    assert refused.value.code is ErrorCode.FORBIDDEN
    with pytest.raises(ClinicError):
        staff.add_period(
            authority, employee_id=pay_world.other.pk, start=date(2027, 1, 1), end=date(2027, 1, 2)
        )
    if "payroll.read" not in capabilities:
        with pytest.raises(ClinicError):
            staff.employees(authority)


def test_staff_events_are_restricted_and_carry_identifiers_only(pay_world: PayWorld) -> None:
    events = AuditEvent.objects.filter(action__startswith="people.")
    assert events.count() == 4  # two staff records, two periods
    for event in events:
        assert event.classification == "restricted"
        assert set(event.change) <= {"employee", "period"}
        assert pay_world.employee.label not in str(event.change)


def test_an_account_links_to_at_most_one_staff_record(pay_world: PayWorld) -> None:
    authority = pay_world.authority()
    linked = staff.create_employee(
        authority, staff_code="SYN-EMP-L", label="SYN Staff L", person_id=pay_world.payer.pk
    )
    assert linked.person == pay_world.payer
    with pytest.raises(ClinicError):
        staff.create_employee(
            authority, staff_code="SYN-EMP-M", label="SYN Staff M", person_id=pay_world.payer.pk
        )


def test_a_staff_record_is_linked_to_its_person_once_and_the_own_pay_rules_follow(
    pay_world: PayWorld,
) -> None:
    """Gate G08-07: a record created before its person had an account is linked later, once;
    from then on that person cannot prepare, approve or pay it."""
    from clinic.people.testing import approve, draft_accrual

    record = pay_world.employee
    assert record.person_id is None
    staff.link_person(pay_world.authority(), employee_id=record.pk, person_id=pay_world.approver.pk)
    record.refresh_from_db()
    assert record.person_id == pay_world.approver.pk
    draft = draft_accrual(pay_world, 10_000)
    with pytest.raises(ClinicError) as refused:
        approve(pay_world, draft)
    assert refused.value.code is ErrorCode.FORBIDDEN
    with pytest.raises(ClinicError) as again:
        staff.link_person(
            pay_world.authority(), employee_id=record.pk, person_id=pay_world.payer.pk
        )
    assert again.value.code is ErrorCode.INVALID_VALUE
    # The database allows the one link and nothing else.
    with pytest.raises(IntegrityError, match="linked once"), transaction.atomic():
        Employee.objects.filter(pk=record.pk).update(person=pay_world.payer)
    with pytest.raises(IntegrityError, match="linked once"), transaction.atomic():
        Employee.objects.filter(pk=record.pk).update(person=None)
    other = pay_world.other
    with pytest.raises(IntegrityError, match="linked once"), transaction.atomic():
        Employee.objects.filter(pk=other.pk).update(person=pay_world.payer, label="SYN Changed")
    assert AuditEvent.objects.filter(action="people.employee.link").count() == 1


def test_a_person_with_an_open_draft_of_the_record_is_not_linked(pay_world: PayWorld) -> None:
    from clinic.people.testing import draft_accrual

    draft_accrual(pay_world, 10_000)
    with pytest.raises(ClinicError) as refused:
        staff.link_person(
            pay_world.authority(), employee_id=pay_world.employee.pk, person_id=pay_world.maker.pk
        )
    assert refused.value.code is ErrorCode.INVALID_VALUE
