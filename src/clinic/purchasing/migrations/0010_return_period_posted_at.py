"""S06 return-line guard after the root's gate round 2 (decision record D06-25, Z4).

The function of migration 0009 is replaced (CREATE OR REPLACE), built from its text, so that
text stays the reverse. The date a return was recorded is the clinic-local date of its
document's ``posted_at`` (the instant it was posted), not its ``posting_date``, which a direct
command call may set to an earlier day of an open period. The clinic's zone is read from the
configuration row, as the journal guard reads its currency.
"""

from __future__ import annotations

import importlib

from django.db import migrations

from clinic.operations.dbguards import sql

OLD: str = importlib.import_module("clinic.purchasing.migrations.0009_return_period_recorded").NEW
_BEFORE = """(SELECT d.posting_date
                                           FROM clinic_operations_posteddocument d
                                           WHERE d.id = r.document_id)"""
_AFTER = """(SELECT (d.posted_at AT TIME ZONE z.time_zone)::date
                                           FROM clinic_operations_posteddocument d,
                                               clinic_operations_clinicconfig z
                                           WHERE d.id = r.document_id AND z.singleton)"""
if OLD.count(_BEFORE) != 1:
    raise RuntimeError("Guard text not found once.")
NEW = OLD.replace(_BEFORE, _AFTER)


class Migration(migrations.Migration):
    dependencies = [
        ("clinic_purchasing", "0009_return_period_recorded"),
        ("clinic_operations", "0004_posting_guards"),
    ]
    operations = [sql(NEW, OLD)]
