"""The owner's authorization of real data, per scope (D11-18).

Until the owner authorizes it, the opening importer (S10, D10-05) and the staff records (S08,
D08-02) accept synthetic data only. The authorization is a row of
``clinic_operations_realdataauthorization``, one per change, append-only:

- The runtime role (every web request) may only SELECT it: INSERT, UPDATE, DELETE and TRUNCATE
  are revoked, so no screen, API or code path of the web process can turn a scope on or off,
  whatever its bugs. The migrator role (the schema owner, whose credentials the web process
  must not hold, D00-16) writes it from the server console (``manage.py real_data``).
- A trigger refuses any UPDATE or DELETE, so the history of who authorized what stays whole.
- ``clinic_real_data_allowed(scope)`` answers whether the scope's latest row is "on"; a scope
  without a row is off, so a freshly migrated or restored database without such a row is off.
  The guards of people 0015 and imports 0009 call it as the inserting role (no SECURITY
  DEFINER), so the runtime role is granted EXECUTE on it and SELECT on the table, nothing more.
"""

from __future__ import annotations

from typing import Any

from django.db import migrations, models

from clinic.operations.dbguards import (
    SEARCH_PATH,
    _runtime_role,
    grant_execute,
    refuse_change_trigger,
    sql,
)

TABLE = "clinic_operations_realdataauthorization"

ALLOWED = f"""
CREATE FUNCTION clinic_real_data_allowed(wanted text) RETURNS boolean
LANGUAGE sql STABLE {SEARCH_PATH} AS $$
    SELECT coalesce(
        (SELECT a.state = 'on' FROM {TABLE} a WHERE a.scope = wanted ORDER BY a.id DESC LIMIT 1),
        false
    )
$$;
"""
DROP_ALLOWED = "DROP FUNCTION clinic_real_data_allowed(text);"


def _read_only(apps: Any, schema_editor: Any) -> None:
    with schema_editor.connection.cursor() as cursor:
        cursor.execute(
            f"REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON {TABLE} "
            f"FROM {_runtime_role(schema_editor)}"
        )


def _nothing(apps: Any, schema_editor: Any) -> None:
    """The table is dropped by the reverse of CreateModel, with its grants."""


class Migration(migrations.Migration):
    dependencies = [("clinic_operations", "0006_lines_within_their_command")]

    operations = [
        migrations.CreateModel(
            name="RealDataAuthorization",
            fields=[
                ("id", models.BigAutoField(primary_key=True, serialize=False)),
                (
                    "scope",
                    models.CharField(
                        choices=[
                            ("opening_imports", "opening imports"),
                            ("staff_records", "staff and pay records"),
                        ],
                        max_length=24,
                    ),
                ),
                ("state", models.CharField(choices=[("on", "on"), ("off", "off")], max_length=3)),
                ("at", models.DateTimeField()),
                ("authorized_by", models.CharField(max_length=120)),
                ("reason", models.CharField(max_length=300)),
                ("console_user", models.CharField(blank=True, max_length=64)),
            ],
            options={
                "indexes": [
                    models.Index(fields=["scope", "id"], name="operations_realdata_latest")
                ],
                "constraints": [
                    models.CheckConstraint(
                        condition=models.Q(("scope__in", ["opening_imports", "staff_records"])),
                        name="operations_realdata_scope",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(("state__in", ["on", "off"])),
                        name="operations_realdata_state",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            models.Q(("authorized_by", ""), _negated=True),
                            models.Q(("reason", ""), _negated=True),
                        ),
                        name="operations_realdata_said",
                    ),
                ],
            },
        ),
        sql(*refuse_change_trigger(TABLE)),
        migrations.RunPython(_read_only, _nothing, elidable=False),
        sql(ALLOWED, DROP_ALLOWED),
        grant_execute("clinic_real_data_allowed(text)"),
    ]
