"""S06 guards tightened after the root's gate round 1 (S06 decision record D06-20 to D06-27).

The functions of migrations 0010 and 0018 are replaced (CREATE OR REPLACE) with full texts, so
the earlier texts stay the reverse:

- Opening cutoff, both directions (G06-01). Under the supplier's row lock: posting an opening
  is refused while a standing invoice, credit, payment or refund of the supplier is dated on or
  before its cutoff; and posting an invoice, or inserting a supplier credit, refund or supplier
  payment (S07's payment table, supplier counterparties only), dated on or before a standing
  opening's cutoff is refused. Both sides lock the supplier row, so whichever commits second
  sees the other.
- An invoice or opening row is inserted only as a draft (G06-06): their posting checks ran on
  UPDATE only, so a row inserted as posted skipped them.
- A match locks the supplier row before measuring what is unbilled, and a replacement linked to
  a return is not billable (G06-03, G06-07). A match records the receipt line's reference cost
  (the other standing invoices' price for it, else its layer's cost) and its price difference;
  a non-zero difference is a reviewed variance (G06-04). The reviewer of a posted invoice is the
  person who posted it (G06-07).
- A credit or refund link settles at most the units its value covers at the receipt line's
  unit value, and is refused where no value exists; the links of a credit and of the refunds
  drawn from it count no more than the credit; a replacement counts only unbilled quantity of
  the later delivery (G06-02, G06-03).
- The supplier row is locked FOR NO KEY UPDATE, here and in the services (and in the credit
  guard of migration 0012, replaced here the same way): it is a mutex between the supplier's
  S06 commands, and FOR UPDATE also queued every insert that references the supplier (a
  foreign-key KEY SHARE lock), so a command holding the supplier row and waiting on stock
  layers or a settlement could deadlock with one holding those and inserting such a row.
"""

from __future__ import annotations

import importlib

from django.db import migrations

from clinic.operations.dbguards import SEARCH_PATH, sql


def _function(migration: str, name: str) -> str:
    """The ``CREATE FUNCTION name()`` text of an earlier migration, as CREATE OR REPLACE."""
    source: str = importlib.import_module(f"clinic.finance.migrations.{migration}").FUNCTIONS
    start = source.index(f"CREATE FUNCTION {name}()")
    end = source.index("$$;", start) + 3
    return source[start:end].replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION", 1)


_REVIEW = importlib.import_module("clinic.finance.migrations.0018_supplier_guard_review")
INVOICE_OLD: str = _REVIEW.INVOICE_NEW
OPENING_OLD: str = _REVIEW.OPENING_NEW
LINK_OLD: str = _REVIEW.LINK_NEW
MATCH_OLD = _function("0010_supplier_invoice_guards", "clinic_invoice_match_guard")
_CREDIT_LOCK = "PERFORM 1 FROM clinic_purchasing_supplier WHERE id = NEW.supplier_id FOR UPDATE;"
CREDIT_OLD = _function("0012_credit_opening_guards", "clinic_supplier_credit_guard")
if CREDIT_OLD.count(_CREDIT_LOCK) != 1:
    raise RuntimeError("Guard text not found once.")
CREDIT_NEW = CREDIT_OLD.replace(
    _CREDIT_LOCK, _CREDIT_LOCK.replace("FOR UPDATE", "FOR NO KEY UPDATE")
)

STANDING = """NOT EXISTS (SELECT 1 FROM clinic_operations_posteddocument x
                        WHERE x.reversal_of_id = {column})"""


def _standing(column: str) -> str:
    return STANDING.format(column=column)


def _opening_covers(owner: str, dated: str) -> str:
    """A standing posted opening of the supplier whose cutoff is on or after the date.

    Inlined into each trigger: a helper function would need EXECUTE for the runtime role,
    which is kept to S01's check helpers.
    """
    return f"""EXISTS (SELECT 1 FROM clinic_finance_supplieropening p
            WHERE p.supplier_id = {owner} AND p.status = 'posted' AND p.cutoff_date >= {dated}
                AND {_standing("p.posted_document_id")})"""


