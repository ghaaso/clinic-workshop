"""A staff record is synthetic unless the owner has authorized real staff records (D08-02 as
amended on 10 November 2026, D11-18).

Migration 0001's check constraint ``people_employee_synthetic_only`` (a code starting ``SYN-``,
a label starting ``SYN `` or ``SYN-``) could not read the owner's authorization, so it is
replaced by a trigger with the same test that also asks ``clinic_real_data_allowed`` (operations
0007) whether the ``staff_records`` scope is on. With the scope off, which it is on every
database until the owner runs ``manage.py real_data on staff-records`` on the host, the trigger
refuses exactly what the constraint refused, for every role that inserts (the runtime role
included; only the schema owner could disable it). With the scope on, a real code and label are
accepted. The trigger fires on INSERT and on an UPDATE of the code or the label, although the
link-once guard (0012, 0014) already refuses every such UPDATE.

Safe on existing rows: they all satisfied the constraint, and the trigger only checks rows as
they are written. The reverse drops the trigger and adds the constraint back; it fails, and
changes nothing, if a real staff record exists by then (such a record cannot be removed: staff
records are append-only), which is the intended answer.
"""

from __future__ import annotations

from django.db import migrations

from clinic.operations.dbguards import SEARCH_PATH, sql

GUARD = f"""
CREATE FUNCTION clinic_people_employee_synthetic() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
BEGIN
    IF NOT (left(NEW.staff_code, 4) = 'SYN-' AND left(NEW.label, 4) IN ('SYN ', 'SYN-'))
        AND NOT clinic_real_data_allowed('staff_records') THEN
        RAISE EXCEPTION 'clinic: a staff record needs a code starting SYN- and a label starting '
            'SYN until the owner authorizes real staff records'
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER clinic_people_employee_synthetic
    BEFORE INSERT OR UPDATE OF staff_code, label ON clinic_people_employee
    FOR EACH ROW EXECUTE FUNCTION clinic_people_employee_synthetic();
"""

GUARD_BEFORE = """
DROP TRIGGER clinic_people_employee_synthetic ON clinic_people_employee;
DROP FUNCTION clinic_people_employee_synthetic();
"""


class Migration(migrations.Migration):
    dependencies = [
        ("clinic_people", "0014_link_once_every_column"),
        ("clinic_operations", "0007_real_data_authorization"),
    ]

    operations = [
        migrations.RemoveConstraint(model_name="employee", name="people_employee_synthetic_only"),
        sql(GUARD, GUARD_BEFORE),
    ]
