"""S09 review and purchasing metrics: reconciliations awaiting review, open cases by age, work
awaiting review, receipts awaiting verification, order lines not supplied and the reorder review
(review level not set), against synthetic worlds from S03 to S05 and their own oracles.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import date
from typing import Any

import pytest

from clinic.finance.supplier_testing import SupplierWorld
from clinic.finance.testing import make_person
from clinic.identity.permissions import Authority
from clinic.purchasing import receiving
from clinic.purchasing.testing import place_order
from clinic.reconciliation import periods
from clinic.reconciliation.models import ReconciliationPeriod
from clinic.reconciliation.testing import CountWorld, local
from clinic.reconciliation.testing import day as rday
from clinic.reporting.testing import cells, day, read

pytestmark = pytest.mark.django_db

Viewer = Callable[..., Authority]


def rec01(w: CountWorld, clock: Any) -> None:
    """REC-01 (count-derived): opening 20, receipts 17, six bill lines, closing count 30."""
    clock.current = rday(10, 1)
    w.receive(w.batch_a, "20")
    clock.advance(minutes=5)
    w.count({w.batch_a: "20"})
    clock.current = rday(10, 2)
    w.receive(w.batch_a, "17")
    clock.current = rday(10, 7, 20)
    for dom in range(2, 8):
        w.bill(local(10, dom), "1")
    clock.current = rday(10, 8)
    w.count({w.batch_a: "30"})


# --- reconciliations awaiting review and open cases ---


def test_rec01_is_one_period_awaiting_review_and_one_open_case_aged_in_days(
    period_world: CountWorld, viewer: Viewer, frozen_clock: Any
) -> None:
    w = period_world
    rec01(w, frozen_clock)
    frozen_clock.current = rday(10, 20)
    seeing = viewer("report.stock", name="syn-review-viewer", at=rday(9, 1))
    awaiting = read(seeing, "reconciliations-awaiting-review", {})
    period = ReconciliationPeriod.objects.get()
    [row] = awaiting.rows
    # the state and outcome are S05's own words for the same period
    state = periods.compute(period)
    assert row.cells["state"] == periods.STATES[state.state]
    assert row.cells["outcome"] == state.outcome_label == "Unbilled usage"
    assert row.cells["age_days"] == 12
    assert awaiting.figures[0].value == 1
    cases = read(seeing, "open-cases", {})
    [case] = cases.rows
    assert case.cells["age_days"] == 12 and case.cells["age_band"] == "8 to 30 days"
    assert case.cells["quantity"] == "Difference not posted"
    assert case.cells["status"] == "Open, cause unresolved"
    assert "cash" not in case.cells  # the cash track is not shown without the finance report
    assert cases.omitted == ["Cash track of each case"]
    assert cases.figures[0].value == 1
    wording = " ".join(cases.notes + [str(v) for v in case.cells.values()]).lower()
    assert not any(word in wording for word in ("theft", "stolen", "loss", "fault", "blame"))
    with_cash = read(viewer("report.finance"), "open-cases", {})
    assert with_cash.rows[0].cells["cash"] == "Unknown" and with_cash.omitted == []


def test_a_period_outside_the_look_back_window_is_counted_as_excluded(
    period_world: CountWorld, viewer: Viewer, frozen_clock: Any
) -> None:
    rec01(period_world, frozen_clock)
    frozen_clock.current = rday(12, 20)  # the closing count is 73 days old
    seeing = viewer("report.stock", name="syn-window-viewer", at=rday(9, 1))
    near = read(seeing, "reconciliations-awaiting-review", {"window_days": "60"})
    assert near.rows == [] and near.excluded_count == 1
    assert "60 days" in near.excluded_note
    wide = read(seeing, "reconciliations-awaiting-review", {})
    assert len(wide.rows) == 1 and wide.excluded_count == 0


def test_current_state_lists_refuse_an_earlier_as_of_instead_of_relabelling_today(
    viewer: Viewer, frozen_clock: Any
) -> None:
    from clinic.shared.errors import ClinicError, ErrorCode

    frozen_clock.current = day(11, 10)
    for key in ("open-cases", "work-awaiting-review", "awaiting-verification", "payroll"):
        caps = ["payroll.read"] if key == "payroll" else ["report.stock"]
        with pytest.raises(ClinicError) as raised:
            read(viewer(*caps), key, {"as_of": "2026-11-01"})
        assert raised.value.code is ErrorCode.INVALID_VALUE
        assert "as_of" in (raised.value.field_errors or {})


# --- work awaiting review ---


def test_work_awaiting_review_counts_pending_references_and_unposted_drafts(
    count_world: CountWorld, viewer: Viewer, frozen_clock: Any
) -> None:
    from clinic.issuing import pending

    w = count_world
    w.receive(w.batch_a, "10")
    w.issue.issue("2")  # posted with a pending reason: no bill reference yet
    w.issue.draft("1")  # saved, not posted
    frozen_clock.current = day(11, 5)
    report = read(viewer("report.stock"), "work-awaiting-review", {})
    rows = {row.cells["what"]: row.cells for row in report.rows}
    assert rows["Issues pending a bill reference"]["count"] == pending.pending_issues().count() == 1
    assert rows["Issue drafts not yet posted"]["count"] == 1
    assert "Supplier invoices not yet posted" not in rows  # finance work needs the finance report
    assert report.omitted == ["Supplier invoices and returns awaiting settlement"]
    with_finance = read(viewer("report.stock", "report.finance"), "work-awaiting-review", {})
    assert "Supplier invoices not yet posted" in {r.cells["what"] for r in with_finance.rows}
    assert with_finance.omitted == []
    assert "negligence" in " ".join(with_finance.notes)  # exception counts, not scores


# --- purchasing ---


def saved_not_verified(world: SupplierWorld) -> None:
    """A delivery check the receiver saved and submitted, with nobody yet to verify it."""
    receiver = world.authority(world.receiver)
    check = receiving.start(
        receiver,
        supplier=world.supplier,
        delivery_date=date(2026, 11, 2),
        delivery_reference="SYN-DN-WAIT",
    )
    line = receiving.add_line(
        receiver, check.pk, check.version, item=world.item, conversion=None, order_line=None
    )
    check.refresh_from_db()
    receiving.set_quantities(
        receiver, check.pk, check.version, line_id=line.pk, offered="12", accepted="10",
        rejected="2", rejected_reason="damaged_on_arrival",
    )  # fmt: skip
    check.refresh_from_db()
    receiving.set_batch(
        receiver, check.pk, check.version, line_id=line.pk, lot="SYN-LOT-W",
        expiry_date=date(2028, 5, 31), expiry_precision="day",
        rejected_custody="returned_with_delivery",
    )  # fmt: skip
    check.refresh_from_db()
    receiving.submit(receiver, check.pk, check.version)


def test_a_saved_check_is_awaiting_verification_and_is_not_on_hand(
    supplier_world: SupplierWorld, viewer: Viewer, frozen_clock: Any
) -> None:
    world = supplier_world
    saved_not_verified(world)
    frozen_clock.current = day(11, 5)
    seeing = viewer("report.stock")
    awaiting = read(seeing, "awaiting-verification", {})
    [row] = awaiting.rows
    assert row.cells["supplier"] == world.supplier.name
    assert row.cells["status"] == "Awaiting verification" and row.cells["waiting"]
    assert awaiting.figures[0].value == len(receiving.awaiting_verification()) == 1
    on_hand = read(seeing, "on-hand", {})
    assert [r for r in on_hand.rows if r.cells["item"] == str(world.item)] == []
    assert on_hand.excluded_count == 1 and "not on hand until posted" in on_hand.excluded_note


def test_order_lines_not_supplied_and_the_reorder_review_say_review_level_not_set(
    supplier_world: SupplierWorld, viewer: Viewer, frozen_clock: Any
) -> None:
    world = supplier_world
    now = world.at
    requester = Authority(
        make_person("syn-req", ["purchase.request", "order.line.update", "supplier.read"], now),
        mfa_verified=True,
        at=now,
    )
    doctor = Authority(
        make_person("syn-doc", ["purchase.approve", "receipt.verify", "supplier.read"], now),
        mfa_verified=True,
        at=now,
    )
    place_order(requester, doctor, world.supplier, [(world.item, "100")])
    frozen_clock.current = day(11, 5)
    seeing = viewer("report.stock")
    lines = read(seeing, "order-lines-not-supplied", {})
    [row] = lines.rows
    assert row.cells["supplier"] == world.supplier.name
    assert row.cells["ordered"] == "100 tablet" and row.cells["open"] == "100 tablet"
    assert row.cells["times_requested"] == 1
    reorder = read(seeing, "reorder-review", {})
    mine = next(r for r in reorder.rows if r.cells["item"] == str(world.item))
    assert mine.cells["review_level"] == "review level not set"
    assert mine.cells["open_order"] == "100 tablet"
    assert reorder.figures[0].key == "at_or_below" and reorder.figures[0].value is None
    assert reorder.unknown_count == len(reorder.rows) >= 1  # every item: no level to compare to
    assert "never" in " ".join(reorder.notes) or "No order is ever placed" in " ".join(
        reorder.notes
    )
    assert cells(reorder, "review_level") == ["review level not set"] * len(reorder.rows)
