"""Staff records and pay periods (S08, first part). Configuration, not postings: nothing here
writes a journal, so these are plain audited transactions rather than kernel commands.

A staff record holds a staff code, a label and an optional link to a named account. It never
states a role, a contract or how many people work at the clinic (AGENTS.md). Until the owner
authorizes real staff records from the server console (``manage.py real_data on staff-records``,
D11-18) only synthetic codes and labels are accepted, here and by a database trigger (D08-02,
people 0015). The privacy rules of S08 are the same in both states.
"""

from __future__ import annotations

import uuid
from datetime import date
from typing import Final

from django.db import transaction

from clinic.identity.models import User
from clinic.identity.permissions import Authority
from clinic.operations import cutoffs, realdata
from clinic.operations.models import AuditEvent
from clinic.people import access
from clinic.people.models import Employee, PayAccrual, PayPeriod
from clinic.shared.errors import ClinicError, ErrorCode

REFUSED_UNTIL_AUTHORIZED: Final = (
    "Only synthetic staff records can be added until the clinic authorizes real staff records: "
    "a code starting SYN- and a label starting SYN."
)


def synthetic_only() -> bool:
    """D08-02 as amended (D11-18): true until the owner turns the staff-records scope on."""
    return not realdata.allowed(realdata.STAFF_RECORDS)


def invalid(message: str, field: str | None = None, next_action: str = "") -> ClinicError:
    return ClinicError(
        ErrorCode.INVALID_VALUE,
        message,
        field_errors={field: [message]} if field else None,
        suggested_next_action=next_action,
    )


def clean(text: str, limit: int, field: str) -> str:
    cleaned = " ".join((text or "").split())
    if len(cleaned) > limit:
        raise invalid(f"At most {limit} characters.", field)
    return cleaned


def _synthetic(code: str, label: str) -> bool:
    return code.startswith("SYN-") and (label.startswith("SYN ") or label.startswith("SYN-"))


def actor(authority: Authority) -> User:
    """The signed-in person (``require`` has already refused anonymous callers)."""
    if authority.user is None:
        raise access.not_found()
    return authority.user


def audit(authority: Authority, action: str, change: dict[str, str]) -> None:
    """A restricted audit event with identifiers only: never an amount or a label."""
    AuditEvent.objects.create(
        at=authority.at,
        action=action,
        outcome="ok",
        classification="restricted",
        actor=authority.user,
        change=change,
    )


def create_employee(
    authority: Authority, *, staff_code: str, label: str, person_id: uuid.UUID | str | None = None
) -> Employee:
    access.require(authority, access.WRITE)
    code = clean(staff_code, 32, "staff_code")
    name = clean(label, 120, "label")
    if not code or not name:
        raise invalid("Enter the staff code and label.", "staff_code" if not code else "label")
    if not _synthetic(code, name) and synthetic_only():
        raise invalid(REFUSED_UNTIL_AUTHORIZED, "staff_code")
    person = None
    if person_id:
        person = User.objects.filter(pk=person_id, is_active=True).first()
        if person is None:
            raise invalid("Choose one of the listed accounts.", "person")
    with transaction.atomic():
        if Employee.objects.filter(staff_code=code).exists():
            raise invalid("That staff code is already used.", "staff_code")
        if person is not None and Employee.objects.filter(person=person).exists():
            raise invalid("That account is already linked to a staff record.", "person")
        employee = Employee.objects.create(
            staff_code=code,
            label=name,
            person=person,
            created_at=authority.at,
            created_by=actor(authority),
        )
        audit(authority, "people.employee.create", {"employee": str(employee.pk)})
    return employee


def link_person(
    authority: Authority, *, employee_id: uuid.UUID | str, person_id: uuid.UUID | str
) -> Employee:
    """Link a staff record created without an account to its person, once (gate G08-07). The
    own-pay rules (D08-08, D08-20) cover a record from the moment it is linked; a link is never
    changed or removed (migration 0012). Refused while the person has an open draft of that
    record's pay, which they could otherwise have prepared for themselves."""
    access.require(authority, access.WRITE)
    person = User.objects.filter(pk=person_id, is_active=True).first()
    if person is None:
        raise invalid("Choose one of the listed accounts.", "person")
    with transaction.atomic():
        found = Employee.objects.select_for_update(no_key=True).filter(pk=employee_id).first()
        if found is None:
            raise access.not_found()
        if found.person_id is not None:
            raise invalid("This staff record is already linked; a link does not change.", "person")
        if Employee.objects.filter(person=person).exists():
            raise invalid("That account is already linked to a staff record.", "person")
        if PayAccrual.objects.filter(employee=found, created_by=person, status="draft").exists():
            raise invalid(
                "That person has an open draft of this record's pay; it is abandoned first.",
                "person",
            )
        Employee.objects.filter(pk=found.pk).update(person=person)
        found.person = person
        audit(authority, "people.employee.link", {"employee": str(found.pk)})
    return found


def add_period(
    authority: Authority, *, employee_id: uuid.UUID | str, start: date, end: date
) -> PayPeriod:
    """A pay period of one employee (start and end included). Periods of one employee do not
    overlap (D08-03, PROPOSED under Q-09: the clinic has not said how long a period is)."""
    access.require(authority, access.WRITE)
    if end < start:
        raise invalid("The period ends before it starts.", "end")
    with transaction.atomic():
        employee = Employee.objects.select_for_update(no_key=True).filter(pk=employee_id).first()
        if employee is None:
            raise access.not_found()
        overlapping = PayPeriod.objects.filter(employee=employee, start__lte=end, end__gte=start)
        if overlapping.exists():
            raise invalid("This period overlaps one already recorded for this person.", "start")
        # A period running across a standing pay opening's cutoff could never be accrued (its
        # start is in the opening) and would block the days after it (G10-20, D08-25;
        # review round 1, R1-3).
        opening = cutoffs.opening_cutoff("employee", employee.pk)
        if opening is not None and start <= opening.cutoff_date < end:
            raise invalid(
                f"This period runs across the opening unpaid pay's cutoff "
                f"{opening.cutoff_date}; start it on the day after.",
                "start",
            )
        period = PayPeriod.objects.create(
            employee=employee,
            start=start,
            end=end,
            created_at=authority.at,
            created_by=actor(authority),
        )
        audit(
            authority,
            "people.period.add",
            {"employee": str(employee.pk), "period": str(period.pk)},
        )
    return period


def employees(authority: Authority) -> list[Employee]:
    access.require(authority)
    return list(Employee.objects.select_related("person").order_by("staff_code"))


def employee(authority: Authority, employee_id: uuid.UUID | str) -> Employee:
    access.require(authority)
    found = Employee.objects.filter(pk=employee_id).first()
    if found is None:
        raise access.not_found()
    return found
