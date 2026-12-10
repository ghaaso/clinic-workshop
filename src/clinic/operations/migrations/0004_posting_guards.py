"""Database guards for the posting kernel's records (S02).

- Append-only for the runtime role (grant revoked and a trigger for every role): dependencies,
  operation records, audit events, period closes. Posted documents refuse UPDATE and DELETE by
  trigger; the runtime keeps the UPDATE grant only so it can lock them (reversal).
- A document's posting date must lie after the closed boundary: the insert trigger reads the
  period-control row FOR SHARE, so it serializes with a close whatever code inserts.
- The period boundary only moves forward; counters only increase; neither row is deleted.
- ClinicConfig's currency and time zone never change once stored (G00-08: one currency for
  every stored amount; finance triggers compare each amount's code with this row).
- A staged import that is posted or abandoned no longer changes.
"""

from __future__ import annotations

from django.db import migrations

from clinic.operations.dbguards import (
    DROP_REFUSE_CHANGE_FUNCTION,
    REFUSE_CHANGE_FUNCTION,
    SEARCH_PATH,
    narrow_runtime,
    refuse_change_trigger,
    sql,
)

APPEND_ONLY = [
    "clinic_operations_documentdependency",
    "clinic_operations_operationrecord",
    "clinic_operations_auditevent",
    "clinic_operations_periodclose",
]

PERIOD_FUNCTIONS = f"""
CREATE FUNCTION clinic_document_period_open() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
DECLARE boundary date;
BEGIN
    SELECT closed_through INTO boundary
    FROM clinic_operations_periodcontrol WHERE singleton FOR SHARE;
    IF boundary IS NOT NULL AND NEW.posting_date <= boundary THEN
        RAISE EXCEPTION 'clinic: posting date % is in the period closed through %',
            NEW.posting_date, boundary USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER clinic_operations_posteddocument_period
    BEFORE INSERT ON clinic_operations_posteddocument
    FOR EACH ROW EXECUTE FUNCTION clinic_document_period_open();

CREATE FUNCTION clinic_period_forward_only() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'clinic: the period control row is never deleted'
            USING ERRCODE = 'restrict_violation';
    END IF;
    IF OLD.closed_through IS NOT NULL AND (NEW.closed_through IS NULL
            OR NEW.closed_through < OLD.closed_through) THEN
        RAISE EXCEPTION 'clinic: a closed period is never reopened'
            USING ERRCODE = 'restrict_violation';
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER clinic_operations_periodcontrol_forward
    BEFORE UPDATE OR DELETE ON clinic_operations_periodcontrol
    FOR EACH ROW EXECUTE FUNCTION clinic_period_forward_only();

CREATE FUNCTION clinic_counter_forward_only() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
BEGIN
    IF TG_OP = 'DELETE' OR NEW.prefix <> OLD.prefix OR NEW.last_value < OLD.last_value THEN
        RAISE EXCEPTION 'clinic: document numbers are never reused'
            USING ERRCODE = 'restrict_violation';
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER clinic_operations_documentcounter_forward
    BEFORE UPDATE OR DELETE ON clinic_operations_documentcounter
    FOR EACH ROW EXECUTE FUNCTION clinic_counter_forward_only();

CREATE FUNCTION clinic_config_fixed() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
BEGIN
    IF TG_OP = 'DELETE' OR NEW.currency_code <> OLD.currency_code
            OR NEW.currency_exponent <> OLD.currency_exponent
            OR NEW.time_zone <> OLD.time_zone THEN
        RAISE EXCEPTION 'clinic: the stored currency and time zone never change'
            USING ERRCODE = 'restrict_violation';
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER clinic_operations_clinicconfig_fixed
    BEFORE UPDATE OR DELETE ON clinic_operations_clinicconfig
    FOR EACH ROW EXECUTE FUNCTION clinic_config_fixed();

CREATE FUNCTION clinic_import_settled() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
BEGIN
    IF TG_OP = 'DELETE' OR OLD.status IN ('posted', 'abandoned') THEN
        RAISE EXCEPTION 'clinic: a posted or abandoned import does not change'
            USING ERRCODE = 'restrict_violation';
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER clinic_operations_importbatch_settled
    BEFORE UPDATE OR DELETE ON clinic_operations_importbatch
    FOR EACH ROW EXECUTE FUNCTION clinic_import_settled();
"""

DROP_PERIOD_FUNCTIONS = """
DROP TRIGGER clinic_operations_importbatch_settled ON clinic_operations_importbatch;
DROP FUNCTION clinic_import_settled();
DROP TRIGGER clinic_operations_clinicconfig_fixed ON clinic_operations_clinicconfig;
DROP FUNCTION clinic_config_fixed();
DROP TRIGGER clinic_operations_documentcounter_forward ON clinic_operations_documentcounter;
DROP FUNCTION clinic_counter_forward_only();
DROP TRIGGER clinic_operations_periodcontrol_forward ON clinic_operations_periodcontrol;
DROP FUNCTION clinic_period_forward_only();
DROP TRIGGER clinic_operations_posteddocument_period ON clinic_operations_posteddocument;
DROP FUNCTION clinic_document_period_open();
"""

_triggers = [
    refuse_change_trigger(table) for table in [*APPEND_ONLY, "clinic_operations_posteddocument"]
]


class Migration(migrations.Migration):
    dependencies = [
        ("clinic_operations", "0002_function_and_default_privileges"),
        ("clinic_operations", "0003_posting_kernel"),
    ]
    operations = [
        sql(REFUSE_CHANGE_FUNCTION, DROP_REFUSE_CHANGE_FUNCTION),
        *[sql(forward, backward) for forward, backward in _triggers],
        *[narrow_runtime(table) for table in APPEND_ONLY],
        narrow_runtime("clinic_operations_posteddocument", keep_update=True),
        sql(PERIOD_FUNCTIONS, DROP_PERIOD_FUNCTIONS),
    ]
