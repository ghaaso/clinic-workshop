"""S09: the report envelope, the one-snapshot rule, the cutoff and the reversal rule (T18), proven
on the on-hand metric against hand-worked synthetic quantities (SYN-01: 100 units accepted).

Expected values are written out from the inputs: nothing here asks the report what it should say.
"""

from __future__ import annotations

from collections.abc import Callable
from decimal import Decimal
from typing import Any

import pytest
from django.db import DatabaseError, connection

from clinic.identity.permissions import Authority
from clinic.inventory.models import StockBalance
from clinic.operations.testing import StockWorld
from clinic.reporting import envelope as env
from clinic.reporting import registry
from clinic.reporting.envelope import Row
from clinic.reporting.testing import cells, day, local, read, receive, reverse
from clinic.shared import clock
from clinic.shared.errors import ClinicError, ErrorCode

pytestmark = pytest.mark.django_db

Viewer = Callable[..., Authority]


def on_hand_of(report: env.Report, world: StockWorld) -> Decimal | None:
    for row in report.rows:
        if row.cells["item"] == str(world.item):
            return Decimal(row.cells["on_hand"])
    return None


def test_a_reversed_receipt_nets_to_zero_once_its_reversal_is_inside_the_cutoff(
    stock_world: StockWorld, viewer: Viewer, frozen_clock: Any
) -> None:
    world = stock_world
    first = receive(world, "100", at=day(11, 2))
    reverse(world, first, at=day(11, 5))
    frozen_clock.current = day(11, 6)
    seeing = viewer("report.stock")
    # before the receipt: nothing is recorded, and nothing is shown as zero stock
    assert on_hand_of(read(seeing, "on-hand", {"as_of": "2026-11-01"}), world) is None
    # on the day of the receipt, and between the receipt and its reversal: the original alone
    assert on_hand_of(read(seeing, "on-hand", {"as_of": "2026-11-02"}), world) == Decimal(100)
    assert on_hand_of(read(seeing, "on-hand", {"as_of": "2026-11-04"}), world) == Decimal(100)
    # on and after the reversal's own posting date: the pair nets to zero, once
    assert on_hand_of(read(seeing, "on-hand", {"as_of": "2026-11-05"}), world) == Decimal(0)
    assert on_hand_of(read(seeing, "on-hand", {"as_of": "2026-11-06"}), world) == Decimal(0)


def test_the_movement_list_shows_the_original_and_its_signed_reversal(
    stock_world: StockWorld, viewer: Viewer, frozen_clock: Any
) -> None:
    world = stock_world
    first = receive(world, "100", at=day(11, 2))
    reverse(world, first, at=day(11, 5))
    frozen_clock.current = day(11, 6)
    seeing = viewer("report.stock", "audit.read")
    listed = read(
        seeing,
        "on-hand",
        {"view": "transactions", "item": str(world.item.pk), "as_of": "2026-11-06"},
    )
    assert cells(listed, "kind") == ["receipt", "reversal"]
    assert [Decimal(change) for change in cells(listed, "change")] == [Decimal(100), Decimal(-100)]
    assert all(row.link.startswith("/history/") for row in listed.rows)
    # a cutoff between the two lists only the original
    between = read(
        seeing,
        "on-hand",
        {"view": "transactions", "item": str(world.item.pk), "as_of": "2026-11-04"},
    )
    assert cells(between, "kind") == ["receipt"]


def test_two_receipts_and_an_issue_sum_through_the_cutoff(
    stock_world: StockWorld, viewer: Viewer, frozen_clock: Any
) -> None:
    world = stock_world
    receive(world, "100", at=day(11, 2))
    receive(world, "40", at=day(11, 3), batch=world.batch_b)
    receive(world, "-3", at=day(11, 4), kind="issue")
    frozen_clock.current = day(11, 6)
    seeing = viewer("report.stock")
    assert on_hand_of(read(seeing, "on-hand", {"as_of": "2026-11-03"}), world) == Decimal(140)
    assert on_hand_of(read(seeing, "on-hand", {"as_of": "2026-11-04"}), world) == Decimal(137)
    # the report agrees with the live balance projection when the cutoff is today
    live = sum(row.quantity for row in StockBalance.objects.filter(batch__item=world.item))
    assert on_hand_of(read(seeing, "on-hand", {}), world) == live == Decimal(137)


def test_hold_stock_is_part_of_on_hand_and_shown_apart(
    stock_world: StockWorld, viewer: Viewer, frozen_clock: Any
) -> None:
    world = stock_world
    receive(world, "100", at=day(11, 2))
    receive(world, "20", at=day(11, 2), location=world.hold)
    frozen_clock.current = day(11, 3)
    report = read(viewer("report.stock"), "on-hand", {})
    row = next(r for r in report.rows if r.cells["item"] == str(world.item))
    assert (Decimal(row.cells["on_hand"]), Decimal(row.cells["in_hold"])) == (
        Decimal(120),
        Decimal(20),
    )


def test_the_envelope_carries_every_field_the_contract_names(
    stock_world: StockWorld, viewer: Viewer, frozen_clock: Any
) -> None:
    receive(stock_world, "100", at=day(11, 2))
    frozen_clock.current = day(11, 3)
    seeing = viewer("report.stock")
    report = read(seeing, "on-hand", {"as_of": "2026-11-02"})
    body = env.to_json(report)
    assert body["definition_version"] == "1"
    assert body["generated_at_utc"] == "2026-11-03T09:00:00Z"
    assert body["clinic_timezone"] == "UTC"
    assert body["as_of"] == "2026-11-02"
    assert body["interval"] is None  # a point in time, not a period
    assert body["applied_filters"] == {"as_of": "2026-11-02"}
    assert body["permissions_scope"] == {"capabilities": ["report.stock"], "omitted": []}
    assert body["unknown_count"] == 0
    assert body["page"]["size"] == env.DEFAULT_PAGE_SIZE
    assert body["columns"][2] == {"key": "on_hand", "label": "On hand", "kind": "qty"}
    # quantities are decimal strings at six places, as the contract writes them, never floats
    assert body["rows"][0]["on_hand"] == "100.000000"


