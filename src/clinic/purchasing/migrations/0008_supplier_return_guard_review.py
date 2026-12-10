"""S06 return-line guard tightened after review round 1 (S06 decision record D06-12, D06-17).

The function of migration 0007 is replaced (CREATE OR REPLACE), built from its earlier text, so
the earlier text stays the reverse:

- Goods go back on or after the day they were delivered: a dispatch dated before the delivery
  is refused (review R2; a backdated dispatch would also make the period look kept).
- A confirmed policy that lists eligible items is not applied: the system cannot tell which
  items free text covers, so the line records no policy, no deadline and needs evidence, as the
  service does (review R8).
"""

from __future__ import annotations

import importlib

from django.db import migrations

from clinic.operations.dbguards import sql

NAME = "clinic_supplier_return_line_guard"
_SOURCE: str = importlib.import_module(
    "clinic.purchasing.migrations.0007_supplier_return_guards"
).FUNCTIONS
_START = _SOURCE.index(f"CREATE FUNCTION {NAME}()")
OLD = _SOURCE[_START : _SOURCE.index("$$;", _START) + 3].replace(
    "CREATE FUNCTION", "CREATE OR REPLACE FUNCTION", 1
)


def _edit(text: str, *pairs: tuple[str, str]) -> str:
    for old, new in pairs:
        if text.count(old) != 1:
            raise RuntimeError(f"Guard text not found once: {old[:60]!r}")
        text = text.replace(old, new)
    return text


NEW = _edit(
    OLD,
    (
        """    SELECT * INTO p FROM clinic_purchasing_returnpolicyversion""",
        """    IF r.dispatch_date < c.delivery_date THEN
        RAISE EXCEPTION 'clinic: goods go back on or after the day they were delivered'
            USING ERRCODE = 'check_violation';
    END IF;
    SELECT * INTO p FROM clinic_purchasing_returnpolicyversion""",
    ),
    (
        """    IF p.id IS NOT NULL AND p.status = 'confirmed' THEN""",
        """    IF p.id IS NOT NULL AND p.status = 'confirmed' AND COALESCE(p.duration_days, 0) > 0
        AND btrim(p.eligible_items) = '' THEN""",
    ),
)


class Migration(migrations.Migration):
    dependencies = [("clinic_purchasing", "0007_supplier_return_guards")]
    operations = [sql(NEW, OLD)]
