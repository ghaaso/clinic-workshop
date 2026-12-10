"""Counts: gates, cutoff snapshot, explicit observations, immutability, staleness (S05; T06, T19).

Quantities are written out by hand. SYN Paracetamol tablets; batch A expires before batch B.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import timedelta
from decimal import Decimal

import pytest
from django.db import IntegrityError, ProgrammingError, transaction

from clinic.identity.testing import Clock
from clinic.inventory.models import StockScope
from clinic.operations.models import AuditEvent, PostedDocument
from clinic.operations.reversal import reverse_document
from clinic.reconciliation import counts
from clinic.reconciliation.models import Count, CountLine, CountScope
from clinic.reconciliation.testing import CountWorld
from clinic.shared.errors import ClinicError, ErrorCode

pytestmark = pytest.mark.django_db


def code_of(call: Callable[[], object]) -> ErrorCode:
    with pytest.raises(ClinicError) as raised:
        call()
    return raised.value.code


def gates(w: CountWorld) -> set[object]:
    return set(StockScope.objects.filter(item=w.item).values_list("gate_reference", flat=True))


def test_start_gates_every_location_and_snapshots_the_book(count_world: CountWorld) -> None:
    w = count_world
    w.receive(w.batch_a, "60")
    w.receive(w.batch_b, "15")
    w.receive(w.batch_b, "5", w.hold)
    count = w.start()
    # Both scopes (pharmacy and HOLD) carry this count's gate.
    assert gates(w) == {count.pk}
    assert CountScope.objects.filter(count=count).count() == 2
    book = {
        (line.batch.lot, line.location.kind): line.book_quantity
        for line in CountLine.objects.filter(count=count).select_related("batch", "location")
    }
    assert book == {
        ("SYN-A", "usable"): Decimal("60"),
        ("SYN-B", "usable"): Decimal("15"),
        ("SYN-B", "hold"): Decimal("5"),
    }
    cutoff = CountScope.objects.get(count=count, location=w.pharmacy).cutoff_sequence
    assert cutoff == 2  # two receipt movements at the pharmacy before the gate
    assert AuditEvent.objects.filter(action="reconciliation.count.start").count() == 1


def test_an_active_gate_blocks_posting_and_a_released_gate_allows_it(
    count_world: CountWorld,
) -> None:
    w = count_world
    w.receive(w.batch_a, "75")
    count = w.start()
    assert code_of(lambda: w.issue.issue("3")) is ErrorCode.COUNT_IN_PROGRESS
    assert code_of(lambda: w.receive(w.batch_a, "10")) is ErrorCode.COUNT_IN_PROGRESS
    assert code_of(lambda: w.receive(w.batch_b, "10", w.hold)) is ErrorCode.COUNT_IN_PROGRESS
    w.observe(count, w.batch_a, "73")
    w.save(count)
    assert gates(w) == {None}
    w.issue.issue("3")  # the released gate allows later movements
    assert CountLine.objects.get(count=count).observed_quantity == Decimal("73")


def test_one_count_per_item_and_the_start_key_replays(count_world: CountWorld) -> None:
    w = count_world
    key = uuid.uuid4()
    first = w.start(key=key)
    assert w.start(key=key).pk == first.pk  # a second press with the same key
    assert code_of(lambda: w.start()) is ErrorCode.COUNT_IN_PROGRESS
    # Another person's key is never treated as theirs.
    assert code_of(lambda: w.start(user=w.reviewer, key=key)) is ErrorCode.IDEMPOTENCY_CONFLICT


def test_counted_zero_is_not_uncounted(count_world: CountWorld) -> None:
    w = count_world
    w.receive(w.batch_a, "8")
    w.receive(w.batch_b, "4")
    count = w.start()
    w.observe(count, w.batch_a, "0")
    w.observe(count, w.batch_b, "")
    lines = {line.batch.lot: line for line in count.lines.select_related("batch")}
    assert lines["SYN-A"].observed_quantity == Decimal("0")
    assert lines["SYN-A"].method == "counted_by"
    assert lines["SYN-B"].observed_quantity is None
    assert lines["SYN-B"].observer_name == ""
    # Clearing a counted line makes it uncounted again, never zero.
    w.observe(count, w.batch_a, None)
    assert CountLine.objects.get(count=count, batch=w.batch_a).observed_quantity is None


def test_an_observation_names_its_method_and_person(count_world: CountWorld) -> None:
    w = count_world
    w.receive(w.batch_a, "8")
    count = w.start()
    assert code_of(lambda: w.observe(count, w.batch_a, "8", method="")) is ErrorCode.INVALID_VALUE
    assert code_of(lambda: w.observe(count, w.batch_a, "8", name=" ")) is ErrorCode.INVALID_VALUE
    line = w.observe(count, w.batch_a, "8", method="reported_by", name="SYN Person B")
    assert (line.method, line.observer_name) == ("reported_by", "SYN Person B")
    assert code_of(lambda: w.observe(count, w.batch_a, "-1")) is ErrorCode.INVALID_VALUE
    assert code_of(lambda: w.observe(count, w.batch_a, "1.5")) is ErrorCode.UNIT_PRECISION


def test_found_stock_is_added_with_its_observation(count_world: CountWorld) -> None:
    w = count_world
    w.receive(w.batch_a, "8")
    count = w.start()
    assert code_of(lambda: w.observe(count, w.batch_b, "")) is ErrorCode.INVALID_VALUE
    line = w.observe(count, w.batch_b, "2", location=w.hold)
    assert (line.in_snapshot, line.book_quantity, line.observed_quantity) == (
        False,
        Decimal("0"),
        Decimal("2"),
    )
    assert code_of(lambda: w.observe(count, w.batch_b, "", location=w.hold)) is (
        ErrorCode.INVALID_VALUE
    )


def test_saving_creates_an_immutable_observation(count_world: CountWorld) -> None:
    w = count_world
    w.receive(w.batch_a, "75")
    count = w.start()
    w.observe(count, w.batch_a, "73")
    count.refresh_from_db()
    seen = count.version
    outcome = w.save(count)
    document = PostedDocument.objects.get(pk=outcome.document_id)
    assert document.number.startswith("CNT-")
    assert outcome.result["stock_effect"] == "none"
    count.refresh_from_db()
    assert (count.status, count.posted_document_id) == ("posted", document.pk)
    assert count.observed_at == w.now
    # The same key replays; a second save of the same draft cannot happen.
    again = counts.save(w.ctx(), key=count.post_key, count_id=count.pk, version=seen)
    assert again.replayed and again.document_number == document.number
    assert code_of(lambda: w.observe(count, w.batch_a, "70")) is ErrorCode.VERSION_CONFLICT
    for change in (
        lambda: CountLine.objects.filter(count=count).update(observed_quantity=Decimal("70")),
        lambda: Count.objects.filter(pk=count.pk).update(abandon_reason="SYN"),
        lambda: CountLine.objects.filter(count=count).delete(),
        lambda: CountScope.objects.filter(count=count).update(cutoff_sequence=0),
    ):
        # A trigger refuses the change, or the runtime role lacks the privilege outright.
        with pytest.raises((IntegrityError, ProgrammingError)), transaction.atomic():
            change()
    # The stock is untouched by the observation.
    assert w.issue.stock.item.pk == w.item.pk
    from clinic.inventory.ledger import on_hand

    assert on_hand(w.batch_a, w.pharmacy) == Decimal("75")


def test_the_snapshot_of_a_line_never_changes_during_the_count(count_world: CountWorld) -> None:
    w = count_world
    w.receive(w.batch_a, "75")
    count = w.start()
    with pytest.raises(IntegrityError), transaction.atomic():
        CountLine.objects.filter(count=count).update(book_quantity=Decimal("73"))


def test_cancel_releases_the_gate_and_keeps_the_reason(count_world: CountWorld) -> None:
    w = count_world
    w.receive(w.batch_a, "5")
    count = w.start()
    assert (
        code_of(lambda: counts.cancel(w.ctx().authority, count.pk, count.version, reason=" "))
        is ErrorCode.INVALID_VALUE
    )
    counts.cancel(w.ctx().authority, count.pk, count.version, reason="SYN started by mistake")
    count.refresh_from_db()
    assert (count.status, count.abandon_reason) == ("abandoned", "SYN started by mistake")
    assert gates(w) == {None}
    w.issue.issue("1")


def test_a_late_pre_count_event_makes_the_observation_stale(
    count_world: CountWorld, frozen_clock: Clock
) -> None:
    w = count_world
    w.receive(w.batch_a, "75")
    before = w.now - timedelta(hours=2)
    count = w.count({w.batch_a: "73"})
    assert not counts.is_stale(count)
    frozen_clock.advance(hours=1)
    w.issue.issue("3")  # happened now, after the observation: not late
    assert not counts.is_stale(count)
    w.receive(w.batch_a, "4", occurred_at=before)  # a paper receipt entered late
    assert counts.is_stale(count)
    late = [row for row in counts.later_movements(count) if row.late]
    assert [row.movement.delta for row in late] == [Decimal("4")]
    assert code_of(lambda: counts.require_fresh(count)) is ErrorCode.COUNT_STALE


def test_reversing_an_earlier_document_after_the_count_is_late(
    count_world: CountWorld, frozen_clock: Clock
) -> None:
    w = count_world
    receipt = w.receive(w.batch_b, "10")
    w.receive(w.batch_a, "5")
    frozen_clock.advance(minutes=5)
    count = w.count({w.batch_a: "5", w.batch_b: "10"})
    frozen_clock.advance(minutes=5)
    reverse_document(
        w.issue.stock.ctx(), key=uuid.uuid4(), document_id=receipt.document_id, reason="SYN error"
    )
    # The reversal undoes an event from before the count: the count may have seen those units.
    assert counts.is_stale(count)


def test_count_gate_ages(count_world: CountWorld, frozen_clock: Clock) -> None:
    w = count_world
    count = w.start()
    assert counts.gate_age(count, frozen_clock.now()) == ""
    assert counts.gate_age(count, frozen_clock.advance(minutes=10)) == "warn"
    assert counts.gate_age(count, frozen_clock.advance(minutes=20)) == "escalate"


def test_capture_needs_count_capture(count_world: CountWorld) -> None:
    w = count_world
    clerk = w.issue.counter  # the S04 counter bundle has no count.capture
    assert code_of(lambda: w.start(user=clerk)) is ErrorCode.FORBIDDEN
    count = w.start()
    assert code_of(lambda: w.observe(count, w.batch_a, "1", user=clerk)) is ErrorCode.FORBIDDEN
    assert code_of(lambda: w.save(count, user=clerk)) is ErrorCode.FORBIDDEN
