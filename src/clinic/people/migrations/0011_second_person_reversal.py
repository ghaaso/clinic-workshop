"""S08 gate G08-02: an accrual or a correction is reversed by neither its maker nor its approver.

Replaces the reversal guard function of migration 0009 (the trigger stays): besides refusing a
reversal of one's own pay, it refuses a reversal of a pay accrual or pay correction posted by
the person who prepared the version (its draft's creator) or approved it (the original
document's poster). D08-21.
"""

from __future__ import annotations

import importlib

from django.db import migrations

from clinic.operations.dbguards import SEARCH_PATH, sql

FUNCTION = f"""
CREATE OR REPLACE FUNCTION clinic_people_reversal_not_own() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
DECLARE person uuid; maker uuid; approver uuid;
BEGIN
    SELECT e.person_id, a.created_by_id, d.posted_by_id INTO person, maker, approver
        FROM clinic_people_payaccrual a
        JOIN clinic_people_employee e ON e.id = a.employee_id
        JOIN clinic_operations_posteddocument d ON d.id = a.posted_document_id
        WHERE a.posted_document_id = NEW.reversal_of_id;
    IF maker IS NULL THEN
        SELECT e.person_id INTO person FROM clinic_people_paypayment p
            JOIN clinic_people_employee e ON e.id = p.employee_id
            WHERE p.document_id = NEW.reversal_of_id;
    END IF;
    IF person IS NOT NULL AND person = NEW.posted_by_id THEN
        RAISE EXCEPTION 'clinic: nobody reverses a document of their own pay'
            USING ERRCODE = 'check_violation';
    END IF;
    IF NEW.posted_by_id = maker OR NEW.posted_by_id = approver THEN
        RAISE EXCEPTION 'clinic: a pay accrual is reversed by neither its maker nor its approver'
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END
$$;
"""

EARLIER_MIGRATION = importlib.import_module("clinic.people.migrations.0009_not_own_pay")


def _earlier() -> str:
    """Migration 0009's function, as CREATE OR REPLACE (its trigger stays)."""
    function, _, _ = EARLIER_MIGRATION.NOT_OWN_REVERSAL.partition("CREATE TRIGGER")
    text: str = function.replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION", 1)
    return text


class Migration(migrations.Migration):
    dependencies = [("clinic_people", "0010_free_reversed_slot")]

    operations = [sql(FUNCTION, _earlier())]
