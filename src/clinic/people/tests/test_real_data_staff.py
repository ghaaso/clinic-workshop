"""Staff records with the owner's real-data authorization (D08-02 as amended, D11-18).

Off (the default, and every other S08 test): only a code starting SYN- and a label starting SYN
are accepted, by the service and by the database trigger of migration 0015, for the runtime
role too. On (the staff-records scope only): a real code and label are accepted; the privacy
rules do not change. Revoked: new real records are refused again; nothing stored is deleted or
hidden.

"EXAMPLE-A", "EXAMPLE-B" and "Example Staff One" are invented, real-looking values without the
SYN token; they are not clinic data. The tests that turn the scope on commit (``committed_db``);
the fixture removes what they add.
"""

from __future__ import annotations

import uuid
from datetime import datetime

import pytest
from django.conf import settings
from django.db import IntegrityError, connection, connections, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import Client

from clinic.identity.models import User
from clinic.identity.permissions import Authority
from clinic.identity.testing import Clock, enrol, sign_in_client
from clinic.imports import staging
from clinic.imports.testing import make_person
from clinic.operations import realdata
from clinic.operations.models import AuditEvent
from clinic.operations.testing import authorize_real_data, random_tag, without_identifiers
from clinic.people import staff
from clinic.people.models import Employee
from clinic.people.views import StaffForm, access_notice
from clinic.shared.errors import ClinicError

APP, BEFORE, AFTER = (
    "clinic_people",
    "0014_link_once_every_column",
    "0015_staff_synthetic_unless_authorized",
)
REAL_LABEL = "Example Staff One"
REFUSED_BY_DATABASE = "needs a code starting SYN- and a label starting SYN until the owner"


def _writer(at: datetime) -> User:
    return make_person(f"syn-pay-writer-{random_tag()}", ["payroll.read", "payroll.write"], at)


def _insert(code: str, label: str, by: User) -> None:
    """A raw insert of a staff record by the runtime role (the web's database user)."""
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute(
            "INSERT INTO clinic_people_employee (id, staff_code, label, created_at, created_by_id) "
            "VALUES (%s, %s, %s, now(), %s)",
            [uuid.uuid4(), code, label, by.pk],
        )


# --- off: exactly as before -------------------------------------------------------------------


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("code", "label"),
    [("EXAMPLE-A", REAL_LABEL), ("SYN-EXAMPLE-A", REAL_LABEL), ("EXAMPLE-A", "SYN Staff One")],
)
def test_off_a_real_looking_record_is_refused_by_the_service_and_the_database(
    frozen_clock: Clock, code: str, label: str
) -> None:
    writer = _writer(frozen_clock.now())
    authority = Authority(writer, mfa_verified=True, at=frozen_clock.now())
    before = Employee.objects.count()
    with pytest.raises(ClinicError, match="Only synthetic staff records"):
        staff.create_employee(authority, staff_code=code, label=label)
    with pytest.raises(IntegrityError, match=REFUSED_BY_DATABASE):
        _insert(code, label, writer)
    assert Employee.objects.count() == before
    assert staff.synthetic_only()
    # A synthetic record is still accepted, both ways.
    staff.create_employee(authority, staff_code=f"SYN-{random_tag()}", label="SYN Staff One")
    _insert(f"SYN-{random_tag()}", "SYN-Staff Two", writer)


@pytest.mark.django_db
def test_off_the_pay_screens_say_synthetic() -> None:
    assert "synthetic (SYN-)" in access_notice()
    assert StaffForm().fields["staff_code"].label == "Staff code (SYN-...)"


# --- on ---------------------------------------------------------------------------------------


@pytest.fixture
def real_staff(committed_db: None, frozen_clock: Clock) -> User:
    writer = _writer(frozen_clock.now())
    authorize_real_data(realdata.STAFF_RECORDS)
    return writer


