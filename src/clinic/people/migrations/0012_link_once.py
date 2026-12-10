"""S08 gate G08-07: a staff record created without an account is linked to its person once.

Replaces the plain append-only trigger of migration 0002 on ``clinic_people_employee`` with one
that allows exactly one change: the person link from empty to an account, with every other
column unchanged. Any other update and every delete stay refused. Decision record D08-08.
"""

from __future__ import annotations

from django.db import migrations

from clinic.operations.dbguards import SEARCH_PATH, refuse_change_trigger, sql

LINK_ONCE = f"""
CREATE FUNCTION clinic_people_employee_link_once() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
BEGIN
    IF TG_OP = 'UPDATE' AND OLD.person_id IS NULL AND NEW.person_id IS NOT NULL
        AND NEW.id = OLD.id AND NEW.staff_code = OLD.staff_code AND NEW.label = OLD.label
        AND NEW.created_at = OLD.created_at AND NEW.created_by_id = OLD.created_by_id THEN
        RETURN NEW;
    END IF;
    RAISE EXCEPTION 'clinic: % rows are append-only; % refused (a person is linked once)',
        TG_TABLE_NAME, TG_OP USING ERRCODE = 'restrict_violation';
END
$$;
CREATE TRIGGER clinic_people_employee_link_once BEFORE UPDATE OR DELETE
    ON clinic_people_employee FOR EACH ROW EXECUTE FUNCTION clinic_people_employee_link_once();
"""

LINK_ONCE_BEFORE = """
DROP TRIGGER clinic_people_employee_link_once ON clinic_people_employee;
DROP FUNCTION clinic_people_employee_link_once();
"""

APPEND_ONLY, APPEND_ONLY_BEFORE = refuse_change_trigger("clinic_people_employee")


class Migration(migrations.Migration):
    dependencies = [("clinic_people", "0011_second_person_reversal")]

    operations = [
        sql(APPEND_ONLY_BEFORE, APPEND_ONLY),
        sql(LINK_ONCE, LINK_ONCE_BEFORE),
    ]
