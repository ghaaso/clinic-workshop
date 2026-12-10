"""Receipt failures, duplicates and reversal (S03 step 4; T13 as far as S03 reaches).

A fault injected at any checkpoint of the posting rolls back every accepted line, every batch
recorded for it and the posted header; the delivery check stays an unposted draft at the same
version, so the verifier can post it afterwards. Quantities are written out by hand (strip =
10 tablets, box = 100).
"""

from __future__ import annotations

import uuid
from datetime import date
from decimal import Decimal

import pytest

from clinic.catalogue.models import Item
from clinic.finance.models import Journal, Obligation
from clinic.identity.permissions import Authority
from clinic.inventory import ledger
from clinic.inventory.models import Batch, Location, StockLayer, StockMovement
from clinic.operations import faults
from clinic.operations.kernel import CommandContext
from clinic.operations.models import AuditEvent, OperationRecord, PostedDocument
from clinic.operations.reversal import reverse_document
from clinic.purchasing import orders, posting, receiving
from clinic.purchasing.models import DeliveryCheck, Supplier
from clinic.purchasing.testing import LineSpec, Staff, place_order, saved_check
from clinic.shared.errors import ClinicError, ErrorCode

pytestmark = pytest.mark.django_db

LOT_A = LineSpec(pack="strip", offered="12", accepted="10", rejected="2",
                 reason="damaged_on_arrival", custody="returned_with_delivery")  # fmt: skip
LOT_B = LineSpec(pack="box", offered="1", accepted="1", rejected="0", lot="SYN-LOT-B",
                 expiry=date(2029, 1, 1), precision="month")  # fmt: skip


def ctx(authority: Authority) -> CommandContext:
    return CommandContext(authority, request_id="syn-request")


def nothing_written(check: DeliveryCheck, version: int) -> None:
    assert not PostedDocument.objects.exists()
    assert not OperationRecord.objects.exists()
    assert not StockMovement.objects.exists()
    assert not StockLayer.objects.exists()
    assert not Batch.objects.exists()
    assert not Journal.objects.exists() and not Obligation.objects.exists()
    check.refresh_from_db()
    assert (check.status, check.version, check.verified_by) == ("draft", version, None)


@pytest.mark.parametrize(
    "checkpoint",
    ["after_document", "after_batches", "after_movements", "after_audit", "before_commit"],
)
def test_a_fault_anywhere_rolls_back_every_accepted_line_of_a_mixed_batch_receipt(
    checkpoint: str, receiver: Authority, doctor: Authority, supplier: Supplier,
    paracetamol: Item, pharmacy: Location,
) -> None:  # fmt: skip
    check = saved_check(receiver, supplier, [(paracetamol, LOT_A), (paracetamol, LOT_B)])
    check.refresh_from_db()
    version = check.version
    with faults.inject(faults.fail_at(checkpoint)), pytest.raises(faults.InjectedFault):
        posting.verify_and_post(ctx(doctor), key=uuid.uuid4(), check_id=check.pk, version=version)
    nothing_written(check, version)
    # Nothing was half-done: the same check posts afterwards, both lots in full.
    wire = posting.verify_and_post(
        ctx(doctor), key=uuid.uuid4(), check_id=check.pk, version=version
    ).to_wire()
    assert wire["accepted_base_qty"] == "200.000000"  # 10 strips + 1 box
    assert sorted(StockMovement.objects.values_list("delta", flat=True)) == [100, 100]
    assert Batch.objects.count() == 2
    assert ledger.verify_projections() == []


def test_the_same_delivery_cannot_be_received_twice(
    receiver: Authority, doctor: Authority, staff: Staff, supplier: Supplier,
    paracetamol: Item, pharmacy: Location,
) -> None:  # fmt: skip
    check = saved_check(receiver, supplier, [(paracetamol, LOT_A)], reference="SYN-DN-7")
    check.refresh_from_db()
    posting.verify_and_post(ctx(doctor), key=uuid.uuid4(), check_id=check.pk, version=check.version)
    # A second check for the posted delivery is refused at the first step...
    with pytest.raises(ClinicError, match=r"already recorded as DC-000001"):
        receiving.start(receiver, supplier=supplier, delivery_date=date(2026, 11, 2),
                        delivery_reference="SYN-DN-7")  # fmt: skip
    # ...while the same reference from another supplier is another delivery.
    other = orders.create_supplier(staff("syn-buyer", "purchase.request"), name="SYN Supplier B")
    receiving.start(receiver, supplier=other, delivery_date=date(2026, 11, 2),
                    delivery_reference="SYN-DN-7")  # fmt: skip
    # The posted check itself cannot be posted again, with a new key or by another verifier.
    second = staff("syn-verifier-2", "receipt.verify")
    with pytest.raises(ClinicError) as again:
        posting.verify_and_post(
            ctx(second), key=uuid.uuid4(), check_id=check.pk, version=check.version
        )
    assert again.value.code is ErrorCode.VERSION_CONFLICT
    assert StockMovement.objects.count() == 1


