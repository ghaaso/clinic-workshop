"""Empty-schema bootstrap: privileges for the runtime role; creates no tables.

Runs as the migrator (schema owner). Every table the migrator creates afterwards grants the
runtime role SELECT/INSERT/UPDATE/DELETE only: no DDL, TRUNCATE or migration-history writes.
Every module's first migration depends on this one (docs/application/conventions.md);
Django contrib apps added later are ordered after it through ``run_before``.
"""

from __future__ import annotations

from typing import Any

from django.apps import apps as global_apps
from django.conf import settings
from django.db import migrations

CONTRIB_FIRST_MIGRATIONS = [
    ("contenttypes", "0001_initial"),
    ("auth", "0001_initial"),
    ("sessions", "0001_initial"),
    ("admin", "0001_initial"),
]


def _runtime_role(schema_editor: Any) -> str:
    runtime = settings.DATABASES["default"]["USER"]
    with schema_editor.connection.cursor() as cursor:
        cursor.execute("SELECT current_user")
        current = cursor.fetchone()[0]
        cursor.execute(
            "SELECT rolsuper, rolcreaterole, rolcreatedb FROM pg_roles WHERE rolname = %s",
            [runtime],
        )
        row = cursor.fetchone()
    if row is None:
        raise RuntimeError(f"Runtime role {runtime!r} does not exist; provision it first.")
    if runtime == current:
        raise RuntimeError("Migrations must run as the migrator role, not the runtime role.")
    if any(row):
        raise RuntimeError(f"Runtime role {runtime!r} must not have superuser/createrole/createdb.")
    return str(schema_editor.connection.ops.quote_name(runtime))


def grant_runtime(apps: Any, schema_editor: Any) -> None:
    role = _runtime_role(schema_editor)
    statements = [
        "REVOKE CREATE ON SCHEMA public FROM PUBLIC",
        f"GRANT USAGE ON SCHEMA public TO {role}",
        "ALTER DEFAULT PRIVILEGES IN SCHEMA public "
        f"GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO {role}",
        f"ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO {role}",
        f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {role}",
        f"GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO {role}",
        f"REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON django_migrations FROM {role}",
    ]
    with schema_editor.connection.cursor() as cursor:
        for statement in statements:
            cursor.execute(statement)


def revoke_runtime(apps: Any, schema_editor: Any) -> None:
    role = _runtime_role(schema_editor)
    statements = [
        "ALTER DEFAULT PRIVILEGES IN SCHEMA public "
        f"REVOKE SELECT, INSERT, UPDATE, DELETE ON TABLES FROM {role}",
        f"ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE USAGE, SELECT ON SEQUENCES FROM {role}",
        f"REVOKE SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public FROM {role}",
        f"REVOKE USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public FROM {role}",
    ]
    with schema_editor.connection.cursor() as cursor:
        for statement in statements:
            cursor.execute(statement)


class Migration(migrations.Migration):
    initial = True
    dependencies = []  # the root of every module's migration graph
    run_before = [
        (label, name)
        for label, name in CONTRIB_FIRST_MIGRATIONS
        if global_apps.is_installed(f"django.contrib.{label}")
    ]
    operations = [migrations.RunPython(grant_runtime, revoke_runtime, elidable=False)]