OPENING_AT = f"""
CREATE FUNCTION clinic_supplier_dated_guard() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
DECLARE owner uuid; dated date;
BEGIN
    IF TG_TABLE_NAME = 'clinic_finance_payment' THEN
        SELECT CASE WHEN s.counterparty_kind = 'supplier' THEN s.counterparty_id END
        INTO owner FROM clinic_finance_settlement s WHERE s.id = NEW.settlement_id;
        dated := NEW.paid_date;
    ELSIF TG_TABLE_NAME = 'clinic_finance_suppliercredit' THEN
        owner := NEW.supplier_id;
        dated := NEW.credit_date;
    ELSE
        owner := NEW.supplier_id;
        dated := NEW.received_date;
    END IF;
    IF owner IS NULL THEN
        RETURN NEW;
    END IF;
    PERFORM 1 FROM clinic_purchasing_supplier WHERE id = owner FOR NO KEY UPDATE;
    IF {_opening_covers("owner", "dated")} THEN
        RAISE EXCEPTION 'clinic: an opening balance of this supplier already contains %', dated
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END
$$;
"""

DATED_TABLES = (
    "clinic_finance_suppliercredit",
    "clinic_finance_supplierrefund",
    "clinic_finance_payment",
)
DATED_TRIGGERS = "\n".join(
    f"CREATE TRIGGER {table}_opening_cutoff BEFORE INSERT ON {table}\n"
    "    FOR EACH ROW EXECUTE FUNCTION clinic_supplier_dated_guard();"
    for table in DATED_TABLES
)
DROP_DATED_TRIGGERS = "\n".join(
    f"DROP TRIGGER {table}_opening_cutoff ON {table};" for table in DATED_TABLES
)
DROP_OPENING_AT = """
DROP FUNCTION clinic_supplier_dated_guard();
"""

