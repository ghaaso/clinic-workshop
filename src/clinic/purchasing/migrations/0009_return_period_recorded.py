"""S06 return-line guard after the root's gate round 1 (decision record D06-25, gate G06-14).

The function of migration 0008 is replaced (CREATE OR REPLACE), built from its text, so that
text stays the reverse: a line is within a confirmed return period only if the goods went back
by the deadline and the return was posted by then, so a back-dated dispatch date alone does not
make a late entry count as in time (the later of the dispatch date and the return document's
posting date is compared with the deadline).
"""

from __future__ import annotations

import importlib

from django.db import migrations

from clinic.operations.dbguards import sql

OLD: str = importlib.import_module(
    "clinic.purchasing.migrations.0008_supplier_return_guard_review"
).NEW
_BEFORE = "OR NEW.within_period IS DISTINCT FROM (r.dispatch_date <= NEW.deadline) THEN"
_AFTER = """OR NEW.within_period IS DISTINCT FROM (
                GREATEST(r.dispatch_date, (SELECT d.posting_date
                                           FROM clinic_operations_posteddocument d
                                           WHERE d.id = r.document_id)) <= NEW.deadline) THEN"""
if OLD.count(_BEFORE) != 1:
    raise RuntimeError("Guard text not found once.")
NEW = OLD.replace(_BEFORE, _AFTER)


class Migration(migrations.Migration):
    dependencies = [("clinic_purchasing", "0008_supplier_return_guard_review")]
    operations = [sql(NEW, OLD)]
