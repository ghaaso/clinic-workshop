"""S08 guards on staff records and pay periods (S08 decision record D08-02, D08-03).

- Staff records and pay periods are append-only: the runtime role cannot delete them, and a
  trigger refuses any UPDATE or DELETE. The runtime keeps UPDATE on staff records only so it can
  lock a staff row (``FOR NO KEY UPDATE``) while adding a period or an accrual.
- Periods of one employee never overlap. The insert trigger locks the employee row first, so two
  overlapping periods inserted at once queue and the second sees the first.
"""

from __future__ import annotations

from django.db import migrations

from clinic.operations.dbguards import SEARCH_PATH, narrow_runtime, refuse_change_trigger, sql

NO_OVERLAP = f"""
CREATE FUNCTION clinic_people_period_no_overlap() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
BEGIN
    PERFORM 1 FROM clinic_people_employee WHERE id = NEW.employee_id FOR NO KEY UPDATE;
    IF EXISTS (
        SELECT 1 FROM clinic_people_payperiod p
        WHERE p.employee_id = NEW.employee_id AND p.id <> NEW.id
            AND p.start <= NEW."end" AND p."end" >= NEW.start
    ) THEN
        RAISE EXCEPTION 'clinic: pay periods of one employee do not overlap'
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER clinic_people_period_no_overlap BEFORE INSERT ON clinic_people_payperiod
    FOR EACH ROW EXECUTE FUNCTION clinic_people_period_no_overlap();
"""

NO_OVERLAP_BEFORE = """
DROP TRIGGER clinic_people_period_no_overlap ON clinic_people_payperiod;
DROP FUNCTION clinic_people_period_no_overlap();
"""


class Migration(migrations.Migration):
    dependencies = [("clinic_people", "0001_initial")]

    operations = [
        sql(*refuse_change_trigger("clinic_people_employee")),
        sql(*refuse_change_trigger("clinic_people_payperiod")),
        narrow_runtime("clinic_people_employee", keep_update=True),
        narrow_runtime("clinic_people_payperiod"),
        sql(NO_OVERLAP, NO_OVERLAP_BEFORE),
    ]