def test_one_key_for_two_checks_is_an_idempotency_conflict(
    receiver: Authority, doctor: Authority, supplier: Supplier, paracetamol: Item,
    pharmacy: Location,
) -> None:  # fmt: skip
    first = saved_check(receiver, supplier, [(paracetamol, LOT_A)], reference="SYN-DN-1")
    second = saved_check(receiver, supplier, [(paracetamol, LOT_B)], reference="SYN-DN-2")
    first.refresh_from_db()
    second.refresh_from_db()
    key = uuid.uuid4()
    posting.verify_and_post(ctx(doctor), key=key, check_id=first.pk, version=first.version)
    with pytest.raises(ClinicError) as conflict:
        posting.verify_and_post(ctx(doctor), key=key, check_id=second.pk, version=second.version)
    assert conflict.value.code is ErrorCode.IDEMPOTENCY_CONFLICT
    second.refresh_from_db()
    assert second.status == "draft"


def test_reversal_through_history_removes_the_stock_and_reopens_the_order_line(
    receiver: Authority, doctor: Authority, requester: Authority, staff: Staff,
    supplier: Supplier, paracetamol: Item, pharmacy: Location,
) -> None:  # fmt: skip
    order = place_order(requester, doctor, supplier, [(paracetamol, "200")])
    order_line = order.lines.get()
    spec = LineSpec(pack="box", offered="2", accepted="2", rejected="0")
    check = saved_check(receiver, supplier, [(paracetamol, spec)], order=order,
                        order_line=order_line)  # fmt: skip
    check.refresh_from_db()
    receipt = posting.verify_and_post(
        ctx(doctor), key=uuid.uuid4(), check_id=check.pk, version=check.version
    )
    assert orders.open_quantity(order_line, orders.received_by_line([order_line.pk])) == 0
    reverser = staff("syn-reverser", "stock.reverse", "audit.read")
    reverse_document(ctx(reverser), key=uuid.uuid4(), document_id=receipt.document_id,
                     reason="SYN received against the wrong order")  # fmt: skip
    batch = Batch.objects.get()
    assert ledger.on_hand(batch, pharmacy) == Decimal(0)
    assert orders.received_by_line([order_line.pk]) == {}
    assert orders.open_quantity(order_line, {}) == Decimal(200)
    check.refresh_from_db()
    assert check.status == "posted"  # the original stays as history; the reversal is separate
    assert ledger.verify_projections() == []
    assert not Journal.objects.exists()


def test_an_all_rejected_receipt_reverses_with_no_movement(
    receiver: Authority, doctor: Authority, staff: Staff, supplier: Supplier,
    paracetamol: Item, pharmacy: Location,
) -> None:  # fmt: skip
    spec = LineSpec(pack="strip", offered="3", accepted="0", rejected="3",
                    reason="wrong_item_or_strength", custody="held_at_clinic")  # fmt: skip
    check = saved_check(receiver, supplier, [(paracetamol, spec)])
    check.refresh_from_db()
    receipt = posting.verify_and_post(
        ctx(doctor), key=uuid.uuid4(), check_id=check.pk, version=check.version
    )
    reverser = staff("syn-reverser", "stock.reverse", "audit.read")
    outcome = reverse_document(ctx(reverser), key=uuid.uuid4(), document_id=receipt.document_id,
                               reason="SYN recorded twice")  # fmt: skip
    assert outcome.result["reversed_movements"] == 0
    assert not StockMovement.objects.exists()


def test_an_order_line_closed_after_the_check_was_saved_blocks_posting(
    receiver: Authority, doctor: Authority, requester: Authority, supplier: Supplier,
    paracetamol: Item, pharmacy: Location,
) -> None:  # fmt: skip
    order = place_order(requester, doctor, supplier, [(paracetamol, "100")])
    order_line = order.lines.get()
    spec = LineSpec(pack="box", offered="1", accepted="1", rejected="0")
    check = saved_check(receiver, supplier, [(paracetamol, spec)], order=order,
                        order_line=order_line)  # fmt: skip
    order_line.refresh_from_db()
    orders.set_disposition(requester, order_line.pk, order_line.version, disposition="cancel",
                           note="SYN supplier cannot supply")  # fmt: skip
    check.refresh_from_db()
    with pytest.raises(ClinicError) as closed:
        posting.verify_and_post(
            ctx(doctor), key=uuid.uuid4(), check_id=check.pk, version=check.version
        )
    assert closed.value.code is ErrorCode.VERSION_CONFLICT
    assert not StockMovement.objects.exists()
    assert AuditEvent.objects.filter(action=posting.OPERATION).count() == 0