INVOICE_NEW = f"""CREATE OR REPLACE FUNCTION clinic_invoice_draft_guard() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
DECLARE total bigint; o clinic_finance_obligation%ROWTYPE;
    d clinic_operations_posteddocument%ROWTYPE;
BEGIN
    IF TG_OP = 'INSERT' THEN
        IF NEW.status <> 'draft' OR NEW.posted_document_id IS NOT NULL THEN
            RAISE EXCEPTION 'clinic: an invoice is entered as a draft and posted by its command'
                USING ERRCODE = 'check_violation';
        END IF;
        RETURN NEW;
    END IF;
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'clinic: an invoice draft is abandoned, never deleted'
            USING ERRCODE = 'restrict_violation';
    END IF;
    IF OLD.status <> 'draft' THEN
        RAISE EXCEPTION 'clinic: a % invoice does not change', OLD.status
            USING ERRCODE = 'restrict_violation';
    END IF;
    IF NEW.status = 'posted' THEN
        SELECT COALESCE(SUM(amount_minor), 0) INTO total
        FROM clinic_finance_supplierinvoiceline WHERE invoice_id = NEW.id;
        IF total <> NEW.stated_total_minor THEN
            RAISE EXCEPTION 'clinic: invoice lines % differ from its total %', total,
                NEW.stated_total_minor USING ERRCODE = 'check_violation';
        END IF;
        SELECT * INTO o FROM clinic_finance_obligation WHERE id = NEW.obligation_id;
        IF o.id IS NULL OR o.document_id <> NEW.posted_document_id
            OR o.amount_minor <> NEW.stated_total_minor OR o.kind <> 'supplier_invoice'
            OR o.counterparty_kind <> 'supplier' OR o.counterparty_id <> NEW.supplier_id THEN
            RAISE EXCEPTION 'clinic: a posted invoice owns its supplier obligation of its total'
                USING ERRCODE = 'check_violation';
        END IF;
        SELECT * INTO d FROM clinic_operations_posteddocument WHERE id = NEW.posted_document_id;
        IF d.id IS NULL OR d.doc_type <> 'finance.supplier_invoice' OR d.purpose <> 'post' THEN
            RAISE EXCEPTION 'clinic: an invoice is posted by its own supplier-invoice document'
                USING ERRCODE = 'check_violation';
        END IF;
        IF EXISTS (
            SELECT 1 FROM clinic_finance_supplierinvoiceline l
            WHERE l.invoice_id = NEW.id AND l.kind = 'receipt'
                AND (SELECT COUNT(*) FROM clinic_finance_invoicematch m
                     WHERE m.invoice_line_id = l.id
                         AND m.document_id = NEW.posted_document_id) <> 1
        ) THEN
            RAISE EXCEPTION 'clinic: every receipt line of a posted invoice has its match'
                USING ERRCODE = 'check_violation';
        END IF;
        PERFORM 1 FROM clinic_purchasing_supplier WHERE id = NEW.supplier_id FOR NO KEY UPDATE;
        IF EXISTS (
            SELECT 1 FROM clinic_finance_supplierinvoice i
            WHERE i.supplier_id = NEW.supplier_id AND i.reference_key = NEW.reference_key
                AND i.status = 'posted' AND i.id <> NEW.id
                AND {_standing("i.posted_document_id")}
        ) OR EXISTS (
            SELECT 1 FROM clinic_finance_supplieropening p
            WHERE p.supplier_id = NEW.supplier_id AND p.reference_key = NEW.reference_key
                AND p.status = 'posted' AND p.kind = 'payable' AND p.basis = 'detailed'
                AND {_standing("p.posted_document_id")}
        ) THEN
            RAISE EXCEPTION 'clinic: supplier reference % is already posted', NEW.reference
                USING ERRCODE = 'check_violation';
        END IF;
        IF {_opening_covers("NEW.supplier_id", "NEW.invoice_date")} THEN
            RAISE EXCEPTION 'clinic: an opening balance of this supplier already contains %',
                NEW.invoice_date USING ERRCODE = 'check_violation';
        END IF;
        IF (EXISTS (SELECT 1 FROM clinic_finance_supplierinvoiceline
                    WHERE invoice_id = NEW.id AND kind = 'charge')
            OR EXISTS (SELECT 1 FROM clinic_finance_invoicematch m
                       JOIN clinic_finance_supplierinvoiceline l ON l.id = m.invoice_line_id
                       WHERE l.invoice_id = NEW.id
                           AND (m.over_quantity > 0 OR m.price_difference_minor <> 0)))
            AND (NEW.reviewed_by_id IS NULL OR NEW.reviewed_by_id = NEW.created_by_id
                 OR NEW.mismatch_reason = '') THEN
            RAISE EXCEPTION 'clinic: an invoice variance is reviewed by a second person'
                USING ERRCODE = 'check_violation';
        END IF;
        IF NEW.reviewed_by_id IS NOT NULL AND NEW.reviewed_by_id <> d.posted_by_id THEN
            RAISE EXCEPTION 'clinic: the person who reviews an invoice variance posts it'
                USING ERRCODE = 'check_violation';
        END IF;
    END IF;
    RETURN NEW;
END
$$;"""

