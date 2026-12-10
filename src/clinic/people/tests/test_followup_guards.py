"""G08-27: the staff record's link-once guard (migration 0014) covers every column.

Migration 0012's guard named the columns that must stay unchanged, so a column added later could
have been changed together with the one allowed link. Migration 0014 compares the whole row
without ``person_id``. These tests go around ``staff.link_person`` (querysets and raw SQL), so
the database is what refuses; the added-column and migration tests commit (``committed_db``)
because the schema owner's connection must see the rows.
"""

from __future__ import annotations

import importlib
import uuid
from datetime import timedelta
from typing import Any

import pytest
from django.conf import settings
from django.db import IntegrityError, connection, connections, transaction
from django.db.backends.base.base import BaseDatabaseWrapper
from django.db.migrations.executor import MigrationExecutor
from psycopg import sql as pg

from clinic.identity.testing import Clock
from clinic.operations.testing import random_tag
from clinic.people.models import Employee
from clinic.people.testing import PayWorld, build_pay_world

LINKED_ONCE = "linked once"
APP = "clinic_people"
BEFORE, AFTER = "0013_pay_opening_lines", "0014_link_once_every_column"
_MIGRATION = importlib.import_module(f"clinic.people.migrations.{AFTER}")


def _body(function_sql: str) -> str:
    """The text between the dollar quotes, as ``pg_proc.prosrc`` stores it."""
    return function_sql.split("$$")[1]


def _stored_body(on: BaseDatabaseWrapper) -> str:
    with on.cursor() as cursor:
        cursor.execute(
            "SELECT prosrc FROM pg_proc WHERE proname = 'clinic_people_employee_link_once'"
        )
        (source,) = cursor.fetchone()
    return str(source)


def _refused(statement: pg.Composable, params: list[Any]) -> None:
    with pytest.raises(IntegrityError, match=LINKED_ONCE), transaction.atomic():
        with connection.cursor() as cursor:
            cursor.execute(statement, params)


@pytest.mark.django_db
def test_the_guard_names_no_column_and_the_reverse_is_0012s_text() -> None:
    stored = _stored_body(connection)
    assert stored == _body(_MIGRATION.LINK_ONCE_EVERY_COLUMN)
    for column in ("staff_code", "label", "created_at", "created_by_id", "NEW.id"):
        assert column not in stored, column
    old = importlib.import_module("clinic.people.migrations.0012_link_once")
    assert _body(_MIGRATION.LINK_ONCE_0012) == _body(old.LINK_ONCE)


@pytest.mark.django_db
def test_a_link_from_empty_still_works_and_nothing_else_changes(pay_world: PayWorld) -> None:
    record = pay_world.employee
    assert record.person_id is None
    Employee.objects.filter(pk=record.pk).update(person=pay_world.approver)
    record.refresh_from_db()
    assert record.person_id == pay_world.approver.pk
    # Once linked, the link neither changes nor goes away.
    with pytest.raises(IntegrityError, match=LINKED_ONCE), transaction.atomic():
        Employee.objects.filter(pk=record.pk).update(person=pay_world.payer)
    with pytest.raises(IntegrityError, match=LINKED_ONCE), transaction.atomic():
        Employee.objects.filter(pk=record.pk).update(person=None)


COLUMNS = ("staff_code", "label", "created_at", "created_by_id", "id")


def _replacement(column: str, world: PayWorld) -> object:
    """A valid new value for ``column`` (the synthetic-only check would refuse others first)."""
    record = world.other
    values: dict[str, object] = {
        "staff_code": f"SYN-EMP-C-{random_tag(6)}",
        "label": f"SYN Changed {random_tag(6)}",
        "created_at": record.created_at + timedelta(seconds=1),
        "created_by_id": world.approver.pk,
        "id": uuid.uuid4(),
    }
    return values[column]


@pytest.mark.django_db
@pytest.mark.parametrize("column", COLUMNS)
def test_every_other_column_is_refused_alone_and_with_the_link(
    column: str, pay_world: PayWorld
) -> None:
    record = pay_world.other
    value = _replacement(column, pay_world)
    name = pg.Identifier(column)
    alone = pg.SQL("UPDATE clinic_people_employee SET {} = %s WHERE id = %s").format(name)
    _refused(alone, [value, record.pk])
    linked = pg.SQL(
        "UPDATE clinic_people_employee SET {} = %s, person_id = %s WHERE id = %s"
    ).format(name)
    _refused(linked, [value, pay_world.payer.pk, record.pk])
    with pytest.raises(IntegrityError, match=LINKED_ONCE), transaction.atomic():
        Employee.objects.filter(pk=record.pk).update(**{column: value}, person=pay_world.payer)
    record.refresh_from_db()
    assert record.person_id is None


