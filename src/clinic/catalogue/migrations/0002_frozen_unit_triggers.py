"""Database guards for frozen item units and used pack versions (S01 D01-13, done in S02).

S01 enforced these in the models' ``save`` only, so ``QuerySet.update``, ``bulk_update`` and raw
SQL bypassed them. These triggers refuse, for every role:

- on an item whose units are frozen (``units_frozen_at`` set): any change of its code,
  strength, form, base unit or quantum (and their stored keys) or of the freeze time itself,
  and deleting it;
- on a used (frozen) pack version: any change of its item, label, ratio, version, effective
  date, barcode or freeze time, and deleting it.

Triggers only; no table is altered. Unfrozen rows stay editable through the S01 services.
"""

from __future__ import annotations

from django.db import migrations

from clinic.operations.dbguards import SEARCH_PATH, sql

FORWARD = f"""
CREATE FUNCTION clinic_item_frozen_guard() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
BEGIN
    IF OLD.units_frozen_at IS NULL THEN
        RETURN CASE WHEN TG_OP = 'DELETE' THEN OLD ELSE NEW END;
    END IF;
    IF TG_OP = 'DELETE' OR NEW.units_frozen_at IS DISTINCT FROM OLD.units_frozen_at
            OR NEW.sku <> OLD.sku OR NEW.sku_key <> OLD.sku_key
            OR NEW.strength_text <> OLD.strength_text OR NEW.strength_key <> OLD.strength_key
            OR NEW.dosage_form <> OLD.dosage_form OR NEW.form_key <> OLD.form_key
            OR NEW.base_unit <> OLD.base_unit OR NEW.quantum <> OLD.quantum THEN
        RAISE EXCEPTION
            'clinic: item % is referenced; its code, strength, form and units are fixed',
            OLD.id USING ERRCODE = 'restrict_violation';
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER clinic_catalogue_item_frozen
    BEFORE UPDATE OR DELETE ON clinic_catalogue_item
    FOR EACH ROW EXECUTE FUNCTION clinic_item_frozen_guard();

CREATE FUNCTION clinic_conversion_frozen_guard() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
BEGIN
    IF OLD.frozen_at IS NULL THEN
        RETURN CASE WHEN TG_OP = 'DELETE' THEN OLD ELSE NEW END;
    END IF;
    IF TG_OP = 'DELETE' OR NEW.frozen_at IS DISTINCT FROM OLD.frozen_at
            OR NEW.item_id <> OLD.item_id OR NEW.unit_label <> OLD.unit_label
            OR NEW.unit_key <> OLD.unit_key OR NEW.numerator <> OLD.numerator
            OR NEW.denominator <> OLD.denominator OR NEW.version <> OLD.version
            OR NEW.effective_from <> OLD.effective_from OR NEW.barcode <> OLD.barcode THEN
        RAISE EXCEPTION 'clinic: pack version % is used and never changes', OLD.id
            USING ERRCODE = 'restrict_violation';
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER clinic_catalogue_unitconversion_frozen
    BEFORE UPDATE OR DELETE ON clinic_catalogue_unitconversion
    FOR EACH ROW EXECUTE FUNCTION clinic_conversion_frozen_guard();
"""

BACKWARD = """
DROP TRIGGER clinic_catalogue_unitconversion_frozen ON clinic_catalogue_unitconversion;
DROP FUNCTION clinic_conversion_frozen_guard();
DROP TRIGGER clinic_catalogue_item_frozen ON clinic_catalogue_item;
DROP FUNCTION clinic_item_frozen_guard();
"""


class Migration(migrations.Migration):
    dependencies = [
        ("clinic_catalogue", "0001_initial"),
        ("clinic_operations", "0002_function_and_default_privileges"),
    ]
    operations = [sql(FORWARD, BACKWARD)]
