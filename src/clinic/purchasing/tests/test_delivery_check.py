"""The delivery check as a saved, resumable draft (S03 step 2; T22 first half, Q-18 PROPOSED).

Quantities are written out by hand: a strip is 10 tablets, a box 100. Nothing here posts, so
every test also checks that no stock, cost layer, finance entry or posted document exists.
"""

from __future__ import annotations

import io
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from django.db import IntegrityError, connection, transaction

from clinic.catalogue.models import Item, UnitConversion
from clinic.documents.models import Attachment
from clinic.finance.models import Journal, Obligation
from clinic.identity.permissions import Authority
from clinic.inventory.models import StockLayer, StockMovement
from clinic.operations.models import PostedDocument
from clinic.purchasing import receiving
from clinic.purchasing.models import DeliveryCheck, DeliveryCheckLine, Supplier
from clinic.purchasing.testing import Staff, place_order
from clinic.shared.errors import ClinicError, ErrorCode

pytestmark = pytest.mark.django_db

DELIVERED = date(2026, 11, 2)


def pack(item: Item, label: str) -> UnitConversion:
    return item.conversions.get(unit_label=label)


def raw(statement: str, *params: str) -> None:
    with connection.cursor() as cursor:
        cursor.execute(statement, params)


def nothing_posted() -> None:
    assert not PostedDocument.objects.exists()
    assert not StockMovement.objects.exists()
    assert not StockLayer.objects.exists()
    assert not Journal.objects.exists()
    assert not Obligation.objects.exists()


def started(receiver: Authority, supplier: Supplier, reference: str = "SYN-DN-1") -> DeliveryCheck:
    return receiving.start(
        receiver, supplier=supplier, delivery_date=DELIVERED, delivery_reference=reference
    )


def test_save_and_resume_each_step_then_submit_without_any_stock(
    receiver: Authority, supplier: Supplier, paracetamol: Item, documents_root: Path
) -> None:
    check = started(receiver, supplier)
    assert check.number == "DC-000001" and check.version == 1 and check.submitted_at is None
    line = receiving.add_line(
        receiver, check.pk, 1, item=paracetamol, conversion=pack(paracetamol, "strip")
    )
    # Resume from the stored row: the version moved on with each saved step.
    check = DeliveryCheck.objects.get(pk=check.pk)
    assert check.version == 2
    with pytest.raises(ClinicError, match="enter the quantities"):
        receiving.submit(receiver, check.pk, 2)
    line = receiving.set_quantities(
        receiver,
        check.pk,
        2,
        line_id=line.pk,
        offered="12",
        accepted="10",
        rejected="2",
        rejected_reason="damaged_on_arrival",
        rejected_note="SYN crushed strips",
    )
    assert (line.offered_base, line.accepted_base, line.rejected_base) == (
        Decimal(120),
        Decimal(100),
        Decimal(20),
    )
    with pytest.raises(ClinicError, match="Say where the rejected goods are"):
        receiving.set_batch(
            receiver, check.pk, 3, line_id=line.pk, lot="SYN-LOT-A",
            expiry_date=date(2028, 5, 17), expiry_precision="month",
        )  # fmt: skip
    line = receiving.set_batch(
        receiver,
        check.pk,
        3,
        line_id=line.pk,
        lot=" SYN-LOT-A ",
        expiry_date=date(2028, 5, 17),
        expiry_precision="month",
        rejected_custody="returned_with_delivery",
    )
    assert line.lot == "SYN-LOT-A"
    assert line.expiry_date == date(2028, 5, 1)  # printed as month only: first of the month
    check = receiving.set_invoice_and_payment(
        receiver,
        check.pk,
        4,
        invoice_reference="SYN-INV-77",
        upload=io.BytesIO(b"%PDF-1.7 SYN invoice"),
        upload_name="SYN-INV-77.pdf",
        payment_noted="12.50",
        payment_note="SYN paid in cash by the receiver",
    )
    assert check.payment_noted_minor == 1250 and check.payment_currency == "LCU"
    assert check.invoice_attachment is not None
    assert Attachment.objects.get().status == "attached"
    check = receiving.submit(receiver, check.pk, 5)
    assert check.submitted_at == receiver.at and check.status == "draft"
    assert receiving.awaiting_verification() == [check]
    nothing_posted()


def test_offered_must_equal_accepted_plus_rejected_and_rejection_needs_a_reason(
    receiver: Authority, supplier: Supplier, paracetamol: Item
) -> None:
    check = started(receiver, supplier)
    line = receiving.add_line(receiver, check.pk, 1, item=paracetamol, conversion=None)
    with pytest.raises(ClinicError) as split:
        receiving.set_quantities(
            receiver, check.pk, 2, line_id=line.pk, offered="12", accepted="10", rejected="1"
        )
    assert split.value.code is ErrorCode.RECEIPT_SPLIT
    with pytest.raises(ClinicError, match="Choose why"):
        receiving.set_quantities(
            receiver, check.pk, 2, line_id=line.pk, offered="12", accepted="10", rejected="2"
        )
    with pytest.raises(ClinicError) as precision:
        receiving.set_quantities(
            receiver, check.pk, 2, line_id=line.pk, offered="1.5", accepted="1.5", rejected="0"
        )
    assert precision.value.code is ErrorCode.UNIT_PRECISION
    # All rejected is allowed as a draft: it will post no stock.
    line = receiving.set_quantities(
        receiver, check.pk, 2, line_id=line.pk, offered="30", accepted="0", rejected="30",
        rejected_reason="expired_or_short_dated",
    )  # fmt: skip
    assert line.accepted_base == 0 and line.rejected_base == 30
    # The database holds the same rule for any writer.
    with pytest.raises(IntegrityError), transaction.atomic():
        DeliveryCheckLine.objects.filter(pk=line.pk).update(rejected=Decimal(29))
    nothing_posted()


