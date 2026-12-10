"""Database guards for S06's return settlement links (D06-14).

A link is append-only for every role, inserted only while its document's period is open, by a
posted return-settlement document (or, for a credit link, by that credit's own document). Under
the supplier's row lock (as the service takes it): the return stands; the linked quantities of
the return line stay within its quantity; the credit, refund or replacement delivery belongs to
the return's supplier and stands; a replacement is the same item delivered on or after the
dispatch, and its links stay within that delivery's accepted quantity.
"""

from __future__ import annotations

from django.db import migrations

from clinic.operations.dbguards import SEARCH_PATH, narrow_runtime, refuse_change_trigger, sql

LINK = "clinic_finance_returnsettlementlink"

FUNCTIONS = f"""
CREATE FUNCTION clinic_return_link_guard() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
DECLARE d clinic_operations_posteddocument%ROWTYPE; rl clinic_purchasing_supplierreturnline%ROWTYPE;
    r clinic_purchasing_supplierreturn%ROWTYPE; owner uuid; standing boolean;
    target_doc uuid; linked numeric; dl clinic_purchasing_deliverycheckline%ROWTYPE;
    c clinic_purchasing_deliverycheck%ROWTYPE; returned_item uuid;
BEGIN
    SELECT * INTO rl FROM clinic_purchasing_supplierreturnline WHERE id = NEW.return_line_id;
    SELECT * INTO r FROM clinic_purchasing_supplierreturn WHERE id = rl.supplier_return_id;
    PERFORM 1 FROM clinic_purchasing_supplier WHERE id = r.supplier_id FOR UPDATE;
    SELECT * INTO d FROM clinic_operations_posteddocument WHERE id = NEW.document_id;
    IF NEW.kind = 'credit' THEN
        SELECT supplier_id, document_id INTO owner, target_doc FROM clinic_finance_suppliercredit
        WHERE id = NEW.credit_id;
    ELSIF NEW.kind = 'refund' THEN
        SELECT supplier_id, document_id INTO owner, target_doc FROM clinic_finance_supplierrefund
        WHERE id = NEW.refund_id;
    ELSE
        SELECT * INTO dl FROM clinic_purchasing_deliverycheckline
        WHERE id = NEW.replacement_line_id;
        SELECT * INTO c FROM clinic_purchasing_deliverycheck WHERE id = dl.check_document_id;
        SELECT item_id INTO returned_item FROM clinic_purchasing_deliverycheckline
        WHERE id = rl.receipt_line_id;
        IF c.status <> 'posted' OR dl.item_id <> returned_item
            OR c.delivery_date < r.dispatch_date THEN
            RAISE EXCEPTION 'clinic: a replacement is a later delivery of the same item'
                USING ERRCODE = 'check_violation';
        END IF;
        owner := c.supplier_id;
        target_doc := c.posted_document_id;
        SELECT COALESCE(SUM(l.quantity), 0) INTO linked FROM {LINK} l
        WHERE l.replacement_line_id = NEW.replacement_line_id
            AND NOT EXISTS (SELECT 1 FROM clinic_operations_posteddocument x
                            WHERE x.reversal_of_id = l.document_id);
        IF linked + NEW.quantity > COALESCE(dl.accepted_base, 0) THEN
            RAISE EXCEPTION 'clinic: a replacement delivery is counted once'
                USING ERRCODE = 'check_violation';
        END IF;
    END IF;
    IF d.purpose <> 'post' OR NOT (d.doc_type = 'finance.return_settlement'
        OR (NEW.kind = 'credit' AND d.id = target_doc)) THEN
        RAISE EXCEPTION 'clinic: a return link belongs to a posted settlement document'
            USING ERRCODE = 'check_violation';
    END IF;
    standing := NOT EXISTS (SELECT 1 FROM clinic_operations_posteddocument x
                            WHERE x.reversal_of_id IN (r.document_id, target_doc));
    IF owner IS DISTINCT FROM r.supplier_id OR NOT standing THEN
        RAISE EXCEPTION 'clinic: a return is settled by its own supplier''s standing documents'
            USING ERRCODE = 'check_violation';
    END IF;
    SELECT COALESCE(SUM(l.quantity), 0) INTO linked FROM {LINK} l
    WHERE l.return_line_id = NEW.return_line_id
        AND NOT EXISTS (SELECT 1 FROM clinic_operations_posteddocument x
                        WHERE x.reversal_of_id = l.document_id);
    IF linked + NEW.quantity > rl.quantity THEN
        RAISE EXCEPTION 'clinic: settlement links exceed the returned quantity'
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER {LINK}_guard BEFORE INSERT ON {LINK}
    FOR EACH ROW EXECUTE FUNCTION clinic_return_link_guard();
"""

DROP_FUNCTIONS = f"""
DROP TRIGGER {LINK}_guard ON {LINK};
DROP FUNCTION clinic_return_link_guard();
"""


class Migration(migrations.Migration):
    dependencies = [
        ("clinic_finance", "0015_return_settlement_links"),
        ("clinic_purchasing", "0007_supplier_return_guards"),
    ]
    operations = [
        sql(*refuse_change_trigger(LINK)),
        narrow_runtime(LINK),
        sql(FUNCTIONS, DROP_FUNCTIONS),
        sql(
            f"CREATE TRIGGER {LINK}_period BEFORE INSERT ON {LINK} FOR EACH ROW "
            "EXECUTE FUNCTION clinic_child_period_open();",
            f"DROP TRIGGER {LINK}_period ON {LINK};",
        ),
    ]