def test_a_period_metric_reports_its_interval_end_exclusive(
    viewer: Viewer, frozen_clock: Any
) -> None:
    frozen_clock.current = day(11, 10)
    report = read(
        viewer("report.finance"), "cash-flow", {"from": "2026-11-02", "as_of": "2026-11-09"}
    )
    body = env.to_json(report)
    assert body["interval"] == {"start": "2026-11-02", "end_exclusive": "2026-11-10"}
    assert body["applied_filters"] == {"as_of": "2026-11-09", "from": "2026-11-02"}


def test_the_clinic_date_decides_the_default_cutoff_not_the_utc_date(
    viewer: Viewer, frozen_clock: Any
) -> None:
    """02:00 UTC on 4 November is still 3 November 22:00 in a clinic four hours behind UTC."""
    from datetime import UTC, datetime
    from zoneinfo import ZoneInfo

    from django.utils import timezone

    frozen_clock.current = datetime(2026, 11, 4, 2, 0, tzinfo=UTC)
    with timezone.override(ZoneInfo("America/New_York")):
        assert clock.local_date() == local(11, 3)
        report = read(viewer("report.stock"), "on-hand", {})
        assert report.as_of == local(11, 3)
        assert report.generated_at_utc == "2026-11-04T02:00:00Z"


# --- parameters: allowlisted, bounded, refused when unknown ---


@pytest.mark.parametrize(
    ("query", "field"),
    [
        ({"colour": "red"}, "colour"),
        ({"as_of": "2026-13-45"}, "as_of"),
        ({"as_of": "2099-01-01"}, "as_of"),
        ({"page_size": "101"}, "page_size"),
        ({"page_size": "0"}, "page_size"),
        ({"page_size": "x"}, "page_size"),
        ({"view": "everything"}, "view"),
        ({"item": "not-a-uuid"}, "item"),
        ({"from": "2026-11-09", "as_of": "2026-11-02"}, "from"),
        ({"cursor": "%%%"}, "cursor"),
    ],
)
def test_a_bad_filter_is_refused_with_the_field_named(query: dict[str, str], field: str) -> None:
    metric = registry.get("on-hand")
    assert metric is not None

    def parse_and_page() -> None:
        env.page_rows([], env.parse_params(query, metric.params, today=local(11, 10)))

    with pytest.raises(ClinicError) as raised:
        parse_and_page()
    assert raised.value.code is ErrorCode.INVALID_VALUE
    assert field in (raised.value.field_errors or {})


def test_the_cursor_pages_are_stable_and_bounded() -> None:
    rows = [Row({"n": n}, (f"{n:03d}", "x")) for n in range(30)]
    first, cursor, total = env.page_rows(rows, env.Params(as_of=local(11, 3), page_size=25))
    assert (len(first), total) == (25, 30) and cursor
    again = env.Params(as_of=local(11, 3), page_size=25, cursor=cursor)
    second, cursor2, _ = env.page_rows(rows, again)
    assert [r.cells["n"] for r in second] == [25, 26, 27, 28, 29] and cursor2 == ""
    # a row inserted before the cursor does not repeat or skip a row after it
    rows.append(Row({"n": -1}, ("000", "a")))
    later, _, _ = env.page_rows(rows, again)
    assert [r.cells["n"] for r in later] == [25, 26, 27, 28, 29]


# --- the snapshot ---


@pytest.mark.django_db(transaction=True)
def test_a_report_reads_one_repeatable_read_snapshot_that_cannot_write() -> None:
    """Outside a test's own transaction the call owns it: REPEATABLE READ, READ ONLY."""
    assert not connection.in_atomic_block
    with env.snapshot():
        assert env.isolation_level() == "repeatable read"
        with pytest.raises(DatabaseError), connection.cursor() as cursor:
            cursor.execute("CREATE TEMP TABLE syn_write_probe (x int)")


def test_a_dashboard_of_several_metrics_shares_one_snapshot_and_one_generated_time(
    stock_world: StockWorld, viewer: Viewer, frozen_clock: Any
) -> None:
    frozen_clock.current = day(11, 3)
    seeing = viewer("report.stock")
    jobs = []
    for key in ("on-hand", "near-expiry", "last-count"):
        metric = registry.get(key)
        assert metric is not None
        jobs.append((metric, env.parse_params({}, metric.params, today=local(11, 3))))
    reports = registry.run_many(seeing, jobs)
    assert len({report.generated_at for report in reports}) == 1


def test_a_metric_the_viewer_may_not_read_is_forbidden_before_anything_is_read(
    viewer: Viewer, frozen_clock: Any
) -> None:
    frozen_clock.current = day(11, 3)
    for caps, key in [
        (["catalogue.read"], "on-hand"),
        (["report.stock"], "supplier-payable"),
        (["report.finance"], "on-hand"),
        (["report.finance"], "payroll"),
    ]:
        with pytest.raises(ClinicError) as raised:
            read(viewer(*caps), key, {})
        assert raised.value.code is ErrorCode.FORBIDDEN