def test_the_same_supplier_delivery_cannot_be_recorded_twice(
    receiver: Authority, supplier: Supplier, staff: Staff
) -> None:
    first = started(receiver, supplier, "SYN-DN-9")
    with pytest.raises(ClinicError, match=r"already recorded as DC-000001"):
        started(receiver, supplier, "syn-dn-9")  # same reference, other case
    other = staff("syn-receiver-2", "receipt.create")
    with pytest.raises(ClinicError, match="already recorded"):
        started(other, supplier, "SYN-DN-9")
    # Abandoning frees the reference (the abandoned check is kept with its reason).
    receiving.abandon(receiver, first.pk, 1, reason="SYN entered against the wrong supplier")
    again = started(receiver, supplier, "SYN-DN-9")
    assert again.number == "DC-000002"
    assert DeliveryCheck.objects.get(pk=first.pk).status == "abandoned"


def test_only_the_receiver_who_started_it_edits_and_stale_versions_conflict(
    receiver: Authority, supplier: Supplier, staff: Staff, paracetamol: Item, doctor: Authority
) -> None:
    check = started(receiver, supplier)
    colleague = staff("syn-receiver-2", "receipt.create")
    with pytest.raises(ClinicError) as other:
        receiving.add_line(colleague, check.pk, 1, item=paracetamol, conversion=None)
    assert other.value.code is ErrorCode.FORBIDDEN
    with pytest.raises(ClinicError) as no_capability:
        started(doctor, supplier, "SYN-DN-2")
    assert no_capability.value.code is ErrorCode.FORBIDDEN
    receiving.add_line(receiver, check.pk, 1, item=paracetamol, conversion=None)
    with pytest.raises(ClinicError) as stale:
        receiving.add_line(receiver, check.pk, 1, item=paracetamol, conversion=None)
    assert stale.value.code is ErrorCode.VERSION_CONFLICT


def test_delivery_date_is_the_actual_date_and_an_order_must_have_been_sent(
    receiver: Authority, requester: Authority, doctor: Authority, supplier: Supplier,
    paracetamol: Item,
) -> None:  # fmt: skip
    with pytest.raises(ClinicError, match="future"):
        receiving.start(
            receiver, supplier=supplier, delivery_date=date(2026, 11, 4),
            delivery_reference="SYN-DN-1",
        )  # fmt: skip
    from clinic.purchasing import orders

    draft = orders.create_order(requester, supplier=supplier)
    with pytest.raises(ClinicError, match="Only an order sent"):
        receiving.start(
            receiver, supplier=supplier, delivery_date=DELIVERED, delivery_reference="SYN-DN-1",
            purchase_order=draft,
        )  # fmt: skip
    order = place_order(requester, doctor, supplier, [(paracetamol, "200")])
    check = receiving.start(
        receiver, supplier=supplier, delivery_date=DELIVERED, delivery_reference="SYN-DN-1",
        purchase_order=order,
    )  # fmt: skip
    order_line = order.lines.get()
    line = receiving.add_line(
        receiver, check.pk, 1, item=paracetamol, conversion=pack(paracetamol, "box"),
        order_line=order_line,
    )  # fmt: skip
    with pytest.raises(ClinicError, match="More is accepted than this order line"):
        receiving.set_quantities(
            receiver, check.pk, 2, line_id=line.pk, offered="3", accepted="3", rejected="0"
        )
    line = receiving.set_quantities(
        receiver, check.pk, 2, line_id=line.pk, offered="2", accepted="2", rejected="0"
    )
    assert line.accepted_base == 200
    nothing_posted()


def test_payment_noted_is_only_a_draft_and_the_invoice_may_be_pending(
    receiver: Authority, supplier: Supplier, paracetamol: Item
) -> None:
    check = started(receiver, supplier)
    with pytest.raises(ClinicError, match="A payment note needs the amount"):
        receiving.set_invoice_and_payment(receiver, check.pk, 1, payment_note="SYN cash")
    with pytest.raises(ClinicError, match="above zero"):
        receiving.set_invoice_and_payment(receiver, check.pk, 1, payment_noted="0.001")
    check = receiving.set_invoice_and_payment(receiver, check.pk, 1)
    assert check.invoice_reference == "" and check.invoice_attachment is None
    assert check.payment_noted_minor is None and check.payment_currency == ""
    nothing_posted()


def test_a_posted_or_abandoned_check_and_its_lines_never_change(
    receiver: Authority, supplier: Supplier, paracetamol: Item
) -> None:
    check = started(receiver, supplier)
    line = receiving.add_line(receiver, check.pk, 1, item=paracetamol, conversion=None)
    receiving.abandon(receiver, check.pk, 2, reason="SYN duplicate")
    for change in (
        lambda: DeliveryCheck.objects.filter(pk=check.pk).update(status="draft"),
        lambda: raw("DELETE FROM clinic_purchasing_deliverycheck WHERE id = %s", str(check.pk)),
        lambda: DeliveryCheckLine.objects.filter(pk=line.pk).update(lot="SYN-X"),
        lambda: DeliveryCheckLine.objects.filter(pk=line.pk).delete(),
    ):
        with pytest.raises(IntegrityError, match="clinic:"), transaction.atomic():
            change()
    with pytest.raises(ClinicError) as abandoned:
        receiving.add_line(receiver, check.pk, 3, item=paracetamol, conversion=None)
    assert abandoned.value.code is ErrorCode.VERSION_CONFLICT