OPENING_NEW = f"""CREATE OR REPLACE FUNCTION clinic_supplier_opening_guard() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
DECLARE o clinic_finance_obligation%ROWTYPE; s clinic_finance_settlement%ROWTYPE;
BEGIN
    IF TG_OP = 'INSERT' THEN
        IF NEW.status <> 'draft' OR NEW.posted_document_id IS NOT NULL THEN
            RAISE EXCEPTION 'clinic: an opening is entered as a draft and posted by its command'
                USING ERRCODE = 'check_violation';
        END IF;
        RETURN NEW;
    END IF;
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'clinic: an opening draft is abandoned, never deleted'
            USING ERRCODE = 'restrict_violation';
    END IF;
    IF OLD.status <> 'draft' THEN
        RAISE EXCEPTION 'clinic: a % opening does not change', OLD.status
            USING ERRCODE = 'restrict_violation';
    END IF;
    IF NEW.status = 'posted' THEN
        IF NEW.kind = 'payable' THEN
            SELECT * INTO o FROM clinic_finance_obligation WHERE id = NEW.obligation_id;
            IF o.id IS NULL OR o.document_id <> NEW.posted_document_id OR o.kind <> 'opening'
                OR o.amount_minor <> NEW.amount_minor OR o.counterparty_kind <> 'supplier'
                OR o.counterparty_id <> NEW.supplier_id THEN
                RAISE EXCEPTION 'clinic: a payable opening owns its opening obligation'
                    USING ERRCODE = 'check_violation';
            END IF;
        ELSE
            SELECT * INTO s FROM clinic_finance_settlement WHERE id = NEW.settlement_id;
            IF s.id IS NULL OR s.document_id <> NEW.posted_document_id OR s.kind <> 'opening'
                OR s.amount_minor <> NEW.amount_minor OR s.counterparty_kind <> 'supplier'
                OR s.counterparty_id <> NEW.supplier_id THEN
                RAISE EXCEPTION 'clinic: an advance or credit opening owns its settlement'
                    USING ERRCODE = 'check_violation';
            END IF;
        END IF;
        PERFORM 1 FROM clinic_purchasing_supplier WHERE id = NEW.supplier_id FOR NO KEY UPDATE;
        IF EXISTS (
            SELECT 1 FROM clinic_finance_supplieropening p
            WHERE p.supplier_id = NEW.supplier_id AND p.status = 'posted' AND p.id <> NEW.id
                AND {_standing("p.posted_document_id")}
                AND (p.cutoff_date <> NEW.cutoff_date
                     OR (p.kind = NEW.kind AND (p.basis = 'aggregate' OR NEW.basis = 'aggregate'))
                     OR (p.kind = NEW.kind AND NEW.basis = 'detailed' AND NEW.kind = 'payable'
                         AND p.reference_key = NEW.reference_key))
        ) THEN
            RAISE EXCEPTION 'clinic: supplier openings overlap or differ in cutoff'
                USING ERRCODE = 'check_violation';
        END IF;
        IF NEW.kind = 'payable' AND NEW.basis = 'detailed' AND EXISTS (
            SELECT 1 FROM clinic_finance_supplierinvoice i
            WHERE i.supplier_id = NEW.supplier_id AND i.reference_key = NEW.reference_key
                AND i.status = 'posted' AND {_standing("i.posted_document_id")}
        ) THEN
            RAISE EXCEPTION 'clinic: supplier reference % is already posted', NEW.reference
                USING ERRCODE = 'check_violation';
        END IF;
        IF EXISTS (
            SELECT 1 FROM clinic_finance_supplierinvoice i
            WHERE i.supplier_id = NEW.supplier_id AND i.status = 'posted'
                AND i.invoice_date <= NEW.cutoff_date AND {_standing("i.posted_document_id")}
        ) OR EXISTS (
            SELECT 1 FROM clinic_finance_suppliercredit c
            WHERE c.supplier_id = NEW.supplier_id AND c.credit_date <= NEW.cutoff_date
                AND {_standing("c.document_id")}
        ) OR EXISTS (
            SELECT 1 FROM clinic_finance_supplierrefund f
            WHERE f.supplier_id = NEW.supplier_id AND f.received_date <= NEW.cutoff_date
                AND {_standing("f.document_id")}
        ) OR EXISTS (
            SELECT 1 FROM clinic_finance_payment y
            JOIN clinic_finance_settlement t ON t.id = y.settlement_id
            WHERE t.counterparty_kind = 'supplier' AND t.counterparty_id = NEW.supplier_id
                AND y.paid_date <= NEW.cutoff_date AND {_standing("y.document_id")}
        ) THEN
            RAISE EXCEPTION 'clinic: this supplier has documents dated on or before the cutoff %',
                NEW.cutoff_date USING ERRCODE = 'check_violation';
        END IF;
    END IF;
    RETURN NEW;
END
$$;"""

