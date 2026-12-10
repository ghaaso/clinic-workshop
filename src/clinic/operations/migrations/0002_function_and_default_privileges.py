"""Privileges before the first database function (gate remainder G00-10, S02).

PostgreSQL grants EXECUTE on every new function to PUBLIC. The immutable-row guards and
deferred checks S02 adds are functions, so before any of them exists this migration revokes
EXECUTE from PUBLIC on functions the migrator creates (now and by default later) and restates
the runtime role's table and sequence defaults FOR ROLE the migrator, instead of relying on the
role that happens to run the migration, and revokes TEMPORARY on the database from PUBLIC and
the runtime role (review R1: a temporary table could shadow a table a guard reads). Trigger
functions fire without the invoker holding
EXECUTE (the privilege is checked when the trigger is created), so the runtime role is granted
nothing on them; a test proves inserts still work and that the role cannot call them.

Depends on nothing beyond operations 0001; every S02 migration that creates a function depends
on this one.
"""

from __future__ import annotations

from typing import Any

from django.conf import settings
from django.db import migrations


def _roles(schema_editor: Any) -> tuple[str, str]:
    quote = schema_editor.connection.ops.quote_name
    with schema_editor.connection.cursor() as cursor:
        cursor.execute("SELECT current_user")
        migrator = cursor.fetchone()[0]
    runtime = settings.DATABASES["default"]["USER"]
    if runtime == migrator:
        raise RuntimeError("Migrations must run as the migrator role, not the runtime role.")
    return str(quote(migrator)), str(quote(runtime))


def restrict(apps: Any, schema_editor: Any) -> None:
    migrator, runtime = _roles(schema_editor)
    quote = schema_editor.connection.ops.quote_name
    statements = [
        # Functions: nobody but the owner may call what the migrator creates.
        "REVOKE EXECUTE ON ALL FUNCTIONS IN SCHEMA public FROM PUBLIC",
        f"ALTER DEFAULT PRIVILEGES FOR ROLE {migrator} REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC",
        # Tables and sequences: the runtime role's defaults stated for the migrator explicitly.
        f"ALTER DEFAULT PRIVILEGES FOR ROLE {migrator} IN SCHEMA public "
        f"GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO {runtime}",
        f"ALTER DEFAULT PRIVILEGES FOR ROLE {migrator} IN SCHEMA public "
        f"GRANT USAGE, SELECT ON SEQUENCES TO {runtime}",
    ]
    with schema_editor.connection.cursor() as cursor:
        for statement in statements:
            cursor.execute(statement)
        # No temporary tables for the runtime role: a temporary table could shadow a table a
        # guard reads (review R1). The migrator owns the database, so it can revoke this.
        cursor.execute("SELECT current_database()")
        database = quote(cursor.fetchone()[0])
        cursor.execute(f"REVOKE TEMPORARY ON DATABASE {database} FROM PUBLIC, {runtime}")
        # A role that does not own the database gets only a WARNING from REVOKE and nothing
        # changes, so the result is checked rather than assumed (root gate G02-14).
        cursor.execute(
            "SELECT has_database_privilege(%s, current_database(), 'TEMPORARY')",
            [settings.DATABASES["default"]["USER"]],
        )
        if cursor.fetchone()[0]:
            raise RuntimeError(
                "The runtime role can still create temporary tables; run this migration as "
                "the database owner."
            )


def relax(apps: Any, schema_editor: Any) -> None:
    migrator, _runtime = _roles(schema_editor)
    quote = schema_editor.connection.ops.quote_name
    with schema_editor.connection.cursor() as cursor:
        cursor.execute("SELECT current_database()")
        # Back to PostgreSQL's default: TEMPORARY through PUBLIC, nothing granted directly.
        cursor.execute(f"GRANT TEMPORARY ON DATABASE {quote(cursor.fetchone()[0])} TO PUBLIC")
        cursor.execute(
            f"ALTER DEFAULT PRIVILEGES FOR ROLE {migrator} GRANT EXECUTE ON FUNCTIONS TO PUBLIC"
        )


class Migration(migrations.Migration):
    dependencies = [("clinic_operations", "0001_initial")]
    operations = [migrations.RunPython(restrict, relax, elidable=False)]
