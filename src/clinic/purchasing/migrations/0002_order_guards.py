"""Database guards for the purchasing records S03 adds.

Order events and return-policy versions are append-only: the runtime role loses UPDATE, DELETE
and TRUNCATE, and a trigger refuses any change for every role (the S02 guard function). A new
policy is a new version; history is never edited.
"""

from __future__ import annotations

from django.db import migrations

from clinic.operations.dbguards import narrow_runtime, refuse_change_trigger, sql

APPEND_ONLY = ["clinic_purchasing_orderevent", "clinic_purchasing_returnpolicyversion"]


class Migration(migrations.Migration):
    dependencies = [
        ("clinic_purchasing", "0001_initial"),
        ("clinic_operations", "0005_review_guards"),
    ]
    operations = [
        *(sql(*refuse_change_trigger(table)) for table in APPEND_ONLY),
        *(narrow_runtime(table) for table in APPEND_ONLY),
    ]
