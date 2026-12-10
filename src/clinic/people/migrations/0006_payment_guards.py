"""S08 guards on pay payments (S08 decision record D08-08, D08-11, D08-13).

- Pay payments and their lines are append-only (trigger, and the runtime role loses UPDATE and
  DELETE on both tables).
- A pay payment belongs to a restricted ``people.pay_payment`` document, to the S07 payment row
  of that same document (purpose ``pay``, restricted, the same amount, from a salary-paying
  account), and was not recorded by the employee it pays.
- Each line pays an approved original accrual of the same employee, and the lines add up to the
  payment exactly (a deferred check at commit), so there is never an unallocated remainder and
  never an employee debt.
"""

from __future__ import annotations

from django.db import migrations

from clinic.operations.dbguards import SEARCH_PATH, narrow_runtime, refuse_change_trigger, sql

PAYMENT_INSERT = f"""
CREATE FUNCTION clinic_people_payment_insert() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
DECLARE d clinic_operations_posteddocument%ROWTYPE; p clinic_finance_payment%ROWTYPE;
    person uuid; salary boolean;
BEGIN
    SELECT * INTO d FROM clinic_operations_posteddocument WHERE id = NEW.document_id;
    SELECT * INTO p FROM clinic_finance_payment WHERE id = NEW.payment_id;
    SELECT pays_salaries INTO salary FROM clinic_finance_cashaccount WHERE id = p.cash_account_id;
    IF d.id IS NULL OR d.doc_type <> 'people.pay_payment' OR d.classification <> 'restricted'
        OR d.purpose <> 'post' OR d.source_id <> NEW.id
        OR p.id IS NULL OR p.document_id <> d.id OR p.purpose <> 'pay' OR NOT p.restricted
        OR p.amount_minor <> NEW.amount_minor OR salary IS DISTINCT FROM true THEN
        RAISE EXCEPTION 'clinic: a pay payment is a restricted pay document''s salary payment'
            USING ERRCODE = 'check_violation';
    END IF;
    SELECT person_id INTO person FROM clinic_people_employee WHERE id = NEW.employee_id;
    IF d.posted_by_id = person THEN
        RAISE EXCEPTION 'clinic: nobody records a payment of their own pay'
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER clinic_people_payment_insert BEFORE INSERT ON clinic_people_paypayment
    FOR EACH ROW EXECUTE FUNCTION clinic_people_payment_insert();
"""

PAYMENT_INSERT_BEFORE = """
DROP TRIGGER clinic_people_payment_insert ON clinic_people_paypayment;
DROP FUNCTION clinic_people_payment_insert();
"""

LINE_INSERT = f"""
CREATE FUNCTION clinic_people_payment_line_insert() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
DECLARE a clinic_people_payaccrual%ROWTYPE; who uuid;
BEGIN
    SELECT * INTO a FROM clinic_people_payaccrual WHERE id = NEW.accrual_id;
    SELECT employee_id INTO who FROM clinic_people_paypayment WHERE id = NEW.pay_payment_id;
    IF a.id IS NULL OR a.corrects_id IS NOT NULL OR a.status <> 'posted'
        OR a.employee_id IS DISTINCT FROM who THEN
        RAISE EXCEPTION 'clinic: a pay payment line pays an approved accrual of its employee'
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER clinic_people_payment_line_insert BEFORE INSERT ON clinic_people_paypaymentline
    FOR EACH ROW EXECUTE FUNCTION clinic_people_payment_line_insert();

CREATE FUNCTION clinic_people_payment_lines_add_up() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
DECLARE target uuid; total numeric; lines numeric;
BEGIN
    IF TG_TABLE_NAME = 'clinic_people_paypayment' THEN
        target := NEW.id;
    ELSE
        target := NEW.pay_payment_id;
    END IF;
    SELECT amount_minor INTO total FROM clinic_people_paypayment WHERE id = target;
    SELECT COALESCE(SUM(amount_minor), 0) INTO lines
    FROM clinic_people_paypaymentline WHERE pay_payment_id = target;
    IF lines <> total THEN
        RAISE EXCEPTION 'clinic: a pay payment''s lines add up to the payment'
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NULL;
END
$$;
CREATE CONSTRAINT TRIGGER clinic_people_payment_lines_add_up
    AFTER INSERT ON clinic_people_paypayment
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW EXECUTE FUNCTION clinic_people_payment_lines_add_up();
CREATE CONSTRAINT TRIGGER clinic_people_payment_line_adds_up
    AFTER INSERT ON clinic_people_paypaymentline
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW EXECUTE FUNCTION clinic_people_payment_lines_add_up();
"""

LINE_INSERT_BEFORE = """
DROP TRIGGER clinic_people_payment_line_adds_up ON clinic_people_paypaymentline;
DROP TRIGGER clinic_people_payment_lines_add_up ON clinic_people_paypayment;
DROP FUNCTION clinic_people_payment_lines_add_up();
DROP TRIGGER clinic_people_payment_line_insert ON clinic_people_paypaymentline;
DROP FUNCTION clinic_people_payment_line_insert();
"""


class Migration(migrations.Migration):
    dependencies = [("clinic_people", "0005_pay_payments")]

    operations = [
        sql(*refuse_change_trigger("clinic_people_paypayment")),
        sql(*refuse_change_trigger("clinic_people_paypaymentline")),
        narrow_runtime("clinic_people_paypayment"),
        narrow_runtime("clinic_people_paypaymentline"),
        sql(PAYMENT_INSERT, PAYMENT_INSERT_BEFORE),
        sql(LINE_INSERT, LINE_INSERT_BEFORE),
    ]
