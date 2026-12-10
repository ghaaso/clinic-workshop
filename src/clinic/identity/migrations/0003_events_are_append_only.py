"""The runtime role may add and read identity events but never change or delete them.

Default privileges grant the runtime role SELECT, INSERT, UPDATE and DELETE on every table
the migrator creates; this narrows the event table to SELECT and INSERT. The role name comes
from the validated settings and is quoted with the backend's quote_name.
"""

from typing import Any

from django.conf import settings
from django.db import migrations


def _role(schema_editor: Any) -> str:
    return str(schema_editor.connection.ops.quote_name(settings.DATABASES["default"]["USER"]))


def narrow(apps: Any, schema_editor: Any) -> None:
    table = schema_editor.connection.ops.quote_name("clinic_identity_identityevent")
    with schema_editor.connection.cursor() as cursor:
        cursor.execute(f"REVOKE UPDATE, DELETE, TRUNCATE ON {table} FROM {_role(schema_editor)}")


def widen(apps: Any, schema_editor: Any) -> None:
    table = schema_editor.connection.ops.quote_name("clinic_identity_identityevent")
    with schema_editor.connection.cursor() as cursor:
        cursor.execute(f"GRANT UPDATE, DELETE ON {table} TO {_role(schema_editor)}")


class Migration(migrations.Migration):
    dependencies = [("clinic_identity", "0002_seed_capabilities")]
    operations = [migrations.RunPython(narrow, widen, elidable=False)]
