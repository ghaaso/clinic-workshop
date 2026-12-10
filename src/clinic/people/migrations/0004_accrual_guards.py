"""S08 guards on pay accruals and their components (S08 decision record D08-04 to D08-10).

- A version is inserted as a draft of the employee its period belongs to; a correction draft
  continues a posted original of the same employee, period and type.
- A posted or abandoned version never changes, and no version is ever deleted.
- A version becomes posted only under its own restricted pay document (an accrual for version
  1, a correction for later ones), posted by someone other than the draft's creator and other
  than the person linked to the employee; its net equals its base plus additions less
  reductions and is not below zero; version 1 recognizes exactly its net as one restricted
  pay-accrual obligation of its employee under that document.
- A component changes only while its accrual is a draft: it is inserted or deleted, never
  updated. The row lock taken here waits for an approval in flight, then sees it posted.
"""

from __future__ import annotations

from typing import Any

from django.conf import settings
from django.db import migrations

from clinic.operations.dbguards import SEARCH_PATH, sql

ACCRUAL_INSERT = f"""
CREATE FUNCTION clinic_people_accrual_insert() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
DECLARE p clinic_people_payperiod%ROWTYPE; o clinic_people_payaccrual%ROWTYPE;
BEGIN
    IF NEW.status <> 'draft' THEN
        RAISE EXCEPTION 'clinic: a pay accrual starts as a draft'
            USING ERRCODE = 'check_violation';
    END IF;
    SELECT * INTO p FROM clinic_people_payperiod WHERE id = NEW.period_id;
    IF p.employee_id IS DISTINCT FROM NEW.employee_id THEN
        RAISE EXCEPTION 'clinic: a pay accrual belongs to its period''s employee'
            USING ERRCODE = 'check_violation';
    END IF;
    IF NEW.corrects_id IS NOT NULL THEN
        SELECT * INTO o FROM clinic_people_payaccrual WHERE id = NEW.corrects_id;
        IF o.corrects_id IS NOT NULL OR o.status <> 'posted' OR o.employee_id <> NEW.employee_id
            OR o.period_id <> NEW.period_id OR o.accrual_type <> NEW.accrual_type THEN
            RAISE EXCEPTION 'clinic: a correction continues a posted original of the same '
                'employee, period and type' USING ERRCODE = 'check_violation';
        END IF;
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER clinic_people_accrual_insert BEFORE INSERT ON clinic_people_payaccrual
    FOR EACH ROW EXECUTE FUNCTION clinic_people_accrual_insert();
"""

ACCRUAL_INSERT_BEFORE = """
DROP TRIGGER clinic_people_accrual_insert ON clinic_people_payaccrual;
DROP FUNCTION clinic_people_accrual_insert();
"""

ACCRUAL_UPDATE = f"""
CREATE FUNCTION clinic_people_accrual_update() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
DECLARE d clinic_operations_posteddocument%ROWTYPE; person uuid; computed numeric;
    ob clinic_finance_obligation%ROWTYPE;
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'clinic: pay accruals are never deleted'
            USING ERRCODE = 'restrict_violation';
    END IF;
    IF OLD.status <> 'draft' THEN
        RAISE EXCEPTION 'clinic: a posted or abandoned pay accrual does not change'
            USING ERRCODE = 'restrict_violation';
    END IF;
    IF NEW.employee_id <> OLD.employee_id OR NEW.period_id <> OLD.period_id
        OR NEW.accrual_type <> OLD.accrual_type OR NEW.created_by_id <> OLD.created_by_id
        OR NEW.corrects_id IS DISTINCT FROM OLD.corrects_id
        OR NEW.previous_id IS DISTINCT FROM OLD.previous_id
        OR NEW.version_no <> OLD.version_no OR NEW.source_key <> OLD.source_key THEN
        RAISE EXCEPTION 'clinic: a draft keeps its employee, period, type, maker and chain'
            USING ERRCODE = 'restrict_violation';
    END IF;
    IF NEW.status <> 'posted' THEN
        RETURN NEW;
    END IF;
    SELECT * INTO d FROM clinic_operations_posteddocument WHERE id = NEW.posted_document_id;
    IF d.id IS NULL OR d.purpose <> 'post' OR d.classification <> 'restricted'
        OR d.source_id <> NEW.id
        OR d.doc_type <> (CASE WHEN NEW.corrects_id IS NULL THEN 'people.pay_accrual'
                              ELSE 'people.pay_correction' END) THEN
        RAISE EXCEPTION 'clinic: a pay accrual posts under its own restricted pay document'
            USING ERRCODE = 'check_violation';
    END IF;
    SELECT person_id INTO person FROM clinic_people_employee WHERE id = NEW.employee_id;
    IF d.posted_by_id = NEW.created_by_id OR d.created_by_id <> NEW.created_by_id
        OR d.posted_by_id = person THEN
        RAISE EXCEPTION 'clinic: a pay accrual is approved by someone other than its maker '
            'and its employee' USING ERRCODE = 'check_violation';
    END IF;
    SELECT NEW.base_minor + COALESCE(SUM(CASE WHEN c.kind = 'addition' THEN c.amount_minor
                                              ELSE -c.amount_minor END), 0)
    INTO computed FROM clinic_people_paycomponent c WHERE c.accrual_id = NEW.id;
    IF NEW.net_minor IS DISTINCT FROM computed OR computed < 0 THEN
        RAISE EXCEPTION 'clinic: a pay accrual''s net is its base and components, not below zero'
            USING ERRCODE = 'check_violation';
    END IF;
    IF NEW.corrects_id IS NULL THEN
        SELECT * INTO ob FROM clinic_finance_obligation WHERE id = NEW.obligation_id;
        IF ob.id IS NULL OR ob.document_id <> d.id OR ob.amount_minor <> NEW.net_minor
            OR ob.kind <> 'pay_accrual' OR ob.counterparty_kind <> 'employee'
            OR ob.counterparty_id <> NEW.employee_id OR NOT ob.restricted
            OR NEW.delta_minor <> NEW.net_minor OR NEW.reduction_id IS NOT NULL THEN
            RAISE EXCEPTION 'clinic: an approved accrual owes exactly its net to its employee'
                USING ERRCODE = 'check_violation';
        END IF;
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER clinic_people_accrual_update BEFORE UPDATE OR DELETE ON clinic_people_payaccrual
    FOR EACH ROW EXECUTE FUNCTION clinic_people_accrual_update();
"""

