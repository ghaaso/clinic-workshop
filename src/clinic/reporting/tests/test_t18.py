"""T18 for S09: reversals, close cutoffs, the clinic time zone against UTC storage, rounding
residuals in minor units, cost unknown and cost revisions, and immutable cutoffs.

(The reversal and cost-revision cases live beside their metrics in test_envelope.py,
test_money_metrics.py and test_stock_metrics.py; this module holds the remaining T18 rows.)
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from django.utils import timezone

from clinic.finance import cash
from clinic.finance.supplier_testing import SupplierWorld
from clinic.identity.permissions import Authority
from clinic.operations.models import PostedDocument
from clinic.operations.testing import Line, StockWorld, context_for, lcu, post_reference
from clinic.reporting.testing import cells, day, read, receive

pytestmark = pytest.mark.django_db

Viewer = Callable[..., Authority]


def on_hand(report: Any, world: StockWorld) -> Decimal | None:
    for row in report.rows:
        if row.cells["item"] == str(world.item):
            return Decimal(row.cells["on_hand"])
    return None


def test_a_posting_just_after_utc_midnight_belongs_to_the_clinics_previous_local_day(
    stock_world: StockWorld, viewer: Viewer, frozen_clock: Any
) -> None:
    """02:00 UTC on 4 November is 22:00 on 3 November in a clinic four hours behind UTC: the
    document's posting date is the local business date, and the report's cutoff is local too."""
    moment = datetime(2026, 11, 4, 2, 0, tzinfo=UTC)
    zone = ZoneInfo("America/New_York")
    frozen_clock.current = moment
    with timezone.override(zone):
        outcome = post_reference(
            context_for(stock_world.poster, moment),
            uuid.uuid4(),
            lines=[Line(stock_world.batch_a, stock_world.pharmacy, "25")],
        )
        document = PostedDocument.objects.get(pk=outcome.document_id)
        assert document.posting_date == date(2026, 11, 3)  # stored UTC instant, local business date
        assert document.posted_at == moment
        seeing = viewer("report.stock")
        assert on_hand(read(seeing, "on-hand", {"as_of": "2026-11-03"}), stock_world) == 25
        assert on_hand(read(seeing, "on-hand", {"as_of": "2026-11-02"}), stock_world) is None
        assert read(seeing, "on-hand", {}).as_of == date(2026, 11, 3)  # default cutoff: local today


def test_a_report_for_a_past_date_does_not_change_when_later_dates_are_posted(
    stock_world: StockWorld, viewer: Viewer, frozen_clock: Any
) -> None:
    receive(stock_world, "100", at=day(11, 2))
    frozen_clock.current = day(11, 4)
    seeing = viewer("report.stock")
    before = read(seeing, "on-hand", {"as_of": "2026-11-03"})
    receive(stock_world, "40", at=day(11, 5))  # later business dates are posted afterwards
    receive(stock_world, "-10", at=day(11, 6), kind="issue")
    frozen_clock.current = day(11, 8)
    after = read(seeing, "on-hand", {"as_of": "2026-11-03"})
    assert cells(before, "on_hand") == cells(after, "on_hand")
    assert after.generated_at > before.generated_at  # the answer is the same, the time is not
    assert on_hand(read(seeing, "on-hand", {"as_of": "2026-11-08"}), stock_world) == 130


def test_a_cash_close_cutoff_picks_the_close_into_a_period_and_never_changes_stock(
    supplier_world: SupplierWorld, viewer: Viewer, frozen_clock: Any
) -> None:
    world = supplier_world
    world.at = world.cash.at = day(11, 3)
    world.fund(2_000)
    world.at = world.cash.at = day(11, 5)
    cash.record_cash_close(
        world.cash.ctx(),
        key=uuid.uuid4(),
        cash_account_id=world.cash.till.pk,
        cutoff_date=date(2026, 11, 5),
        counted=lcu(1_980),
        evidence="SYN counted",
    )
    frozen_clock.current = day(11, 10)
    seeing = viewer("report.finance")
    inside = read(seeing, "cash-variance", {"from": "2026-11-05", "as_of": "2026-11-05"})
    assert cells(inside, "variance") == [-20]
    outside = read(seeing, "cash-variance", {"from": "2026-11-06", "as_of": "2026-11-10"})
    assert outside.rows == [] and outside.figures[0].value is None  # no close: not a zero
    # the variance moved no stock and posted no correction
    from clinic.inventory.models import StockMovement

    assert not StockMovement.objects.exists()