def test_on_a_real_record_is_accepted_and_the_privacy_rules_hold(
    real_staff: User, frozen_clock: Clock, password: str
) -> None:
    authority = Authority(real_staff, mfa_verified=True, at=frozen_clock.now())
    made = staff.create_employee(authority, staff_code="EXAMPLE-A", label=REAL_LABEL)
    _insert("EXAMPLE-B", "Example Staff Two", real_staff)
    assert {e.staff_code for e in staff.employees(authority)} >= {"EXAMPLE-A", "EXAMPLE-B"}
    assert "real staff records are authorized" in access_notice()
    assert StaffForm().fields["staff_code"].label == "Staff code"
    # Privacy (S08) is unchanged: the audit event carries identifiers only, never the label...
    event = AuditEvent.objects.get(action="people.employee.create", change__employee=str(made.pk))
    assert event.classification == "restricted"
    assert REAL_LABEL not in without_identifiers(str(event.change))
    # ...and a signed-in person without the payroll permissions does not see the record.
    outsider = make_person(f"syn-outsider-{random_tag()}", ["stock.read"], frozen_clock.now())
    outsider.set_password(password)
    outsider.must_change_password = False
    outsider.save()
    enrol(outsider, frozen_clock.now())
    client: Client = sign_in_client(outsider, password, frozen_clock)
    page = client.get("/pay/staff/")
    assert page.status_code in (403, 404)
    assert REAL_LABEL not in page.content.decode()


def test_on_the_staff_scope_does_not_open_opening_imports(real_staff: User) -> None:
    assert staging.synthetic_only()
    with pytest.raises(IntegrityError, match="starts with SYN- until the owner authorizes"):
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute(
                "INSERT INTO clinic_imports_columnmapping (id, source_code, version, target, "
                "columns, date_format, source_form, created_by_id, created_at) VALUES (%s, "
                "'STOCK-SHEET', 1, 'stock', '{}'::jsonb, 'YYYY-MM-DD', 'invented', %s, now())",
                [uuid.uuid4(), real_staff.pk],
            )


def test_revoking_refuses_new_real_records_and_keeps_the_stored_ones(
    real_staff: User, frozen_clock: Clock
) -> None:
    authority = Authority(real_staff, mfa_verified=True, at=frozen_clock.now())
    made = staff.create_employee(authority, staff_code="EXAMPLE-A", label=REAL_LABEL)
    authorize_real_data(realdata.STAFF_RECORDS, on=False)
    with pytest.raises(ClinicError, match="Only synthetic staff records"):
        staff.create_employee(authority, staff_code="EXAMPLE-B", label="Example Staff Two")
    with pytest.raises(IntegrityError, match=REFUSED_BY_DATABASE):
        _insert("EXAMPLE-C", "Example Staff Three", real_staff)
    # Nothing stored is deleted or hidden; the record keeps working (a pay period is added).
    assert made.pk in {e.pk for e in staff.employees(authority)}
    staff.add_period(
        authority,
        employee_id=made.pk,
        start=frozen_clock.now().date(),
        end=frozen_clock.now().date(),
    )


def test_the_migration_reverses_and_applies_again(committed_db: None, frozen_clock: Clock) -> None:
    """Back to 0014 restores 0001's check constraint (only synthetic records exist, so it
    applies); forward to 0015 restores the trigger. With a real record stored, going back fails
    and changes nothing."""
    writer = _writer(frozen_clock.now())
    migrator = connections[settings.MIGRATION_DATABASE_ALIAS]
    try:
        MigrationExecutor(migrator).migrate([(APP, BEFORE)])
        with pytest.raises(IntegrityError, match="people_employee_synthetic_only"):
            _insert("EXAMPLE-A", REAL_LABEL, writer)
    finally:
        # the app's latest migration (AFTER today), so a later migration is never left reversed
        latest = MigrationExecutor(migrator)
        latest.migrate(latest.loader.graph.leaf_nodes(APP))
    with pytest.raises(IntegrityError, match=REFUSED_BY_DATABASE):
        _insert("EXAMPLE-A", REAL_LABEL, writer)
    authorize_real_data(realdata.STAFF_RECORDS)
    _insert("EXAMPLE-A", REAL_LABEL, writer)
    with pytest.raises(IntegrityError):
        MigrationExecutor(migrator).migrate([(APP, BEFORE)])
    assert (APP, AFTER) in MigrationExecutor(migrator).loader.applied_migrations
