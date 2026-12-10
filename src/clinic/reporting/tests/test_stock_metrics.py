"""S09 stock metrics: SYN-01 on-hand, valuation with unknown cost and cost revisions (T18), near
expiry, return deadlines and days since the last count, against hand-worked synthetic figures.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import pytest

from clinic.finance import suppliers
from clinic.finance.supplier_testing import SupplierWorld
from clinic.identity.permissions import Authority
from clinic.inventory import services as inventory
from clinic.operations.testing import StockWorld, build_world, lcu, make_poster
from clinic.purchasing import orders
from clinic.purchasing.models import DeliveryCheckLine
from clinic.reconciliation.testing import CountWorld
from clinic.reporting.testing import cells, day, read, receive

pytestmark = pytest.mark.django_db

Viewer = Callable[..., Authority]


def at(world: SupplierWorld, when: datetime) -> None:
    world.at = when
    world.cash.at = when


def row_for(report: Any, column: str, value: str) -> Any:
    return next(row for row in report.rows if row.cells[column] == value)


def invoice_part(
    world: SupplierWorld,
    line: DeliveryCheckLine,
    total: int,
    quantity: str,
    reference: str,
    *,
    mismatch: str = "",
) -> None:
    draft = suppliers.start_invoice(
        world.authority(),
        supplier=world.supplier,
        reference=reference,
        invoice_date=date(2026, 11, 3),
        stated_total=lcu(total),
    )
    suppliers.add_line(
        world.authority(),
        draft.pk,
        draft.version,
        amount=lcu(total),
        receipt_line_id=line.pk,
        quantity=quantity,
    )
    draft.refresh_from_db()
    if mismatch:
        suppliers.set_mismatch_reason(world.authority(), draft.pk, draft.version, reason=mismatch)
        draft.refresh_from_db()
    world.post_invoice(draft)


# --- SYN-01 on-hand: 12 packs delivered, 10 accepted ---


def test_syn01_accepted_quantity_alone_is_on_hand_and_rejected_stock_is_not(
    supplier_world: SupplierWorld, viewer: Viewer, frozen_clock: Any
) -> None:
    world = supplier_world
    at(world, day(11, 3))
    world.receive("100", "20")  # 100 accepted base units, 20 rejected into custody
    frozen_clock.current = day(11, 10)
    report = read(viewer("report.stock"), "on-hand", {})
    row = row_for(report, "item", str(world.item))
    assert Decimal(row.cells["on_hand"]) == 100
    assert report.excluded_count == 0


# --- valuation: unknown cost, cost revisions, rounding (T18) ---


def test_unknown_cost_is_incomplete_coverage_then_known_then_revised_by_cutoff(
    supplier_world: SupplierWorld, viewer: Viewer, frozen_clock: Any
) -> None:
    world = supplier_world
    at(world, day(11, 3))
    line = world.receive("100")
    at(world, day(11, 4))
    invoice_part(world, line, 400, "40", "SYN-INV-A")  # 400 over 40 units: 10.00 each
    at(world, day(11, 5))
    invoice_part(
        world, line, 900, "60", "SYN-INV-B", mismatch="SYN price rose"
    )  # now 1300 over 100
    frozen_clock.current = day(11, 10)
    seeing = viewer("report.finance")
    name = str(world.item)

    before = read(seeing, "valuation", {"as_of": "2026-11-03"})
    row = row_for(before, "item", name)
    assert (row.cells["value"], row.cells["coverage"]) == (None, "Cost unknown")  # never zero
    assert before.figures[0].value is None and before.unknown_count == 1

    first = read(seeing, "valuation", {"as_of": "2026-11-04"})
    assert row_for(first, "item", name).cells["value"] == 1_000  # 100 x 10.00
    assert first.unknown_count == 0

    revised = read(seeing, "valuation", {"as_of": "2026-11-05"})
    assert row_for(revised, "item", name).cells["value"] == 1_300  # 100 x 13.00
    assert revised.figures[0].value == 1_300
    layer = suppliers.receipt_layer(line)
    assert layer is not None and suppliers.current_unit_cost(layer) == Decimal("13.000000")


def test_a_value_is_rounded_once_per_item_and_the_rows_add_up_to_the_total(
    supplier_world: SupplierWorld, viewer: Viewer, frozen_clock: Any
) -> None:
    world = supplier_world
    at(world, day(11, 3))
    line = world.receive("3")
    invoice_part(world, line, 10, "3", "SYN-INV-R")  # 3.333333 each: 9.999999 rounds to 10
    frozen_clock.current = day(11, 10)
    report = read(viewer("report.finance"), "valuation", {})
    assert cells(report, "value") == [10]
    assert report.figures[0].value == sum(cells(report, "value")) == 10


def test_a_cost_the_viewer_may_not_see_is_not_open_to_stock_only_viewers(
    viewer: Viewer, frozen_clock: Any
) -> None:
    from clinic.shared.errors import ClinicError, ErrorCode

    frozen_clock.current = day(11, 10)
    with pytest.raises(ClinicError) as raised:
        read(viewer("report.stock"), "valuation", {})
    assert raised.value.code is ErrorCode.FORBIDDEN


# --- near expiry ---


def test_near_expiry_lists_expired_near_and_unknown_expiry_with_the_s01_rules(
    stock_world: StockWorld, viewer: Viewer, frozen_clock: Any
) -> None:
    world = stock_world
    authority = Authority(world.poster, mfa_verified=True, at=day(11, 1))
    expired = inventory.register_batch(
        authority, world.item, lot="SYN-E", expiry_date=date(2027, 3, 1), expiry_precision="day"
    )
    month = inventory.register_batch(
        authority, world.item, lot="SYN-M", expiry_date=date(2027, 5, 1), expiry_precision="month"
    )
    unknown = inventory.register_batch(
        authority, world.item, lot="SYN-U", expiry_date=None, expiry_precision="unknown"
    )
    for batch, qty in (
        (world.batch_a, "100"),  # 2027-06-30: 86 days from 5 April
        (world.batch_b, "50"),  # 2027-12-31: far away
        (expired, "20"),
        (month, "30"),  # month-only May 2027 ends at the start of May: last day 30 April
        (unknown, "10"),
    ):
        receive(world, qty, at=day(11, 2), batch=batch)
    frozen_clock.current = datetime(2027, 4, 5, 9, 0, tzinfo=UTC)
    seeing = viewer("report.stock", name="syn-late-viewer", at=day(11, 1))
    report = read(seeing, "near-expiry", {})
    by_lot = {row.cells["lot"]: row.cells for row in report.rows}
    assert set(by_lot) == {"SYN-E", "SYN-M", "SYN-A", "SYN-U"}  # batch B is beyond 90 days
    assert (by_lot["SYN-E"]["status"], by_lot["SYN-E"]["days_left"]) == ("Expired", -35)
    assert (by_lot["SYN-M"]["status"], by_lot["SYN-M"]["days_left"]) == ("Near expiry", 25)
    assert (by_lot["SYN-A"]["status"], by_lot["SYN-A"]["days_left"]) == ("Near expiry", 86)
    assert by_lot["SYN-U"]["status"] == "Expiry unknown" and by_lot["SYN-U"]["days_left"] is None
    assert [row.cells["lot"] for row in report.rows][-1] == "SYN-U"  # unknown listed after
    assert report.figures[0].value == 3 and report.unknown_count == 1
    narrow = read(seeing, "near-expiry", {"horizon_days": "30"})
    assert {row.cells["lot"] for row in narrow.rows} == {"SYN-E", "SYN-M", "SYN-U"}
    assert narrow.applied_filters["horizon_days"] == 30


# --- return deadlines ---


def test_return_deadlines_use_only_a_confirmed_policy_and_list_unknown_policies_apart(
    supplier_world: SupplierWorld, viewer: Viewer, frozen_clock: Any
) -> None:
    world = supplier_world
    at(world, day(11, 3))
    world.receive("100", delivery_date=date(2026, 11, 2))
    world.receive(
        "40", supplier=world.other_supplier, delivery_date=date(2026, 11, 2), lot="SYN-LOT-B"
    )
    configure = Authority(world.cash.poster, mfa_verified=True, at=day(11, 5))
    orders.record_return_policy(
        configure,
        world.supplier,
        status="confirmed",
        effective_from=date(2026, 11, 1),
        duration_days=30,
        evidence="SYN supplier letter",
    )
    frozen_clock.current = day(11, 10)
    seeing = viewer("report.stock")
    report = read(seeing, "return-deadlines", {"as_of": "2026-11-06"})
    [known, unknown] = report.rows
    assert known.cells["supplier"] == world.supplier.name
    assert known.cells["deadline"] == date(2026, 12, 2) and known.cells["days_left"] == 26
    assert known.cells["status"] == "Return by"
    assert unknown.cells["supplier"] == world.other_supplier.name
    assert unknown.cells["deadline"] is None and unknown.cells["status"] == "Policy unknown"
    assert report.figures[0].value == 1 and report.unknown_count == 1
    assert "three months" in report.unknown_note and "not assumed" in report.unknown_note
    # a policy recorded after the cutoff does not apply to it: both are unknown on 4 November
    earlier = read(seeing, "return-deadlines", {"as_of": "2026-11-04"})
    assert {row.cells["status"] for row in earlier.rows} == {"Policy unknown"}
    narrow = read(seeing, "return-deadlines", {"as_of": "2026-11-06", "within_days": "10"})
    assert [row.cells["status"] for row in narrow.rows] == ["Policy unknown"]


# --- days since the last count ---


def test_days_since_the_last_count_and_a_medicine_never_counted_is_not_zero_days(
    count_world: CountWorld, viewer: Viewer, frozen_clock: Any
) -> None:
    world = count_world
    world.receive(world.batch_a, "10")
    world.count({world.batch_a: "10"})
    frozen_clock.current = day(11, 5)
    world.receive(world.batch_a, "5")  # a movement after the count
    other = build_world(make_poster("syn-poster-2", at=day(11, 3)), day(11, 3))
    receive(other, "12", at=day(11, 3))
    frozen_clock.current = day(11, 20)
    seeing = viewer("report.stock", name="syn-count-viewer", at=day(11, 3))
    report = read(seeing, "last-count", {})
    counted = row_for(report, "item", str(world.item))
    assert counted.cells["days_since"] == 17 and counted.cells["movements_since"] == 1
    assert counted.cells["status"] == "Count overdue"
    never = row_for(report, "item", str(other.item))
    assert never.cells["last_count"] is None and never.cells["days_since"] is None
    assert never.cells["status"] == "Never counted"
    assert report.figures[0].value == 2  # both need a look
    relaxed = read(seeing, "last-count", {"overdue_days": "30"})
    assert row_for(relaxed, "item", str(world.item)).cells["status"] == "Counted"