# The receipt line's reference cost, excluding the matches of ``exclude`` (a document id or
# NULL): the standing matches' amount over quantity, else the receipt layer's own cost.
REFERENCE = """    SELECT COALESCE(SUM(m.quantity), 0), COALESCE(SUM(m.amount_minor), 0) INTO q, a
    FROM clinic_finance_invoicematch m
    WHERE m.receipt_line_id = {line}.id AND m.document_id IS DISTINCT FROM {exclude}
        AND NOT EXISTS (SELECT 1 FROM clinic_operations_posteddocument x
                        WHERE x.reversal_of_id = m.document_id);
    IF q > 0 THEN
        {target} := round(a / q, 6);
    ELSE
        SELECT sl.unit_cost INTO {target} FROM clinic_inventory_stocklayer sl
        JOIN clinic_inventory_stockmovement mv ON mv.id = sl.created_by_id
        WHERE mv.kind = 'receipt' AND mv.document_id = {check}.posted_document_id
            AND mv.line_no = {line}.line_no
        LIMIT 1;
    END IF;"""

MATCH_NEW = f"""CREATE OR REPLACE FUNCTION clinic_invoice_match_guard() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
DECLARE l clinic_finance_supplierinvoiceline%ROWTYPE; inv clinic_finance_supplierinvoice%ROWTYPE;
    r clinic_purchasing_deliverycheckline%ROWTYPE; c clinic_purchasing_deliverycheck%ROWTYPE;
    billed numeric; replaced numeric; unbilled numeric; q numeric; a numeric;
    reference numeric; difference bigint := 0;
BEGIN
    SELECT * INTO l FROM clinic_finance_supplierinvoiceline WHERE id = NEW.invoice_line_id;
    SELECT * INTO inv FROM clinic_finance_supplierinvoice WHERE id = l.invoice_id;
    SELECT * INTO r FROM clinic_purchasing_deliverycheckline WHERE id = NEW.receipt_line_id;
    SELECT * INTO c FROM clinic_purchasing_deliverycheck WHERE id = r.check_document_id;
    IF l.kind <> 'receipt' OR l.receipt_line_id <> NEW.receipt_line_id
        OR l.quantity <> NEW.quantity OR l.amount_minor <> NEW.amount_minor THEN
        RAISE EXCEPTION 'clinic: a match repeats its invoice line'
            USING ERRCODE = 'check_violation';
    END IF;
    IF c.status <> 'posted' OR c.supplier_id <> inv.supplier_id
        OR EXISTS (SELECT 1 FROM clinic_operations_posteddocument d
                   WHERE d.reversal_of_id = c.posted_document_id) THEN
        RAISE EXCEPTION 'clinic: a match is to a standing receipt of the invoice''s supplier'
            USING ERRCODE = 'check_violation';
    END IF;
    PERFORM 1 FROM clinic_purchasing_supplier WHERE id = inv.supplier_id FOR NO KEY UPDATE;
    SELECT COALESCE(SUM(m.quantity), 0) INTO billed FROM clinic_finance_invoicematch m
    WHERE m.receipt_line_id = NEW.receipt_line_id AND {_standing("m.document_id")};
    SELECT COALESCE(SUM(k.quantity), 0) INTO replaced FROM clinic_finance_returnsettlementlink k
    WHERE k.replacement_line_id = NEW.receipt_line_id AND {_standing("k.document_id")};
    unbilled := COALESCE(r.accepted_base, 0) - billed - replaced;
    IF NEW.unbilled_before <> unbilled
        OR NEW.over_quantity <> GREATEST(0, NEW.quantity - GREATEST(0, unbilled)) THEN
        RAISE EXCEPTION 'clinic: a match records the unbilled quantity % it found', unbilled
            USING ERRCODE = 'check_violation';
    END IF;
{REFERENCE.format(line="r", exclude="NEW.document_id", check="c", target="reference")}
    IF reference IS NOT NULL THEN
        difference := NEW.amount_minor - round(NEW.quantity * reference);
    END IF;
    IF NEW.reference_unit_cost IS DISTINCT FROM reference
        OR NEW.price_difference_minor <> difference THEN
        RAISE EXCEPTION 'clinic: a match records the reference cost % it was compared with',
            reference USING ERRCODE = 'check_violation';
    END IF;
    IF (NEW.over_quantity > 0 OR NEW.price_difference_minor <> 0)
        AND (inv.reviewed_by_id IS NULL OR inv.reviewed_by_id = inv.created_by_id) THEN
        RAISE EXCEPTION 'clinic: an over-quantity or a price difference is a reviewed variance'
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END
$$;"""

