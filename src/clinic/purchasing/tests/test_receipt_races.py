"""Two-connection races on the receiving path (S03 step 6; T04 and T13 as far as S03 reaches).

Each test commits on two database connections through ``committed_db`` and the S02 race
harness: the first call holds its transaction open at the point under test, the second runs on
its own connection, and the test checks that the second waited and then got the documented
answer. Everything is synthetic; the harness restores the database afterwards.

Root gate G03-02: an outcome alone does not show which lock decided it (the receipt-number
counter and the one-receipt-per-check constraint also serialize two receipts). So while the
second call waits, the test reads from a third connection the statement it is blocked in.

Root gate round 2 (X2): only the two order-line races are lock-proving; removing the order lock
changes their outcome (experiment E2). The two-verifier and two-receiver races are decided by
database constraints (one receipt per check; one delivery per supplier reference): removing
the lock they wait on changes where they wait, not what they get (E1, E4). They stay as tests
of the outcome under concurrency, not as evidence for a lock. Experiments are recorded in the
S03 evidence (review-root-gate.md).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any

import pytest

from clinic.catalogue import services as catalogue
from clinic.catalogue.models import Item
from clinic.identity.permissions import Authority
from clinic.identity.testing import Clock
from clinic.inventory.models import Location, StockMovement
from clinic.operations.kernel import CommandContext
from clinic.operations.models import PostedDocument
from clinic.operations.testing import race_and_see
from clinic.purchasing import orders, posting, receiving
from clinic.purchasing.models import DeliveryCheck, PurchaseOrder, Supplier
from clinic.purchasing.testing import LineSpec, Staff, place_order, saved_check
from clinic.shared.errors import ClinicError, ErrorCode

pytestmark = pytest.mark.serial

FULL = LineSpec(pack="box", offered="1", accepted="1", rejected="0")


@dataclass(slots=True)
class World:
    requester: Authority
    doctor: Authority
    receiver: Authority
    other_verifier: Authority
    supplier: Supplier
    item: Item


@pytest.fixture
def world(committed_db: None, frozen_clock: Clock, staff: Staff) -> World:
    editor = staff("syn-editor", "catalogue.edit")
    item = catalogue.create_item(
        editor, sku="SYN-0001", display_name="SYN Paracetamol", strength_text="500 mg",
        dosage_form="tablet", base_unit="tablet", quantum="1", pack_label="box",
        units_per_pack="100", effective_from=date(2026, 1, 1),
    )  # fmt: skip
    Location.objects.create(code="SYN-PH", name="SYN Pharmacy", kind="usable")
    requester = staff("syn-requester", "purchase.request", "order.line.update")
    return World(
        requester=requester,
        doctor=staff("syn-doctor", "purchase.approve", "receipt.verify"),
        receiver=staff("syn-receiver", "receipt.create"),
        other_verifier=staff("syn-verifier-2", "receipt.verify"),
        supplier=orders.create_supplier(requester, name="SYN Supplier A"),
        item=item,
    )


def _code(error: BaseException | None) -> ErrorCode | None:
    return error.code if isinstance(error, ClinicError) else None


def _post(verifier: Authority, check: DeliveryCheck) -> Any:
    def send() -> Any:
        return posting.verify_and_post(
            CommandContext(verifier), key=uuid.uuid4(), check_id=check.pk, version=check.version
        )

    return send


def test_two_verifiers_posting_one_check_at_once_post_it_once(world: World) -> None:
    """Constraint-decided, not lock-proving: the one-receipt-per-check constraint gives the same
    refusal with or without ``drafts.lock_draft``'s row lock (experiment E1). The last assertion
    records that today the second waits on that row lock first."""
    check = saved_check(world.receiver, world.supplier, [(world.item, FULL)])
    check.refresh_from_db()
    seen = race_and_see(_post(world.doctor, check), _post(world.other_verifier, check))
    race = seen.race
    assert race.first.error is None
    assert _code(race.second.error) is ErrorCode.VERSION_CONFLICT
    assert "already posted as RCV-000001" in str(race.second.error)
    assert PostedDocument.objects.filter(doc_type="receipt").count() == 1
    assert StockMovement.objects.get().delta == Decimal(100)
    assert race.second_was_blocked
    assert seen.waited_for_update_of(DeliveryCheck._meta.db_table), seen.waits


def test_two_receivers_recording_one_delivery_at_once_record_it_once(
    world: World, staff: Staff
) -> None:
    """Constraint-decided, not lock-proving: the ``purchasing_delivery_once`` unique index
    refuses the second insert (``start`` turns the IntegrityError into the message). Where the
    second waits is incidental (the ``DC`` counter row, created by the first start here), so
    the test does not assert it (experiment E4)."""
    second = staff("syn-receiver-2", "receipt.create")

    def start(who: Authority) -> Any:
        return lambda: receiving.start(
            who, supplier=world.supplier, delivery_date=date(2026, 11, 2),
            delivery_reference="SYN-DN-1",
        )  # fmt: skip

    seen = race_and_see(start(world.receiver), start(second))
    race = seen.race
    assert race.first.error is None
    assert _code(race.second.error) is ErrorCode.INVALID_VALUE
    assert "already recorded as DC-000001" in str(race.second.error)
    assert DeliveryCheck.objects.count() == 1
    assert race.second_was_blocked


def test_two_receipts_for_the_same_open_line_never_over_receive(world: World) -> None:
    """Lock: the order row, FOR UPDATE in ``posting._lock_order`` (experiment E2)."""
    order = place_order(world.requester, world.doctor, world.supplier, [(world.item, "100")])
    order_line = order.lines.get()
    one = saved_check(world.receiver, world.supplier, [(world.item, FULL)], reference="SYN-DN-1",
                      order=order, order_line=order_line)  # fmt: skip
    two = saved_check(world.receiver, world.supplier, [(world.item, FULL)], reference="SYN-DN-2",
                      order=order, order_line=order_line)  # fmt: skip
    one.refresh_from_db()
    two.refresh_from_db()
    seen = race_and_see(_post(world.doctor, one), _post(world.other_verifier, two))
    race = seen.race
    assert race.first.error is None
    assert _code(race.second.error) is ErrorCode.VERSION_CONFLICT
    assert orders.received_by_line([order_line.pk]) == {order_line.pk: Decimal(100)}
    assert StockMovement.objects.count() == 1
    assert race.second_was_blocked
    assert seen.waited_for_update_of(PurchaseOrder._meta.db_table), seen.waits


def test_a_cancel_and_a_receipt_on_one_line_at_once_never_both_take_the_quantity(
    world: World,
) -> None:
    """Lock: the order row, taken first by ``orders.set_disposition`` and by
    ``posting._lock_order`` (E2 removes the posting's lock: the receipt posts). Without the
    disposition's order lock (E3) the receipt deadlocked with the disposition's commit and only
    the kernel's retry saw the cancelled line; that is luck, not a lock, so both sides need it."""
    order = place_order(world.requester, world.doctor, world.supplier, [(world.item, "100")])
    order_line = order.lines.get()
    check = saved_check(world.receiver, world.supplier, [(world.item, FULL)], order=order,
                        order_line=order_line)  # fmt: skip
    check.refresh_from_db()

    def cancel() -> Any:
        return orders.set_disposition(world.requester, order_line.pk, order_line.version,
                                      disposition="cancel", note="SYN not available")  # fmt: skip

    seen = race_and_see(cancel, _post(world.doctor, check))
    race = seen.race
    assert race.first.error is None
    assert _code(race.second.error) is ErrorCode.VERSION_CONFLICT
    assert not StockMovement.objects.exists()
    assert PurchaseOrder.objects.get().lines.get().disposition == "cancelled"
    assert race.second_was_blocked
    assert seen.waited_for_update_of(PurchaseOrder._meta.db_table), seen.waits
