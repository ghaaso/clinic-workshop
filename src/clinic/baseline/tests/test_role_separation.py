"""Separate runtime and migration roles from the start (S00; operations-and-costs.md).

These tests run as the runtime role on the default alias against the migrated test database.
"""

import pytest
from django.apps import apps
from django.conf import settings
from django.db import DatabaseError, connections, transaction

pytestmark = pytest.mark.django_db(databases=["default", "migrator"])


def _scalar(alias: str, sql: str) -> object:
    with connections[alias].cursor() as cursor:
        cursor.execute(sql)
        return cursor.fetchone()[0]


def test_aliases_use_distinct_non_superuser_roles() -> None:
    runtime = _scalar("default", "SELECT current_user")
    migrator = _scalar("migrator", "SELECT current_user")
    assert runtime == settings.DATABASES["default"]["USER"]
    assert migrator == settings.DATABASES["migrator"]["USER"]
    assert runtime != migrator
    assert (
        _scalar(
            "default",
            "SELECT rolsuper OR rolcreaterole OR rolcreatedb FROM pg_roles"
            " WHERE rolname = current_user",
        )
        is False
    )
    assert (
        _scalar("migrator", "SELECT rolsuper FROM pg_roles WHERE rolname = current_user") is False
    )


def test_server_is_postgresql_17() -> None:
    assert int(str(_scalar("default", "SHOW server_version_num"))) // 10000 == 17


def test_bootstrap_migration_is_applied_and_every_table_belongs_to_a_model() -> None:
    assert (
        _scalar(
            "default",
            "SELECT count(*) FROM django_migrations"
            " WHERE app = 'baseline' AND name = '0001_initial'",
        )
        == 1
    )
    tables = _scalar(
        "default",
        "SELECT array_agg(tablename::text ORDER BY tablename) FROM pg_tables"
        " WHERE schemaname = 'public'",
    )
    # The baseline creates no table itself; every table in the schema is an installed
    # model's (including automatic many-to-many tables) or Django's migration history.
    expected = {"django_migrations"}
    for model in apps.get_models(include_auto_created=True):
        expected.add(model._meta.db_table)
    assert set(tables) == expected  # type: ignore[call-overload]


@pytest.mark.parametrize(
    "statement",
    [
        "CREATE TABLE runtime_ddl_probe (id integer)",
        "CREATE SCHEMA runtime_ddl_probe",
        "INSERT INTO django_migrations (app, name, applied) VALUES ('probe', 'probe', now())",
        "DELETE FROM django_migrations",
        "TRUNCATE django_migrations",
        "ALTER TABLE django_migrations ADD COLUMN probe integer",
    ],
)
def test_runtime_role_cannot_change_schema_or_migration_history(statement: str) -> None:
    with (
        pytest.raises(DatabaseError, match=r"permission denied|must be owner"),
        transaction.atomic(using="default"),
    ):
        with connections["default"].cursor() as cursor:
            cursor.execute(statement)


def test_runtime_role_gets_dml_on_tables_the_migrator_creates() -> None:
    """Default privileges: a table a later migration creates is usable but not truncatable.

    Checked inside the migrator's (rolled back) test transaction, where the new table exists.
    """
    runtime = str(settings.DATABASES["default"]["USER"])
    with connections["migrator"].cursor() as cursor:
        cursor.execute("CREATE TABLE baseline_privilege_probe (id integer)")
        cursor.execute(
            "SELECT has_table_privilege("
            "%s, 'baseline_privilege_probe', 'SELECT,INSERT,UPDATE,DELETE'),"
            " has_table_privilege(%s, 'baseline_privilege_probe', 'TRUNCATE'),"
            " has_table_privilege(%s, 'baseline_privilege_probe', 'REFERENCES,TRIGGER')",
            [runtime, runtime, runtime],
        )
        assert cursor.fetchone() == (True, False, False)
