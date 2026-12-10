"""The S03 screens: every route refuses anonymous and unauthorized callers, every page stays in
its registered regions (the S01 structural audit), and the whole flow works through the
screens: supplier, request, verbal approval, ordered, four receiving steps, verification by
another person, Operation status. This is server-rendered HTML; it is not a usability test.
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from decimal import Decimal

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client

from clinic.catalogue.models import Item
from clinic.identity.permissions import Authority
from clinic.identity.testing import Clock, enrol, sign_in_client
from clinic.inventory.models import Location, StockMovement
from clinic.purchasing.models import DeliveryCheck, PurchaseOrder, PurchaseOrderLine, Supplier
from clinic.purchasing.testing import LineSpec, Staff, place_order, saved_check
from clinic.ui.screens import BY_KEY
from clinic.ui.tests.test_screens import check_page

pytestmark = pytest.mark.django_db

ANY = uuid.UUID(int=1)
ROUTES = [
    "/stock/reorder/",
    "/purchases/",
    "/purchases/request/",
    f"/purchases/requests/{ANY}/",
    f"/purchases/requests/{ANY}/approval/",
    "/purchases/receive/",
    f"/purchases/receive/{ANY}/2/",
    f"/purchases/receive/{ANY}/2/{ANY}/",
    f"/purchases/receive/{ANY}/3/{ANY}/",
    f"/purchases/receive/{ANY}/4/",
    "/purchases/awaiting-verification/",
    f"/purchases/awaiting-verification/{ANY}/",
    f"/purchases/attachments/{ANY}/",
    "/purchases/not-supplied/",
    f"/purchases/not-supplied/{ANY}/",
    "/suppliers/new/",
    f"/suppliers/{ANY}/",
    f"/suppliers/{ANY}/schedule/",
]


def client_for(authority: Authority, password: str, clock: Clock) -> Client:
    user = authority.user
    assert user is not None
    user.set_password(password)
    user.must_change_password = False
    user.save()
    enrol(user, clock.now())
    return sign_in_client(user, password, clock)


def page(client: Client, url: str, screen: str) -> str:
    response = client.get(url)
    assert response.status_code == 200, (url, response.status_code)
    html = response.content.decode()
    check_page(html, BY_KEY[screen].regions)
    return html


def test_every_route_refuses_anonymous_and_unauthorized_callers(
    staff: Staff, password: str, frozen_clock: Clock
) -> None:
    anonymous = Client()
    outsider = client_for(staff("syn-outsider", "catalogue.read"), password, frozen_clock)
    for url in ROUTES:
        for method in (anonymous.get, anonymous.post):
            response = method(url)
            assert response.status_code == 302 and "/login/" in response["Location"], url
        assert outsider.get(url).status_code == 403, url
        assert outsider.post(url, {"version": "1"}).status_code == 403, url
    assert not StockMovement.objects.exists()


def test_the_whole_flow_through_the_screens(
    staff: Staff, password: str, frozen_clock: Clock, paracetamol: Item, pharmacy: Location,
    documents_root: object,
) -> None:  # fmt: skip
    requester = staff("syn-requester", "purchase.request", "order.line.update", "supplier.read",
                      "stock.read")  # fmt: skip
    doctor = staff("syn-doctor", "purchase.approve", "receipt.verify", "supplier.read")
    receiver = staff("syn-receiver", "receipt.create", "supplier.read")
    buyer = client_for(requester, password, frozen_clock)
    page(buyer, "/purchases/", "purchases")
    page(buyer, "/stock/reorder/", "reorder")

    page(buyer, "/suppliers/new/", "supplier_new")
    response = buyer.post("/suppliers/new/", {"name": "SYN Supplier A", "contact": "SYN rep"})
    supplier = Supplier.objects.get()
    assert response["Location"] == f"/suppliers/{supplier.pk}/"
    page(buyer, f"/suppliers/{supplier.pk}/schedule/", "supplier_schedule")
    buyer.post(f"/suppliers/{supplier.pk}/schedule/", {
        "version": "1", "usual_order_days": "SYN most Fridays", "usual_delivery_days": "",
        "order_channel": "SYN phone"})  # fmt: skip
    supplier.refresh_from_db()
    assert supplier.usual_order_days == "SYN most Fridays"
    assert "information only" in page(buyer, f"/suppliers/{supplier.pk}/", "supplier")

    page(buyer, "/purchases/request/", "purchase_request_new")
    buyer.post("/purchases/request/", {"supplier": str(supplier.pk), "note": ""})
    order = PurchaseOrder.objects.get()
    base = f"/purchases/requests/{order.pk}"
    strip = paracetamol.conversions.get(unit_label="strip")
    buyer.post(f"{base}/", {"version": "1", "item_pack": f"{paracetamol.pk}:{strip.pk}",
                            "quantity": "10"})  # fmt: skip
    assert "100 tablet" in page(buyer, f"{base}/", "purchase_request")
    page(buyer, f"{base}/submit/", "purchase_request_step")
    buyer.post(f"{base}/submit/", {"version": "2"})
    assert doctor.user is not None
    given = frozen_clock.advance(minutes=2) - timedelta(minutes=1)  # after the request, before now
    buyer.post(f"{base}/approval/", {
        "version": "3", "approver": str(doctor.user.pk), "method": "verbal_phone",
        "given_at": given.strftime("%Y-%m-%d %H:%M"), "note": "SYN approved by phone"})  # fmt: skip
    buyer.post(f"{base}/ordered/", {"version": "4", "reference": "SYN-CALL-9"})
    order.refresh_from_db()
    assert order.status == "ordered" and order.approved_by == doctor.user

    hands = client_for(receiver, password, frozen_clock)
    page(hands, "/purchases/receive/", "receive_delivery")
    response = hands.post("/purchases/receive/", {
        "supplier": str(supplier.pk), "delivery_date": "2026-11-02",
        "delivery_reference": "SYN-DN-1", "purchase_order": str(order.pk)})  # fmt: skip
    check = DeliveryCheck.objects.get()
    steps = f"/purchases/receive/{check.pk}"
    assert response["Location"] == f"{steps}/2/"
    page(hands, f"{steps}/2/", "receive_lines")
    order_line = PurchaseOrderLine.objects.get()
    response = hands.post(f"{steps}/2/", {"version": "1", "order_line": str(order_line.pk),
                                          "item_pack": f"{paracetamol.pk}:{strip.pk}"})  # fmt: skip
    line = check.lines.get()
    assert response["Location"] == f"{steps}/2/{line.pk}/"
    quantities = page(hands, f"{steps}/2/{line.pk}/", "receive_quantities")
    # P-05: the quantity labels name the unit they are entered in.
    assert (
        "Delivered (strip of 10 tablet)" in quantities
        and "Rejected (strip of 10 tablet)" in quantities
    )
    # P-08: a draft check is linked to its current step: the lines while one is incomplete.
    assert f'href="{steps}/2/"' in page(hands, "/purchases/", "purchases")
    refused = hands.post(f"{steps}/2/{line.pk}/", {"version": "2", "offered": "12",
                         "accepted": "10", "rejected": "1"})  # fmt: skip
    assert "Accepted plus rejected must equal" in refused.content.decode()
    # P-06: the arithmetic is said once, with the numbers; no second copy under the other field.
    refused_html = refused.content.decode()
    assert "10 accepted + 1 rejected = 11, but 12 were delivered." in refused_html
    assert refused_html.count("12 were delivered") == 2, "the summary and the field, one sentence"
    assert "must equal offered" not in refused_html
    hands.post(f"{steps}/2/{line.pk}/", {"version": "2", "offered": "12", "accepted": "10",
               "rejected": "2", "rejected_reason": "damaged_on_arrival"})  # fmt: skip
    page(hands, f"{steps}/3/{line.pk}/", "receive_batch")
    hands.post(f"{steps}/3/{line.pk}/", {"version": "3", "lot": "SYN-LOT-A",
               "expiry_date": "2028-05-31", "expiry_precision": "day",
               "rejected_custody": "returned_with_delivery"})  # fmt: skip
    finish = page(hands, f"{steps}/4/", "receive_finish")
    assert "Send for verification" in finish and "Save delivery check" not in finish  # P-07
    assert f'href="{steps}/4/"' in page(hands, "/purchases/", "purchases")  # P-08: lines done
    invoice = SimpleUploadedFile("SYN-INV-1.pdf", b"%PDF-1.7 SYN", content_type="application/pdf")
    response = hands.post(f"{steps}/4/", {"version": "4", "invoice_reference": "SYN-INV-1",
                          "invoice_file": invoice, "payment_noted": "12.50",
                          "payment_note": "SYN cash at the door"})  # fmt: skip
    assert response.status_code == 302, response.content.decode()[:2000]
    check.refresh_from_db()
    assert check.submitted_at is not None and check.status == "draft"
    assert not StockMovement.objects.exists()  # saved is not posted

    verifier = client_for(doctor, password, frozen_clock)
    assert check.number in page(verifier, "/purchases/awaiting-verification/",
                                "awaiting_verification")  # fmt: skip
    url = f"/purchases/awaiting-verification/{check.pk}/"
    page(verifier, url, "verify_receipt")
    assert check.invoice_attachment_id is not None
    download = verifier.get(f"/purchases/attachments/{check.invoice_attachment_id}/")
    assert download.content == b"%PDF-1.7 SYN" and download["Content-Type"] == "application/pdf"
    key = uuid.uuid4()
    missing = verifier.post(url, {"version": str(check.version), "key": str(key),
                                  "checked": "on"})  # fmt: skip
    assert "stays a draft" in missing.content.decode()
    response = verifier.post(url, {"version": str(check.version), "key": str(key),
                                   "checked": "on", "payment_draft_seen": "on"})  # fmt: skip
    assert response["Location"] == f"/operations/{key}/"
    movement = StockMovement.objects.get()
    assert movement.delta == Decimal(100)
    assert verifier.get(url).status_code == 403  # posted: no longer awaiting


def test_the_receiver_sees_why_they_cannot_verify_their_own_check(
    staff: Staff, password: str, frozen_clock: Clock, paracetamol: Item, pharmacy: Location,
    supplier: Supplier,
) -> None:  # fmt: skip
    both = staff("syn-both", "receipt.create", "receipt.verify")
    spec = LineSpec(pack="strip", offered="1", accepted="1", rejected="0")
    check = saved_check(both, supplier, [(paracetamol, spec)])
    client = client_for(both, password, frozen_clock)
    url = f"/purchases/awaiting-verification/{check.pk}/"
    assert "another person verifies it" in page(client, url, "verify_receipt")
    assert client.post(url, {"version": "9", "key": str(uuid.uuid4()),
                             "checked": "on"}).status_code == 403  # fmt: skip
    # Another receiver cannot open someone else's draft steps.
    other = client_for(staff("syn-receiver-2", "receipt.create"), password, frozen_clock)
    assert other.get(f"/purchases/receive/{check.pk}/2/").status_code == 403
    assert not StockMovement.objects.exists()


def test_lines_not_supplied_and_their_disposition(
    requester: Authority, doctor: Authority, supplier: Supplier, paracetamol: Item,
    password: str, frozen_clock: Clock,
) -> None:  # fmt: skip
    order = place_order(requester, doctor, supplier, [(paracetamol, "200")])
    line = order.lines.get()
    client = client_for(requester, password, frozen_clock)
    listed = page(client, "/purchases/not-supplied/", "lines_not_supplied")
    assert order.number in listed and "200 tablet" in listed
    page(client, f"/purchases/not-supplied/{line.pk}/", "line_disposition")
    response = client.post(f"/purchases/not-supplied/{line.pk}/", {
        "version": "1", "disposition": "not_supplied", "note": "SYN out of stock"})  # fmt: skip
    assert response["Location"] == "/purchases/not-supplied/"
    line.refresh_from_db()
    assert line.disposition == "not_supplied" and line.supplier_note == "SYN out of stock"
    carry = client.post(f"/purchases/not-supplied/{line.pk}/", {
        "version": "2", "disposition": "carry_forward", "target": ""})  # fmt: skip
    # P-06: the error summary names what to do (the sentence the service gave), not "Required.".
    assert "Carry to request: Choose the request to carry this line to." in carry.content.decode()


def test_the_disposition_trail_keeps_lines_not_supplied_for_someone_without_purchases(
    requester: Authority, doctor: Authority, supplier: Supplier, paracetamol: Item,
    staff: Staff, password: str, frozen_clock: Clock,
) -> None:  # fmt: skip
    """A person holding only order.line.update opens Lines not supplied and a line's page but not
    Purchases: the trail drops Purchases and keeps the working link to Lines not supplied (the
    screen's own requirement is what is tested, not whether its parent is visible)."""
    order = place_order(requester, doctor, supplier, [(paracetamol, "200")])
    line = order.lines.get()
    updater = client_for(staff("syn-updater", "order.line.update"), password, frozen_clock)
    html = page(updater, f"/purchases/not-supplied/{line.pk}/", "line_disposition")
    trail = html.split('aria-label="Breadcrumb"')[1].split("</nav>")[0]
    assert 'href="/purchases/not-supplied/"' in trail
    assert 'href="/purchases/"' not in trail
    assert updater.get("/purchases/not-supplied/").status_code == 200
    assert updater.get("/purchases/").status_code == 403


def test_stored_names_read_as_words_on_the_forms_and_stay_the_stored_names_in_the_models() -> None:
    """P-04: a display mapping; the model choices keep the stored names, so no migration."""
    from clinic.purchasing import forms
    from clinic.purchasing.models import APPROVAL_METHODS, CUSTODY, REJECTION_REASONS

    rejected = dict(forms.QuantitiesForm().fields["rejected_reason"].choices)  # type: ignore[attr-defined]
    assert rejected["damaged_on_arrival"] == "Damaged on arrival"
    assert (
        dict(forms.BatchForm().fields["rejected_custody"].choices)[  # type: ignore[attr-defined]
            "returned_with_delivery"
        ]
        == "Returned with the delivery"
    )
    assert dict(forms.ApprovalForm().fields["method"].choices)["verbal_in_person"] == (  # type: ignore[attr-defined]
        "Spoken, in person"
    )
    assert ("damaged_on_arrival", "damaged_on_arrival") in REJECTION_REASONS
    assert ("verbal_in_person", "verbal_in_person") in APPROVAL_METHODS
    assert ("held_at_clinic", "held_at_clinic") in CUSTODY
