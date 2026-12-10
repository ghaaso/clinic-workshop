"""Opening cutoff guards for pay (wave board G10-20; decisions D10-40, D08-25).

A standing pay opening (S10's ``PayOpening`` whose document is not reversed) is the employee's
unpaid pay at the end of its cutoff date. The services refuse, under the payroll payable lock,
an accrual or correction for a period starting on or before it and a payment posted or paid on
or before it, and S10 refuses the opening while such an accrual or payment stands. These
triggers keep both directions when a write goes around the services:

- approving (posting) an accrual version whose period starts on or before the cutoff of a
  standing pay opening of its employee;
- recording a pay payment whose document is dated, or whose S07 payment is paid, on or before
  that cutoff;
- inserting a pay opening while a standing posted accrual of the employee has a period starting
  on or before its cutoff, or a standing pay payment is dated or paid on or before it.

They read without taking a lock: the services take the payroll payable account's lock before
these rows are written, which orders the two sides (D10-40).
"""

from __future__ import annotations

from django.db import migrations

from clinic.operations.dbguards import SEARCH_PATH, sql


def _standing(column: str) -> str:
    return f"""NOT EXISTS (SELECT 1 FROM clinic_operations_posteddocument x
                        WHERE x.reversal_of_id = {column})"""


def _opening_covers(employee: str, dated: str) -> str:
    return f"""EXISTS (SELECT 1 FROM clinic_imports_payopening o
            WHERE o.employee_id = {employee} AND o.cutoff_date >= {dated}
                AND {_standing("o.document_id")})"""


PAY_CUTOFF = f"""
CREATE FUNCTION clinic_imports_accrual_cutoff() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
DECLARE starts date;
BEGIN
    IF NEW.status <> 'posted' OR (TG_OP = 'UPDATE' AND OLD.status = 'posted') THEN
        RETURN NEW;
    END IF;
    SELECT start INTO starts FROM clinic_people_payperiod WHERE id = NEW.period_id;
    IF {_opening_covers("NEW.employee_id", "starts")} THEN
        RAISE EXCEPTION 'clinic: the pay opening of this staff record already contains %', starts
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER clinic_imports_accrual_cutoff
    BEFORE INSERT OR UPDATE ON clinic_people_payaccrual
    FOR EACH ROW EXECUTE FUNCTION clinic_imports_accrual_cutoff();

CREATE FUNCTION clinic_imports_pay_payment_cutoff() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
DECLARE booked date; paid date;
BEGIN
    SELECT posting_date INTO booked FROM clinic_operations_posteddocument
    WHERE id = NEW.document_id;
    SELECT paid_date INTO paid FROM clinic_finance_payment WHERE id = NEW.payment_id;
    IF {_opening_covers("NEW.employee_id", "LEAST(booked, paid)")} THEN
        RAISE EXCEPTION 'clinic: the pay opening of this staff record already contains %',
            LEAST(booked, paid) USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER clinic_imports_pay_payment_cutoff
    BEFORE INSERT ON clinic_people_paypayment
    FOR EACH ROW EXECUTE FUNCTION clinic_imports_pay_payment_cutoff();

CREATE FUNCTION clinic_imports_pay_opening_first() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
BEGIN
    IF EXISTS (SELECT 1 FROM clinic_people_payaccrual a
               JOIN clinic_people_payperiod p ON p.id = a.period_id
               WHERE a.employee_id = NEW.employee_id AND a.status = 'posted'
                   AND p.start <= NEW.cutoff_date AND {_standing("a.posted_document_id")})
        OR EXISTS (SELECT 1 FROM clinic_people_paypayment pp
               JOIN clinic_operations_posteddocument d ON d.id = pp.document_id
               JOIN clinic_finance_payment f ON f.id = pp.payment_id
               WHERE pp.employee_id = NEW.employee_id
                   AND LEAST(d.posting_date, f.paid_date) <= NEW.cutoff_date
                   AND {_standing("pp.document_id")}) THEN
        RAISE EXCEPTION 'clinic: pay of this staff record is already recorded on or before %',
            NEW.cutoff_date USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER clinic_imports_pay_opening_first
    BEFORE INSERT ON clinic_imports_payopening
    FOR EACH ROW EXECUTE FUNCTION clinic_imports_pay_opening_first();
"""

DROP_PAY_CUTOFF = """
DROP TRIGGER clinic_imports_pay_opening_first ON clinic_imports_payopening;
DROP FUNCTION clinic_imports_pay_opening_first();
DROP TRIGGER clinic_imports_pay_payment_cutoff ON clinic_people_paypayment;
DROP FUNCTION clinic_imports_pay_payment_cutoff();
DROP TRIGGER clinic_imports_accrual_cutoff ON clinic_people_payaccrual;
DROP FUNCTION clinic_imports_accrual_cutoff();
"""


class Migration(migrations.Migration):
    dependencies = [
        ("clinic_imports", "0005_cash_cutoff_guards"),
        ("clinic_people", "0013_pay_opening_lines"),
    ]

    operations = [sql(PAY_CUTOFF, DROP_PAY_CUTOFF)]