@pytest.fixture
def committed_record(committed_db: None, frozen_clock: Clock) -> PayWorld:
    return build_pay_world(frozen_clock.now())


def test_a_column_added_later_is_guarded_too(committed_record: PayWorld) -> None:
    """A column added by the schema owner (inside a transaction that is rolled back) cannot be
    changed together with the link, and the link alone still works with it present."""
    world = committed_record
    migrator = connections[settings.MIGRATION_DATABASE_ALIAS]
    record = world.employee.pk
    with transaction.atomic(using=migrator.alias), migrator.cursor() as cursor:
        cursor.execute(
            "ALTER TABLE clinic_people_employee ADD COLUMN syn_extra text NOT NULL DEFAULT 'a'"
        )
        for sql, params in (
            ("UPDATE clinic_people_employee SET syn_extra = 'b' WHERE id = %s", [record]),
            (
                "UPDATE clinic_people_employee SET syn_extra = 'b', person_id = %s WHERE id = %s",
                [world.payer.pk, record],
            ),
        ):
            with pytest.raises(IntegrityError, match=LINKED_ONCE):
                with transaction.atomic(using=migrator.alias):
                    cursor.execute(sql, params)
        cursor.execute(
            "UPDATE clinic_people_employee SET person_id = %s WHERE id = %s",
            [world.payer.pk, record],
        )
        cursor.execute(
            "SELECT person_id, syn_extra FROM clinic_people_employee WHERE id = %s", [record]
        )
        assert cursor.fetchone() == (world.payer.pk, "a")
        transaction.set_rollback(True, using=migrator.alias)
    with migrator.cursor() as cursor:
        cursor.execute(
            "SELECT count(*) FROM information_schema.columns "
            "WHERE table_name = 'clinic_people_employee' AND column_name = 'syn_extra'"
        )
        assert cursor.fetchone() == (0,)
    assert Employee.objects.get(pk=record).person_id is None


def test_a_record_is_not_deleted_by_the_schema_owner(committed_record: PayWorld) -> None:
    migrator = connections[settings.MIGRATION_DATABASE_ALIAS]
    with pytest.raises(IntegrityError, match=LINKED_ONCE):
        with transaction.atomic(using=migrator.alias), migrator.cursor() as cursor:
            cursor.execute(
                "DELETE FROM clinic_people_employee WHERE id = %s", [committed_record.other.pk]
            )
    assert Employee.objects.filter(pk=committed_record.other.pk).exists()


def test_the_migration_reverses_and_applies_again(committed_record: PayWorld) -> None:
    """Back to 0013 restores 0012's function text exactly, which lets a column added later change
    with the link; forward to 0014 closes that again."""
    world = committed_record
    migrator = connections[settings.MIGRATION_DATABASE_ALIAS]
    old = importlib.import_module("clinic.people.migrations.0012_link_once")

    def added_column_changes_with_link() -> bool:
        with transaction.atomic(using=migrator.alias), migrator.cursor() as cursor:
            cursor.execute(
                "ALTER TABLE clinic_people_employee ADD COLUMN syn_extra text NOT NULL DEFAULT 'a'"
            )
            try:
                with transaction.atomic(using=migrator.alias):
                    cursor.execute(
                        "UPDATE clinic_people_employee SET syn_extra = 'b', person_id = %s "
                        "WHERE id = %s",
                        [world.payer.pk, world.employee.pk],
                    )
                allowed = True
            except IntegrityError:
                allowed = False
            transaction.set_rollback(True, using=migrator.alias)
        return allowed

    executor = MigrationExecutor(migrator)
    try:
        executor.migrate([(APP, BEFORE)])
        assert _stored_body(migrator) == _body(old.LINK_ONCE)
        assert added_column_changes_with_link()
    finally:
        # Back to the latest migration of the app, not to AFTER: going back to BEFORE also
        # reversed every later migration, and leaving the worker's database at AFTER made the
        # tests of a later migration fail when they ran after this one (root fix, 11 November).
        executor = MigrationExecutor(migrator)
        executor.migrate(executor.loader.graph.leaf_nodes(APP))
    assert _stored_body(migrator) == _body(_MIGRATION.LINK_ONCE_EVERY_COLUMN)
    assert not added_column_changes_with_link()
    assert (APP, AFTER) in MigrationExecutor(migrator).loader.applied_migrations