LINK = "clinic_finance_returnsettlementlink"

LINK_NEW = f"""CREATE OR REPLACE FUNCTION clinic_return_link_guard() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
DECLARE d clinic_operations_posteddocument%ROWTYPE; rl clinic_purchasing_supplierreturnline%ROWTYPE;
    r clinic_purchasing_supplierreturn%ROWTYPE; owner uuid; standing boolean;
    target_doc uuid; linked numeric; dl clinic_purchasing_deliverycheckline%ROWTYPE;
    c clinic_purchasing_deliverycheck%ROWTYPE; returned_item uuid;
    cap bigint; cur varchar; counted bigint := 0; returned_check uuid;
    pool uuid; pool_cap bigint; pooled bigint := 0; billed numeric; unit numeric;
    q numeric; a numeric; rline clinic_purchasing_deliverycheckline%ROWTYPE;
    rc clinic_purchasing_deliverycheck%ROWTYPE;
BEGIN
    SELECT * INTO rl FROM clinic_purchasing_supplierreturnline WHERE id = NEW.return_line_id;
    SELECT * INTO r FROM clinic_purchasing_supplierreturn WHERE id = rl.supplier_return_id;
    PERFORM 1 FROM clinic_purchasing_supplier WHERE id = r.supplier_id FOR NO KEY UPDATE;
    SELECT * INTO d FROM clinic_operations_posteddocument WHERE id = NEW.document_id;
    IF NEW.kind = 'credit' THEN
        SELECT supplier_id, document_id, amount_minor, currency_code, settlement_id
        INTO owner, target_doc, cap, cur, pool FROM clinic_finance_suppliercredit
        WHERE id = NEW.credit_id;
        pool_cap := cap;
    ELSIF NEW.kind = 'refund' THEN
        SELECT supplier_id, document_id, amount_minor, currency_code, settlement_id
        INTO owner, target_doc, cap, cur, pool FROM clinic_finance_supplierrefund
        WHERE id = NEW.refund_id;
        SELECT COALESCE(SUM(l.amount_minor), 0) INTO counted FROM {LINK} l
        WHERE l.refund_id = NEW.refund_id AND {_standing("l.document_id")};
        SELECT amount_minor INTO pool_cap FROM clinic_finance_suppliercredit
        WHERE settlement_id = pool;
    ELSE
        SELECT * INTO dl FROM clinic_purchasing_deliverycheckline
        WHERE id = NEW.replacement_line_id;
        SELECT * INTO c FROM clinic_purchasing_deliverycheck WHERE id = dl.check_document_id;
        SELECT item_id, check_document_id INTO returned_item, returned_check
        FROM clinic_purchasing_deliverycheckline WHERE id = rl.receipt_line_id;
        IF c.status <> 'posted' OR dl.item_id <> returned_item
            OR dl.id = rl.receipt_line_id OR c.id = returned_check
            OR c.delivery_date < r.dispatch_date THEN
            RAISE EXCEPTION 'clinic: a replacement is a later delivery of the same item'
                USING ERRCODE = 'check_violation';
        END IF;
        owner := c.supplier_id;
        target_doc := c.posted_document_id;
        SELECT COALESCE(SUM(l.quantity), 0) INTO linked FROM {LINK} l
        WHERE l.replacement_line_id = NEW.replacement_line_id AND {_standing("l.document_id")};
        SELECT COALESCE(SUM(m.quantity), 0) INTO billed FROM clinic_finance_invoicematch m
        WHERE m.receipt_line_id = NEW.replacement_line_id AND {_standing("m.document_id")};
        IF linked + billed + NEW.quantity > COALESCE(dl.accepted_base, 0) THEN
            RAISE EXCEPTION 'clinic: a replacement counts unbilled goods of a delivery once'
                USING ERRCODE = 'check_violation';
        END IF;
    END IF;
    IF d.purpose <> 'post' OR NOT (d.doc_type = 'finance.return_settlement'
        OR (NEW.kind = 'credit' AND d.id = target_doc)) THEN
        RAISE EXCEPTION 'clinic: a return link belongs to a posted settlement document'
            USING ERRCODE = 'check_violation';
    END IF;
    IF NEW.kind IN ('credit', 'refund') THEN
        IF pool_cap IS NOT NULL THEN
            SELECT COALESCE(SUM(l.amount_minor), 0) INTO pooled FROM {LINK} l
            LEFT JOIN clinic_finance_suppliercredit sc ON sc.id = l.credit_id
            LEFT JOIN clinic_finance_supplierrefund sf ON sf.id = l.refund_id
            WHERE (sc.settlement_id = pool OR sf.settlement_id = pool)
                AND {_standing("l.document_id")};
        END IF;
        IF NEW.currency_code IS DISTINCT FROM cur OR counted + NEW.amount_minor > cap
            OR (pool_cap IS NOT NULL AND pooled + NEW.amount_minor > pool_cap) THEN
            RAISE EXCEPTION 'clinic: return links count no more than the credit or refund'
                USING ERRCODE = 'check_violation';
        END IF;
        SELECT * INTO rline FROM clinic_purchasing_deliverycheckline WHERE id = rl.receipt_line_id;
        SELECT * INTO rc FROM clinic_purchasing_deliverycheck WHERE id = rline.check_document_id;
{REFERENCE.format(line="rline", exclude="NULL::uuid", check="rc", target="unit")}
        IF unit IS NULL OR round(NEW.quantity * unit) > NEW.amount_minor THEN
            RAISE EXCEPTION 'clinic: a credit or refund link settles only the units it covers'
                USING ERRCODE = 'check_violation';
        END IF;
    END IF;
    PERFORM 1 FROM clinic_operations_posteddocument
    WHERE id IN (r.document_id, target_doc) ORDER BY id FOR SHARE;
    standing := NOT EXISTS (SELECT 1 FROM clinic_operations_posteddocument x
                            WHERE x.reversal_of_id IN (r.document_id, target_doc));
    IF owner IS DISTINCT FROM r.supplier_id OR NOT standing THEN
        RAISE EXCEPTION 'clinic: a return is settled by its own supplier''s standing documents'
            USING ERRCODE = 'check_violation';
    END IF;
    SELECT COALESCE(SUM(l.quantity), 0) INTO linked FROM {LINK} l
    WHERE l.return_line_id = NEW.return_line_id AND {_standing("l.document_id")};
    IF linked + NEW.quantity > rl.quantity THEN
        RAISE EXCEPTION 'clinic: settlement links exceed the returned quantity'
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END
$$;"""


