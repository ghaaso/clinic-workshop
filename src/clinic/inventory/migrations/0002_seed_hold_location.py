"""Seed the virtual HOLD location (structural, not clinic data). The usable pharmacy location
is configured by the clinic in Settings, never guessed."""

from typing import Any

from django.db import migrations


def seed(apps: Any, schema_editor: Any) -> None:
    apps.get_model("clinic_inventory", "Location").objects.using(
        schema_editor.connection.alias
    ).get_or_create(
        code_key="hold",
        defaults={"code": "HOLD", "name": "Held stock (virtual)", "kind": "hold"},
    )


def unseed(apps: Any, schema_editor: Any) -> None:
    apps.get_model("clinic_inventory", "Location").objects.using(
        schema_editor.connection.alias
    ).filter(code_key="hold").delete()


class Migration(migrations.Migration):
    dependencies = [("clinic_inventory", "0001_initial")]
    operations = [migrations.RunPython(seed, unseed)]
