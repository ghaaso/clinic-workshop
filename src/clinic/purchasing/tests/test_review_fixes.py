"""Regression tests for the S03 refutation review's confirmed findings (task record, evidence
review-2026-11-04.md): H1 a receipt posted against a cancelled order, M2 invoice files readable
by any receiver or verifier, M3 a rejection posted without custody, and the low findings fixed
with them (L5, L6, L8, L9, L10)."""

from __future__ import annotations

import io
import uuid
from decimal import Decimal
from pathlib import Path

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, transaction

from clinic.catalogue.models import Item
from clinic.documents.models import Attachment
from clinic.identity.permissions import Authority
from clinic.identity.testing import Clock
from clinic.inventory.models import Location, StockMovement
from clinic.operations.kernel import CommandContext
from clinic.purchasing import orders, posting, receiving
from clinic.purchasing.models import DeliveryCheck, DeliveryCheckLine, PurchaseOrder, Supplier
from clinic.purchasing.testing import LineSpec, Staff, place_order, saved_check
from clinic.purchasing.tests.test_screens import client_for
from clinic.shared.errors import ClinicError, ErrorCode

pytestmark = pytest.mark.django_db

BOX = LineSpec(pack="box", offered="1", accepted="1", rejected="0")


def _post(verifier: Authority, check: DeliveryCheck) -> object:
    check.refresh_from_db()
    return posting.verify_and_post(
        CommandContext(verifier), key=uuid.uuid4(), check_id=check.pk, version=check.version
    )


def test_h1_an_order_with_a_saved_check_cannot_be_cancelled_and_a_cancelled_order_never_posts(
    requester: Authority, doctor: Authority, receiver: Authority, supplier: Supplier,
    paracetamol: Item, pharmacy: Location,
) -> None:  # fmt: skip
    order = place_order(requester, doctor, supplier, [(paracetamol, "100")])
    check = saved_check(receiver, supplier, [(paracetamol, BOX)], order=order,
                        order_line=order.lines.get())  # fmt: skip
    with pytest.raises(ClinicError, match="not posted yet"):
        orders.cancel_order(requester, order.pk, order.version, reason="SYN no longer needed")
    # Whatever cancelled it (an older row, another writer), posting re-reads the order.
    PurchaseOrder.objects.filter(pk=order.pk).update(status="cancelled", cancel_reason="SYN")
    with pytest.raises(ClinicError) as refused:
        _post(doctor, check)
    assert refused.value.code is ErrorCode.VERSION_CONFLICT
    assert not StockMovement.objects.exists()


def test_m2_an_invoice_file_is_read_only_by_its_receiver_or_a_verifier_while_awaiting(
    staff: Staff, receiver: Authority, doctor: Authority, supplier: Supplier, paracetamol: Item,
    pharmacy: Location, documents_root: Path, password: str, frozen_clock: Clock,
) -> None:  # fmt: skip
    check = receiving.start(receiver, supplier=supplier, delivery_date=frozen_clock.now().date(),
                            delivery_reference="SYN-DN-1")  # fmt: skip
    receiving.set_invoice_and_payment(receiver, check.pk, 1, upload=io.BytesIO(b"%PDF-1.7 SYN"),
                                      upload_name="SYN-INV.pdf")  # fmt: skip
    url = f"/purchases/attachments/{Attachment.objects.get().pk}/"
    own = client_for(receiver, password, frozen_clock)
    other = client_for(staff("syn-receiver-2", "receipt.create"), password, frozen_clock)
    verifier = client_for(doctor, password, frozen_clock)
    assert own.get(url).status_code == 200
    assert other.get(url).status_code == 403
    assert verifier.get(url).status_code == 403  # not saved for verification yet
    check.refresh_from_db()
    line = receiving.add_line(receiver, check.pk, check.version, item=paracetamol,
                              conversion=None)  # fmt: skip
    receiving.set_quantities(receiver, check.pk, check.version + 1, line_id=line.pk,
                             offered="5", accepted="5", rejected="0")  # fmt: skip
    receiving.set_batch(receiver, check.pk, check.version + 2, line_id=line.pk, lot="SYN-LOT",
                        expiry_date=None, expiry_precision="unknown")  # fmt: skip
    receiving.submit(receiver, check.pk, check.version + 3)
    assert verifier.get(url).status_code == 200
    _post(doctor, check)
    assert own.get(url).status_code == 403 and verifier.get(url).status_code == 403


