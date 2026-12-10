"""SQL building blocks for the S02 guard migrations (immutable rows, narrowed grants).

Used only by migrations. The SQL a migration emitted must never change once applied anywhere:
change a guard through a new migration and, if this module must change, keep the old
behaviour for existing callers.

Errors raised by guards start with "clinic:" and use SQLSTATE 23001 (restrict_violation) for a
refused change of a posted row, 23514 (check_violation) for a broken ledger invariant; both
reach Python as ``django.db.IntegrityError``.
"""

from __future__ import annotations

from typing import Any

from django.conf import settings
from django.db import migrations

# pg_temp last: an unqualified table name in a guard can never resolve to a temporary table the
# calling session created (review R1). The runtime role also has no TEMPORARY privilege
# (operations 0002). Changed in place on 3 November 2026 before any S02 migration was applied
# outside this branch's own databases.
SEARCH_PATH = "SET search_path = pg_catalog, public, pg_temp"

# One function for every append-only table: any UPDATE or DELETE is refused.
REFUSE_CHANGE_FUNCTION = f"""
CREATE FUNCTION clinic_refuse_change() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
BEGIN
    RAISE EXCEPTION 'clinic: % rows are append-only; % refused', TG_TABLE_NAME, TG_OP
        USING ERRCODE = 'restrict_violation';
END
$$;
"""
DROP_REFUSE_CHANGE_FUNCTION = "DROP FUNCTION clinic_refuse_change();"


def refuse_change_trigger(table: str) -> tuple[str, str]:
    """Forward and reverse SQL attaching the append-only guard to ``table``."""
    name = f"{table}_append_only"
    forward = (
        f"CREATE TRIGGER {name} BEFORE UPDATE OR DELETE ON {table} "
        "FOR EACH ROW EXECUTE FUNCTION clinic_refuse_change();"
    )
    return forward, f"DROP TRIGGER {name} ON {table};"


def _runtime_role(schema_editor: Any) -> str:
    return str(schema_editor.connection.ops.quote_name(settings.DATABASES["default"]["USER"]))


def narrow_runtime(table: str, *, keep_update: bool = False) -> migrations.RunPython:
    """Revoke DELETE (and UPDATE unless ``keep_update``) on ``table`` from the runtime role.

    UPDATE is kept where the runtime must lock rows with SELECT ... FOR UPDATE or FOR SHARE
    (PostgreSQL requires the UPDATE privilege for row locks); a trigger then refuses the update
    itself.
    """
    privileges = "DELETE, TRUNCATE" if keep_update else "UPDATE, DELETE, TRUNCATE"
    restored = "DELETE" if keep_update else "UPDATE, DELETE"

    def forward(apps: Any, schema_editor: Any) -> None:
        with schema_editor.connection.cursor() as cursor:
            cursor.execute(f"REVOKE {privileges} ON {table} FROM {_runtime_role(schema_editor)}")

    def backward(apps: Any, schema_editor: Any) -> None:
        with schema_editor.connection.cursor() as cursor:
            cursor.execute(f"GRANT {restored} ON {table} TO {_runtime_role(schema_editor)}")

    return migrations.RunPython(forward, backward, elidable=False)


def grant_execute(signature: str) -> migrations.RunPython:
    """Let the runtime role call one helper function that a trigger function calls.

    Trigger functions themselves fire without EXECUTE, but a function they call is checked
    against the invoking role. Only read-and-raise check helpers are granted this way.
    """

    def forward(apps: Any, schema_editor: Any) -> None:
        with schema_editor.connection.cursor() as cursor:
            cursor.execute(
                f"GRANT EXECUTE ON FUNCTION {signature} TO {_runtime_role(schema_editor)}"
            )

    def backward(apps: Any, schema_editor: Any) -> None:
        with schema_editor.connection.cursor() as cursor:
            cursor.execute(
                f"REVOKE EXECUTE ON FUNCTION {signature} FROM {_runtime_role(schema_editor)}"
            )

    return migrations.RunPython(forward, backward, elidable=False)


def sql(forward: str, backward: str) -> migrations.RunSQL:
    return migrations.RunSQL(forward, backward, elidable=False)
