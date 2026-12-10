"""Verify and post a delivery check through the S02 kernel (S03 step 3; T22, Q-18 PROPOSED).

Expected values are written out by hand: a strip is 10 tablets, a box 100. SYN-01: 12 strips
delivered, 10 accepted, 2 rejected = exactly 100 owned tablets and 20 excluded.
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
from clinic.operations.kernel import CommandContext, Outcome
from clinic.operations.models import AuditEvent, PostedDocument
from clinic.purchasing import orders, posting, receiving
from clinic.purchasing.models import DeliveryCheck, Supplier
from clinic.purchasing.testing import LineSpec, Staff, place_order, saved_check
from clinic.shared.errors import ClinicError, ErrorCode

pytestmark = pytest.mark.django_db


def ctx(authority: Authority) -> CommandContext:
    return CommandContext(authority, request_id="syn-request")


def post(verifier: Authority, check: DeliveryCheck, key: uuid.UUID | None = None) -> Outcome:
    check.refresh_from_db()
    return posting.verify_and_post(
        ctx(verifier), key=key or uuid.uuid4(), check_id=check.pk, version=check.version
    )


def no_money() -> None:
    assert not Journal.objects.exists()
    assert not Obligation.objects.exists()


SYN_01 = LineSpec(pack="strip", offered="12", accepted="10", rejected="2",
                  reason="damaged_on_arrival", custody="returned_with_delivery")  # fmt: skip


def test_syn_01_twelve_strips_delivered_ten_accepted_is_exactly_100_owned_and_20_excluded(
    receiver: Authority, doctor: Authority, supplier: Supplier, paracetamol: Item,
    pharmacy: Location,
) -> None:  # fmt: skip
    check = saved_check(receiver, supplier, [(paracetamol, SYN_01)])
    outcome = post(doctor, check)
    wire = outcome.to_wire()
    assert wire["document_number"] == "RCV-000001"
    assert wire["accepted_base_qty"] == "100.000000"
    assert wire["rejected_base_qty"] == "20.000000"
    assert wire["financial_effect"] == "none"
    assert wire["replayed"] is False
    movement = StockMovement.objects.get()
    assert movement.delta == Decimal(100) and movement.kind == "receipt"
    assert movement.location == pharmacy
    assert movement.entered_quantity == Decimal(10)  # in strips, as entered
    layer = StockLayer.objects.get()
    assert layer.original == Decimal(100) and layer.unit_cost is None  # cost unknown until S06
    assert layer.origin_date == check.delivery_date
    batch = Batch.objects.get()
    assert batch.provenance_status == "verified"
    assert ledger.on_hand(batch, pharmacy) == Decimal(100)
    document = PostedDocument.objects.get()
    assert document.created_by == receiver.user  # maker
    assert document.posted_by == doctor.user  # verifier
    assert document.source_date == check.delivery_date
    check.refresh_from_db()
    assert check.status == "posted" and check.verified_by == doctor.user
    line = check.lines.get()
    assert (line.rejected_base, line.rejected_custody) == (Decimal(20), "returned_with_delivery")
    no_money()
    assert ledger.verify_projections() == []


def test_all_rejected_posts_a_receipt_with_no_stock_movement(
    receiver: Authority, doctor: Authority, supplier: Supplier, paracetamol: Item,
    pharmacy: Location,
) -> None:  # fmt: skip
    spec = LineSpec(pack="strip", offered="5", accepted="0", rejected="5",
                    reason="expired_or_short_dated", custody="held_at_clinic")  # fmt: skip
    check = saved_check(receiver, supplier, [(paracetamol, spec)])
    wire = post(doctor, check).to_wire()
    assert wire["accepted_base_qty"] == "0.000000" and wire["rejected_base_qty"] == "50.000000"
    assert wire["movements"] == 0
    assert PostedDocument.objects.get().doc_type == "receipt"
    assert not StockMovement.objects.exists()
    assert not StockLayer.objects.exists()
    assert not Batch.objects.exists()  # rejected goods never become a batch of owned stock
    no_money()


def test_the_receiver_cannot_verify_and_a_verifier_needs_receipt_verify(
    receiver: Authority, doctor: Authority, staff: Staff, supplier: Supplier, paracetamol: Item,
    pharmacy: Location,
) -> None:  # fmt: skip
    check = saved_check(receiver, supplier, [(paracetamol, SYN_01)])
    both = staff("syn-both", "receipt.create", "receipt.verify")
    own = saved_check(both, supplier, [(paracetamol, SYN_01)], reference="SYN-DN-OWN")
    with pytest.raises(ClinicError) as self_verify:
        post(both, own)
    assert self_verify.value.code is ErrorCode.FORBIDDEN
    with pytest.raises(ClinicError) as no_capability:
        post(receiver, check)
    assert no_capability.value.code is ErrorCode.FORBIDDEN
    assert AuditEvent.objects.filter(outcome="denied").exists()
    assert not StockMovement.objects.exists()


def test_an_unsubmitted_check_is_not_posted_and_held_batches_go_to_hold(
    receiver: Authority, doctor: Authority, supplier: Supplier, paracetamol: Item,
    pharmacy: Location,
) -> None:  # fmt: skip
    draft = receiving.start(receiver, supplier=supplier, delivery_date=date(2026, 11, 2),
                            delivery_reference="SYN-DN-DRAFT")  # fmt: skip
    with pytest.raises(ClinicError, match="not been saved for verification"):
        post(doctor, draft)
    spec = LineSpec(pack=None, offered="30", accepted="30", rejected="0", lot="",
                    expiry=None, precision="unknown")  # fmt: skip
    check = saved_check(receiver, supplier, [(paracetamol, spec)])
    wire = post(doctor, check).to_wire()
    assert wire["held_lines"] == 1
    movement = StockMovement.objects.get()
    assert movement.location.kind == "hold" and movement.delta == Decimal(30)
    assert movement.batch.provenance_status == "unverified"


def test_posting_twice_replays_or_conflicts_and_never_doubles_stock(
    receiver: Authority, doctor: Authority, staff: Staff, supplier: Supplier, paracetamol: Item,
    pharmacy: Location,
) -> None:  # fmt: skip
    check = saved_check(receiver, supplier, [(paracetamol, SYN_01)])
    check.refresh_from_db()
    version = check.version
    key = uuid.uuid4()
    first = posting.verify_and_post(ctx(doctor), key=key, check_id=check.pk, version=version)
    again = posting.verify_and_post(ctx(doctor), key=key, check_id=check.pk, version=version)
    assert again.replayed and again.document_number == first.document_number
    other = staff("syn-verifier-2", "receipt.verify")
    with pytest.raises(ClinicError) as conflict:
        posting.verify_and_post(ctx(other), key=uuid.uuid4(), check_id=check.pk, version=version)
    assert conflict.value.code is ErrorCode.VERSION_CONFLICT
    assert StockMovement.objects.count() == 1


def test_an_order_line_is_received_from_posted_receipts_only(
    receiver: Authority, doctor: Authority, requester: Authority, supplier: Supplier,
    paracetamol: Item, pharmacy: Location,
) -> None:  # fmt: skip
    order = place_order(requester, doctor, supplier, [(paracetamol, "200")])
    order_line = order.lines.get()
    spec = LineSpec(pack="box", offered="1", accepted="1", rejected="0")
    check = saved_check(receiver, supplier, [(paracetamol, spec)], order=order,
                        order_line=order_line)  # fmt: skip
    assert orders.received_by_line([order_line.pk]) == {}  # a saved check receives nothing
    post(doctor, check)
    assert orders.received_by_line([order_line.pk]) == {order_line.pk: Decimal(100)}
    assert orders.open_quantity(order_line, orders.received_by_line([order_line.pk])) == 100