def test_m3_a_rejection_entered_after_the_batch_step_needs_custody_before_saving(
    receiver: Authority, supplier: Supplier, paracetamol: Item
) -> None:
    check = saved_check(receiver, supplier, [(paracetamol, BOX)])
    line = check.lines.get()
    receiving.set_quantities(receiver, check.pk, check.version, line_id=line.pk, offered="1",
                             accepted="0", rejected="1",
                             rejected_reason="damaged_on_arrival")  # fmt: skip
    check.refresh_from_db()
    assert receiving.incomplete_lines(check) == ["Line 1: enter the batch and expiry."]
    with pytest.raises(ClinicError, match="enter the batch"):
        receiving.submit(receiver, check.pk, check.version)
    with pytest.raises(IntegrityError), transaction.atomic():
        DeliveryCheckLine.objects.filter(pk=line.pk).update(batch_entered=True)


def test_l5_l6_a_refused_save_keeps_nothing_and_writes_no_file_for_a_stale_form(
    receiver: Authority, supplier: Supplier, documents_root: Path, password: str,
    frozen_clock: Clock,
) -> None:  # fmt: skip
    check = receiving.start(receiver, supplier=supplier, delivery_date=frozen_clock.now().date(),
                            delivery_reference="SYN-DN-1")  # fmt: skip
    with pytest.raises(ClinicError) as stale:
        receiving.set_invoice_and_payment(receiver, check.pk, 99, upload=io.BytesIO(b"%PDF-1"),
                                          upload_name="SYN.pdf")  # fmt: skip
    assert stale.value.code is ErrorCode.VERSION_CONFLICT
    assert not any(path.is_file() for path in documents_root.rglob("*"))
    client = client_for(receiver, password, frozen_clock)
    invoice = SimpleUploadedFile("SYN-INV.pdf", b"%PDF-1.7 SYN", content_type="application/pdf")
    refused = client.post(f"/purchases/receive/{check.pk}/4/", {
        "version": "1", "invoice_reference": "SYN-INV-1", "invoice_file": invoice,
        "payment_noted": "1.00"})  # fmt: skip
    assert "Add at least one line" in refused.content.decode()
    check.refresh_from_db()
    assert (check.version, check.invoice_reference, check.payment_noted_minor) == (1, "", None)
    assert not Attachment.objects.exists()


def test_l8_l9_l10_amount_bound_zero_accepted_on_a_closed_line_and_the_verifier_hub(
    staff: Staff, requester: Authority, doctor: Authority, receiver: Authority, supplier: Supplier,
    paracetamol: Item, password: str, frozen_clock: Clock,
) -> None:  # fmt: skip
    check = receiving.start(receiver, supplier=supplier, delivery_date=frozen_clock.now().date(),
                            delivery_reference="SYN-DN-1")  # fmt: skip
    with pytest.raises(ClinicError, match="above zero"):
        receiving.set_invoice_and_payment(receiver, check.pk, 1, payment_noted="9" * 24)
    order = place_order(requester, doctor, supplier, [(paracetamol, "100")])
    order_line = order.lines.get()
    orders.set_disposition(requester, order_line.pk, 1, disposition="cancel", note="SYN")
    other = receiving.start(receiver, supplier=supplier, delivery_date=frozen_clock.now().date(),
                            delivery_reference="SYN-DN-2", purchase_order=order)  # fmt: skip
    line = receiving.add_line(receiver, other.pk, 1, item=paracetamol, conversion=None,
                              order_line=order_line)  # fmt: skip
    rejected = receiving.set_quantities(
        receiver, other.pk, 2, line_id=line.pk, offered="100", accepted="0", rejected="100",
        rejected_reason="not_ordered",
    )  # fmt: skip
    assert rejected.accepted_base == Decimal(0)
    # Root gate G03-07: receipt.verify alone (the doctor fixture also holds supplier.read).
    verifier_only = client_for(staff("syn-verifier-only", "receipt.verify"), password, frozen_clock)
    assert verifier_only.get("/purchases/").status_code == 200
