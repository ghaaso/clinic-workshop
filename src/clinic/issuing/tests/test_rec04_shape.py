"""The S04 part of fixture REC-04 (T06; implementation plan, notebook fixtures): the bill lines
of the doctor's Video 4 example entered from the bill book in count-derived mode. S04 records
them exactly as written, with their dates, as period lines linked to no issue; assigning the
two boundary lines (24 September and 2 October) to a period, and the reconciliation itself,
belong to S05. The quantities are the fixture's arithmetic, not clinic data."""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from clinic.issuing import references
from clinic.issuing.models import BillLine
from clinic.issuing.testing import IssueWorld

pytestmark = pytest.mark.django_db

# Six lines dated 25 September to 1 October, one dated 2 October (a count day) and one added
# line dated 24 September (the previous count day).
DATES = [date(2026, 9, 25) + timedelta(days=n) for n in range(6)] + [
    date(2026, 10, 2),
    date(2026, 9, 24),
]


def test_rec04_bill_lines_are_recorded_as_written_and_left_for_period_assignment(
    issue_world: IssueWorld,
) -> None:
    w = issue_world
    for number, day in enumerate(DATES, start=1):
        entry = w.bill_entry(
            book="SYN-BOOK-V4", number=f"{number:04}", bill_date=day, lines=[(w.item, "1")]
        )
        w.record(entry)
    lines = references.unlinked_period_lines().filter(item=w.item).select_related("bill")
    assert sorted(line.bill.bill_date for line in lines) == sorted(DATES)
    assert sum(line.quantity for line in lines) == 8
    assert {line.bill.mode for line in lines} == {"count_derived"}
    in_window = [d for d in DATES if date(2026, 9, 24) < d <= date(2026, 10, 2)]
    assert len(in_window) == 7, "the period the reviewer confirms holds seven (S05's rule)"
    assert BillLine.objects.filter(links__isnull=False).count() == 0