def _retime(table: str, function: str, old: str, new: str) -> migrations.RunSQL:
    name = f"{table}_guard"
    return sql(
        f"DROP TRIGGER {name} ON {table};\n"
        f"CREATE TRIGGER {name} {new} ON {table} FOR EACH ROW EXECUTE FUNCTION {function}();",
        f"DROP TRIGGER {name} ON {table};\n"
        f"CREATE TRIGGER {name} {old} ON {table} FOR EACH ROW EXECUTE FUNCTION {function}();",
    )


class Migration(migrations.Migration):
    dependencies = [("clinic_finance", "0019_match_price_reference")]
    operations = [
        sql(OPENING_AT, DROP_OPENING_AT),
        sql(DATED_TRIGGERS, DROP_DATED_TRIGGERS),
        sql(INVOICE_NEW, INVOICE_OLD),
        sql(OPENING_NEW, OPENING_OLD),
        sql(MATCH_NEW, MATCH_OLD),
        sql(LINK_NEW, LINK_OLD),
        sql(CREDIT_NEW, CREDIT_OLD),
        _retime(
            "clinic_finance_supplierinvoice",
            "clinic_invoice_draft_guard",
            "BEFORE UPDATE OR DELETE",
            "BEFORE INSERT OR UPDATE OR DELETE",
        ),
        _retime(
            "clinic_finance_supplieropening",
            "clinic_supplier_opening_guard",
            "BEFORE UPDATE OR DELETE",
            "BEFORE INSERT OR UPDATE OR DELETE",
        ),
    ]
