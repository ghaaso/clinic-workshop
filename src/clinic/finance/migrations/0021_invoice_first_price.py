"""S06 invoice price guards after the root's gate round 2 (decision record D06-28, Z1 and Z2).

The invoice and match guard functions of migration 0020 are replaced (CREATE OR REPLACE),
built from its text, so that text stays the reverse:

- a match to a receipt line with no reference cost (its delivery's first price: S03 receipts
  carry no cost) is a variance, reviewed by a second person, like a price difference (Z1);
- an invoice posts only reviewed if, for any receipt line, the total it bills differs from the
  total quantity at the reference cost, so rounding each line on its own cannot hide a
  difference (Z2).
"""

from __future__ import annotations

import importlib

from django.db import migrations

from clinic.operations.dbguards import sql

_GATE = importlib.import_module("clinic.finance.migrations.0020_supplier_guard_gate")
INVOICE_OLD: str = _GATE.INVOICE_NEW
MATCH_OLD: str = _GATE.MATCH_NEW


def _replace(text: str, before: str, after: str) -> str:
    if text.count(before) != 1:
        raise RuntimeError("Guard text not found once.")
    return text.replace(before, after)


INVOICE_NEW = _replace(
    INVOICE_OLD,
    """                       WHERE l.invoice_id = NEW.id
                           AND (m.over_quantity > 0 OR m.price_difference_minor <> 0)))""",
    """                       WHERE l.invoice_id = NEW.id
                           AND (m.over_quantity > 0 OR m.price_difference_minor <> 0
                                OR m.reference_unit_cost IS NULL))
            OR EXISTS (SELECT 1 FROM (
                           SELECT MAX(m.reference_unit_cost) AS reference,
                               SUM(m.quantity) AS quantity, SUM(m.amount_minor) AS amount
                           FROM clinic_finance_invoicematch m
                           JOIN clinic_finance_supplierinvoiceline l ON l.id = m.invoice_line_id
                           WHERE l.invoice_id = NEW.id
                           GROUP BY m.receipt_line_id) g
                       WHERE g.amount <> round(g.quantity * g.reference)))""",
)
MATCH_NEW = _replace(
    MATCH_OLD,
    "    IF (NEW.over_quantity > 0 OR NEW.price_difference_minor <> 0)\n",
    "    IF (NEW.over_quantity > 0 OR NEW.price_difference_minor <> 0 OR reference IS NULL)\n",
)


class Migration(migrations.Migration):
    dependencies = [("clinic_finance", "0020_supplier_guard_gate")]
    operations = [sql(INVOICE_NEW, INVOICE_OLD), sql(MATCH_NEW, MATCH_OLD)]
