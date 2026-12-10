"""S06 guards tightened after review round 1 (S06 decision record D06-05, D06-14, D06-17).

The functions of migrations 0010, 0012 and 0016 are replaced (CREATE OR REPLACE), each built
from its earlier text with the additions below, so the earlier text stays the reverse:

- Posting an invoice: its document is a posted ``finance.supplier_invoice``; every receipt line
  of the invoice has exactly one match under that document (so the over-quantity a match
  records cannot be skipped by inserting none); and its reference is not a standing detailed
  opening payable's of the same supplier (review R4, R5).
- Posting a detailed opening payable: its reference is not a standing posted invoice's of the
  same supplier (review R4).
- A return link: the return's document and the settling document are locked FOR SHARE before
  they are checked as standing (a reversal locks the document it reverses FOR UPDATE; review
  R1); a replacement is another delivery than the one the goods came from (review R2); a credit
  or refund link counts a value in that credit's or refund's currency, and the standing links of
  one credit or refund never count more than its amount (review R3).
"""

from __future__ import annotations

import importlib

from django.db import migrations

from clinic.operations.dbguards import sql


def _function(migration: str, name: str) -> str:
    """The ``CREATE FUNCTION name()`` text of an earlier migration, as CREATE OR REPLACE."""
    source: str = importlib.import_module(f"clinic.finance.migrations.{migration}").FUNCTIONS
    start = source.index(f"CREATE FUNCTION {name}()")
    end = source.index("$$;", start) + 3
    return source[start:end].replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION", 1)


def _edit(text: str, *pairs: tuple[str, str]) -> str:
    for old, new in pairs:
        if text.count(old) != 1:
            raise RuntimeError(f"Guard text not found once: {old[:60]!r}")
        text = text.replace(old, new)
    return text


INVOICE_OLD = _function("0010_supplier_invoice_guards", "clinic_invoice_draft_guard")
INVOICE_NEW = _edit(
    INVOICE_OLD,
    (
        """        PERFORM 1 FROM clinic_purchasing_supplier WHERE id = NEW.supplier_id FOR UPDATE;
""",
        """        IF NOT EXISTS (SELECT 1 FROM clinic_operations_posteddocument d
                       WHERE d.id = NEW.posted_document_id
                           AND d.doc_type = 'finance.supplier_invoice' AND d.purpose = 'post') THEN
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
        PERFORM 1 FROM clinic_purchasing_supplier WHERE id = NEW.supplier_id FOR UPDATE;
""",
    ),
    (
        """                                WHERE r.reversal_of_id = i.posted_document_id)
        ) THEN""",
        """                                WHERE r.reversal_of_id = i.posted_document_id)
        ) OR EXISTS (
            SELECT 1 FROM clinic_finance_supplieropening p
            WHERE p.supplier_id = NEW.supplier_id AND p.reference_key = NEW.reference_key
                AND p.status = 'posted' AND p.kind = 'payable' AND p.basis = 'detailed'
                AND NOT EXISTS (SELECT 1 FROM clinic_operations_posteddocument r
                                WHERE r.reversal_of_id = p.posted_document_id)
        ) THEN""",
    ),
)

OPENING_OLD = _function("0012_credit_opening_guards", "clinic_supplier_opening_guard")
OPENING_NEW = _edit(
    OPENING_OLD,
    (
        """            RAISE EXCEPTION 'clinic: supplier openings overlap or differ in cutoff'
                USING ERRCODE = 'check_violation';
        END IF;
""",
        """            RAISE EXCEPTION 'clinic: supplier openings overlap or differ in cutoff'
                USING ERRCODE = 'check_violation';
        END IF;
        IF NEW.kind = 'payable' AND NEW.basis = 'detailed' AND EXISTS (
            SELECT 1 FROM clinic_finance_supplierinvoice i
            WHERE i.supplier_id = NEW.supplier_id AND i.reference_key = NEW.reference_key
                AND i.status = 'posted'
                AND NOT EXISTS (SELECT 1 FROM clinic_operations_posteddocument r
                                WHERE r.reversal_of_id = i.posted_document_id)
        ) THEN
            RAISE EXCEPTION 'clinic: supplier reference % is already posted', NEW.reference
                USING ERRCODE = 'check_violation';
        END IF;
""",
    ),
)

LINK_OLD = _function("0016_return_link_guards", "clinic_return_link_guard")
LINK_NEW = _edit(
    LINK_OLD,
    (
        "    c clinic_purchasing_deliverycheck%ROWTYPE; returned_item uuid;\n",
        "    c clinic_purchasing_deliverycheck%ROWTYPE; returned_item uuid;\n"
        "    cap bigint; cur varchar; counted bigint; returned_check uuid;\n",
    ),
    (
        "        SELECT supplier_id, document_id INTO owner, target_doc "
        "FROM clinic_finance_suppliercredit\n        WHERE id = NEW.credit_id;",
        """        SELECT supplier_id, document_id, amount_minor, currency_code
        INTO owner, target_doc, cap, cur FROM clinic_finance_suppliercredit
        WHERE id = NEW.credit_id;
        SELECT COALESCE(SUM(l.amount_minor), 0) INTO counted FROM {LINK} l
        WHERE l.credit_id = NEW.credit_id
            AND NOT EXISTS (SELECT 1 FROM clinic_operations_posteddocument x
                            WHERE x.reversal_of_id = l.document_id);""",
    ),
    (
        "        SELECT supplier_id, document_id INTO owner, target_doc "
        "FROM clinic_finance_supplierrefund\n        WHERE id = NEW.refund_id;",
        """        SELECT supplier_id, document_id, amount_minor, currency_code
        INTO owner, target_doc, cap, cur FROM clinic_finance_supplierrefund
        WHERE id = NEW.refund_id;
        SELECT COALESCE(SUM(l.amount_minor), 0) INTO counted FROM {LINK} l
        WHERE l.refund_id = NEW.refund_id
            AND NOT EXISTS (SELECT 1 FROM clinic_operations_posteddocument x
                            WHERE x.reversal_of_id = l.document_id);""",
    ),
    (
        """        SELECT item_id INTO returned_item FROM clinic_purchasing_deliverycheckline
        WHERE id = rl.receipt_line_id;
        IF c.status <> 'posted' OR dl.item_id <> returned_item""",
        """        SELECT item_id, check_document_id INTO returned_item, returned_check
        FROM clinic_purchasing_deliverycheckline WHERE id = rl.receipt_line_id;
        IF c.status <> 'posted' OR dl.item_id <> returned_item
            OR dl.id = rl.receipt_line_id OR c.id = returned_check""",
    ),
    (
        """    standing := NOT EXISTS""",
        """    IF NEW.kind IN ('credit', 'refund') AND (NEW.currency_code IS DISTINCT FROM cur
                                              OR counted + NEW.amount_minor > cap) THEN
        RAISE EXCEPTION 'clinic: return links count no more than the credit or refund'
            USING ERRCODE = 'check_violation';
    END IF;
    PERFORM 1 FROM clinic_operations_posteddocument
    WHERE id IN (r.document_id, target_doc) ORDER BY id FOR SHARE;
    standing := NOT EXISTS""",
    ),
).replace("{LINK}", "clinic_finance_returnsettlementlink")


class Migration(migrations.Migration):
    dependencies = [("clinic_finance", "0017_return_link_value")]
    operations = [
        sql(INVOICE_NEW, INVOICE_OLD),
        sql(OPENING_NEW, OPENING_OLD),
        sql(LINK_NEW, LINK_OLD),
    ]
