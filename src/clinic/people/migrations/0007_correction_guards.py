"""S08 guards on corrections (S08 decision record D08-09, D08-10, D08-12).

Replaces the accrual update guard of migration 0004 with one that also checks a correction's
posting: its difference to the version it replaces is not zero; an increase owes exactly the
difference to the employee as a restricted ``pay_accrual`` obligation of the correction's own
document; a reduction is a restricted ``pay_reduction`` settlement of that document for exactly
the difference. The version it replaces is posted and belongs to the same chain.
"""

from __future__ import annotations

import importlib

from django.db import migrations

from clinic.operations.dbguards import sql

EARLIER = importlib.import_module("clinic.people.migrations.0004_accrual_guards")

_CHECK_ORIGINAL = """    IF NEW.corrects_id IS NULL THEN"""

_CHECK_CORRECTION = """    IF NEW.corrects_id IS NOT NULL THEN
        SELECT * INTO prev FROM clinic_people_payaccrual WHERE id = NEW.previous_id;
        IF prev.id IS NULL OR prev.status <> 'posted'
            OR COALESCE(prev.corrects_id, prev.id) <> NEW.corrects_id
            OR NEW.delta_minor IS DISTINCT FROM NEW.net_minor - prev.net_minor
            OR NEW.delta_minor = 0 THEN
            RAISE EXCEPTION 'clinic: a correction posts its difference to the version it '
                'replaces' USING ERRCODE = 'check_violation';
        END IF;
        IF NEW.delta_minor > 0 THEN
            SELECT * INTO ob FROM clinic_finance_obligation WHERE id = NEW.obligation_id;
            IF ob.id IS NULL OR ob.document_id <> d.id OR ob.amount_minor <> NEW.delta_minor
                OR ob.kind <> 'pay_accrual' OR ob.counterparty_kind <> 'employee'
                OR ob.counterparty_id <> NEW.employee_id OR NOT ob.restricted
                OR NEW.reduction_id IS NOT NULL THEN
                RAISE EXCEPTION 'clinic: an increase owes exactly its difference to its employee'
                    USING ERRCODE = 'check_violation';
            END IF;
        ELSE
            SELECT * INTO st FROM clinic_finance_settlement WHERE id = NEW.reduction_id;
            IF st.id IS NULL OR st.document_id <> d.id OR st.amount_minor <> -NEW.delta_minor
                OR st.kind <> 'pay_reduction' OR st.counterparty_kind <> 'employee'
                OR st.counterparty_id <> NEW.employee_id OR NOT st.restricted
                OR NEW.obligation_id IS NOT NULL THEN
                RAISE EXCEPTION 'clinic: a reduction settles exactly its difference'
                    USING ERRCODE = 'check_violation';
            END IF;
        END IF;
    END IF;
"""

_DECLARE = "    ob clinic_finance_obligation%ROWTYPE;\n"
_DECLARE_MORE = (
    "    ob clinic_finance_obligation%ROWTYPE; prev clinic_people_payaccrual%ROWTYPE;\n"
    "    st clinic_finance_settlement%ROWTYPE;\n"
)


def _replaced(body: str) -> str:
    if body.count(_DECLARE) != 1 or body.count(_CHECK_ORIGINAL) != 1:
        raise RuntimeError("migration 0004's guard text changed; rewrite this migration")
    text = body.replace(_DECLARE, _DECLARE_MORE).replace(
        _CHECK_ORIGINAL, _CHECK_CORRECTION + _CHECK_ORIGINAL
    )
    return _function_only(text)


def _function_only(body: str) -> str:
    """The CREATE FUNCTION part as CREATE OR REPLACE (the trigger itself stays)."""
    function, _, _ = body.partition("CREATE TRIGGER")
    return function.replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION", 1)


class Migration(migrations.Migration):
    dependencies = [
        ("clinic_people", "0006_payment_guards"),
        ("clinic_finance", "0022_pay_reduction"),
    ]

    operations = [
        sql(_replaced(EARLIER.ACCRUAL_UPDATE), _function_only(EARLIER.ACCRUAL_UPDATE)),
    ]
