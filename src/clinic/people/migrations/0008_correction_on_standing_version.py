"""S08 guard: a correction replaces the latest standing version (review round 1, finding 1).

Replaces the accrual update guard of migration 0007 with one that also refuses a correction
whose replaced version was reversed, or that a later posted, unreversed version of the same
chain already replaced. The guard reads the chain as committed when the statement that marks
the correction posted runs. It sees a reversal committed before that statement; it does not
wait for one in flight. Waiting is the service's lock on the version documents (D08-19), and
without that lock this guard catches the reversal only when the correction happens to queue
behind it on the payroll accounts (lock-removal experiment E7). Decision record D08-10, D08-19.
"""

from __future__ import annotations

import importlib

from django.db import migrations

from clinic.operations.dbguards import sql

ORIGINAL = importlib.import_module("clinic.people.migrations.0004_accrual_guards")
EARLIER = importlib.import_module("clinic.people.migrations.0007_correction_guards")

_ANCHOR = "        IF NEW.delta_minor > 0 THEN\n"

_STANDING = """        IF EXISTS (SELECT 1 FROM clinic_operations_posteddocument r
                   WHERE r.reversal_of_id = prev.posted_document_id)
            OR EXISTS (SELECT 1 FROM clinic_people_payaccrual a
                   WHERE a.corrects_id = NEW.corrects_id AND a.id <> NEW.id
                     AND a.status = 'posted' AND a.version_no > prev.version_no
                     AND NOT EXISTS (SELECT 1 FROM clinic_operations_posteddocument r
                                     WHERE r.reversal_of_id = a.posted_document_id)) THEN
            RAISE EXCEPTION 'clinic: a correction replaces the latest standing version'
                USING ERRCODE = 'check_violation';
        END IF;
"""


def _previous() -> str:
    text: str = EARLIER._replaced(ORIGINAL.ACCRUAL_UPDATE)
    return text


def _replaced(body: str) -> str:
    if body.count(_ANCHOR) != 1:
        raise RuntimeError("migration 0007's guard text changed; rewrite this migration")
    return body.replace(_ANCHOR, _STANDING + _ANCHOR)


class Migration(migrations.Migration):
    dependencies = [("clinic_people", "0007_correction_guards")]

    operations = [sql(_replaced(_previous()), _previous())]
