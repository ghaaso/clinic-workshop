"""S08 follow-up G08-27: the staff record's link-once guard compares every column, not a list.

Migration 0012's ``clinic_people_employee_link_once()`` allowed an UPDATE only when the person
link went from empty to an account and five named columns were unchanged, so a column added to
``clinic_people_employee`` later would have been changeable together with the link. This
replaces the function body (CREATE OR REPLACE; the trigger is unchanged) with a comparison of the
whole row without ``person_id`` (``to_jsonb(NEW) - 'person_id'``), so every column, present or
added later, must stay as it was. The behaviour is otherwise the same: the one allowed change is
``person_id`` from NULL to a value, every other UPDATE and every DELETE is refused with the same
message. The reverse restores migration 0012's function text exactly. Decision record D08-23.

The other append-only guards on people tables (migrations 0002, 0006 and 0013) attach the plain
``clinic_refuse_change()`` trigger, which refuses every UPDATE and DELETE and names no column, so
they need no change here.
"""

from __future__ import annotations

import importlib

from django.db import migrations

from clinic.operations.dbguards import SEARCH_PATH, sql

_LINK_ONCE = importlib.import_module("clinic.people.migrations.0012_link_once")
_START = _LINK_ONCE.LINK_ONCE.index("CREATE FUNCTION clinic_people_employee_link_once()")
_END = _LINK_ONCE.LINK_ONCE.index("$$;", _START) + 3
LINK_ONCE_0012 = _LINK_ONCE.LINK_ONCE[_START:_END].replace(
    "CREATE FUNCTION", "CREATE OR REPLACE FUNCTION", 1
)
if LINK_ONCE_0012.count("NEW.staff_code = OLD.staff_code") != 1:
    raise RuntimeError("Guard text not found once.")

LINK_ONCE_EVERY_COLUMN = f"""
CREATE OR REPLACE FUNCTION clinic_people_employee_link_once() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
BEGIN
    IF TG_OP = 'UPDATE' AND OLD.person_id IS NULL AND NEW.person_id IS NOT NULL
        AND (to_jsonb(NEW) - 'person_id') = (to_jsonb(OLD) - 'person_id') THEN
        RETURN NEW;
    END IF;
    RAISE EXCEPTION 'clinic: % rows are append-only; % refused (a person is linked once)',
        TG_TABLE_NAME, TG_OP USING ERRCODE = 'restrict_violation';
END
$$;"""


class Migration(migrations.Migration):
    dependencies = [("clinic_people", "0013_pay_opening_lines")]

    operations = [sql(LINK_ONCE_EVERY_COLUMN, LINK_ONCE_0012)]