ACCRUAL_UPDATE_BEFORE = """
DROP TRIGGER clinic_people_accrual_update ON clinic_people_payaccrual;
DROP FUNCTION clinic_people_accrual_update();
"""

COMPONENT_DRAFT_ONLY = f"""
CREATE FUNCTION clinic_people_component_draft_only() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
DECLARE state text;
BEGIN
    IF TG_OP = 'UPDATE' THEN
        RAISE EXCEPTION 'clinic: a pay component is replaced, not edited'
            USING ERRCODE = 'restrict_violation';
    END IF;
    SELECT status INTO state FROM clinic_people_payaccrual
    WHERE id = CASE WHEN TG_OP = 'DELETE' THEN OLD.accrual_id ELSE NEW.accrual_id END
    FOR SHARE;
    IF state IS DISTINCT FROM 'draft' THEN
        RAISE EXCEPTION 'clinic: pay components change only while their accrual is a draft'
            USING ERRCODE = 'restrict_violation';
    END IF;
    RETURN CASE WHEN TG_OP = 'DELETE' THEN OLD ELSE NEW END;
END
$$;
CREATE TRIGGER clinic_people_component_draft_only
    BEFORE INSERT OR UPDATE OR DELETE ON clinic_people_paycomponent
    FOR EACH ROW EXECUTE FUNCTION clinic_people_component_draft_only();
"""

COMPONENT_DRAFT_ONLY_BEFORE = """
DROP TRIGGER clinic_people_component_draft_only ON clinic_people_paycomponent;
DROP FUNCTION clinic_people_component_draft_only();
"""


def _role(schema_editor: Any) -> str:
    return str(schema_editor.connection.ops.quote_name(settings.DATABASES["default"]["USER"]))


def _revoke(statement: str, restore: str) -> migrations.RunPython:
    def forward(apps: Any, schema_editor: Any) -> None:
        with schema_editor.connection.cursor() as cursor:
            cursor.execute(statement.format(role=_role(schema_editor)))

    def backward(apps: Any, schema_editor: Any) -> None:
        with schema_editor.connection.cursor() as cursor:
            cursor.execute(restore.format(role=_role(schema_editor)))

    return migrations.RunPython(forward, backward, elidable=False)


class Migration(migrations.Migration):
    dependencies = [("clinic_people", "0003_pay_accruals")]

    operations = [
        sql(ACCRUAL_INSERT, ACCRUAL_INSERT_BEFORE),
        sql(ACCRUAL_UPDATE, ACCRUAL_UPDATE_BEFORE),
        sql(COMPONENT_DRAFT_ONLY, COMPONENT_DRAFT_ONLY_BEFORE),
        # Drafts are edited (and locked) by the runtime, so it keeps UPDATE on accruals; it never
        # deletes or truncates them. Components are inserted and deleted while a draft lasts.
        _revoke(
            "REVOKE DELETE, TRUNCATE ON clinic_people_payaccrual FROM {role}",
            "GRANT DELETE ON clinic_people_payaccrual TO {role}",
        ),
        _revoke(
            "REVOKE UPDATE, TRUNCATE ON clinic_people_paycomponent FROM {role}",
            "GRANT UPDATE ON clinic_people_paycomponent TO {role}",
        ),
    ]
