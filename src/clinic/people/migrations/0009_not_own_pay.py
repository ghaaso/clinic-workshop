"""S08 guards: nobody prepares or reverses a document of their own pay (review round 1, finding 2).

- A pay accrual (an original or a correction) is never created by the person linked to its
  employee (D08-08, until now checked by the service only).
- A reversal of a pay accrual, pay correction or pay payment is never posted by the person
  linked to that pay record's employee (D08-20). This trigger sits on the operations table
  ``clinic_operations_posteddocument``; it is additive, fires only for reversal rows and reads
  only S08 tables. The approval and payment triggers already refuse the employee's own person.
"""

from __future__ import annotations

from django.db import migrations

from clinic.operations.dbguards import SEARCH_PATH, sql

NOT_OWN_DRAFT = f"""
CREATE FUNCTION clinic_people_accrual_not_own() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
BEGIN
    IF EXISTS (SELECT 1 FROM clinic_people_employee e
               WHERE e.id = NEW.employee_id AND e.person_id = NEW.created_by_id) THEN
        RAISE EXCEPTION 'clinic: nobody prepares their own pay record'
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER clinic_people_accrual_not_own BEFORE INSERT ON clinic_people_payaccrual
    FOR EACH ROW EXECUTE FUNCTION clinic_people_accrual_not_own();
"""

NOT_OWN_DRAFT_BEFORE = """
DROP TRIGGER clinic_people_accrual_not_own ON clinic_people_payaccrual;
DROP FUNCTION clinic_people_accrual_not_own();
"""

NOT_OWN_REVERSAL = f"""
CREATE FUNCTION clinic_people_reversal_not_own() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
DECLARE person uuid;
BEGIN
    SELECT e.person_id INTO person FROM clinic_people_payaccrual a
        JOIN clinic_people_employee e ON e.id = a.employee_id
        WHERE a.posted_document_id = NEW.reversal_of_id;
    IF person IS NULL THEN
        SELECT e.person_id INTO person FROM clinic_people_paypayment p
            JOIN clinic_people_employee e ON e.id = p.employee_id
            WHERE p.document_id = NEW.reversal_of_id;
    END IF;
    IF person IS NOT NULL AND person = NEW.posted_by_id THEN
        RAISE EXCEPTION 'clinic: nobody reverses a document of their own pay'
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER clinic_people_reversal_not_own BEFORE INSERT ON clinic_operations_posteddocument
    FOR EACH ROW WHEN (NEW.purpose = 'reverse')
    EXECUTE FUNCTION clinic_people_reversal_not_own();
"""

NOT_OWN_REVERSAL_BEFORE = """
DROP TRIGGER clinic_people_reversal_not_own ON clinic_operations_posteddocument;
DROP FUNCTION clinic_people_reversal_not_own();
"""


class Migration(migrations.Migration):
    dependencies = [("clinic_people", "0008_correction_on_standing_version")]

    operations = [
        sql(NOT_OWN_DRAFT, NOT_OWN_DRAFT_BEFORE),
        sql(NOT_OWN_REVERSAL, NOT_OWN_REVERSAL_BEFORE),
    ]
