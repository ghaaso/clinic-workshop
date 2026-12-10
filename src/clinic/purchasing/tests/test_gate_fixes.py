"""Regression tests for the root's S03 gate round 1 (evidence review-root-gate.md): G03-01 the
rules for recording a verbal approval, and the small P3 fixes made with them."""

from __future__ import annotations

import re
import uuid
from datetime import timedelta

import pytest

from clinic.catalogue.models import Item
from clinic.identity.models import CapabilityGrant
from clinic.identity.permissions import Authority
from clinic.identity.testing import Clock
from clinic.purchasing import orders, receiving
from clinic.purchasing.models import PurchaseOrder, Supplier
from clinic.purchasing.testing import Staff
from clinic.purchasing.tests.test_screens import client_for
from clinic.shared.errors import ClinicError, ErrorCode

pytestmark = pytest.mark.django_db


def _awaiting(requester: Authority, supplier: Supplier, item: Item) -> PurchaseOrder:
    order = orders.create_order(requester, supplier=supplier)
    orders.add_line(requester, order.pk, 1, item=item, conversion=None, quantity="10")
    return orders.request_approval(requester, order.pk, 2)


def _record(
    recorder: Authority, order: PurchaseOrder, approver: Authority, **change: object
) -> None:
    assert approver.user is not None
    arguments: dict[str, object] = {"method": "verbal_phone", "given_at": recorder.at}
    arguments.update(change)
    orders.record_verbal_approval(
        recorder,
        order.pk,
        order.version,
        approver=approver.user,
        **arguments,  # type: ignore[arg-type]
    )


def test_g03_01_nobody_approves_their_own_request_or_records_their_own_approval(
    staff: Staff, supplier: Supplier, paracetamol: Item
) -> None:
    both = staff("syn-both", "purchase.request", "purchase.approve")
    clerk = staff("syn-clerk", "purchase.request")
    order = _awaiting(both, supplier, paracetamol)
    with pytest.raises(ClinicError, match="their own approval"):
        _record(both, order, both)
    with pytest.raises(ClinicError, match="asked for or prepared this purchase"):
        _record(clerk, order, both)
    order.refresh_from_db()
    assert order.status == "approval_requested"


def test_g03_01_recording_needs_a_verified_sign_in(
    requester: Authority, doctor: Authority, supplier: Supplier, paracetamol: Item
) -> None:
    order = _awaiting(requester, supplier, paracetamol)
    unverified = Authority(requester.user, mfa_verified=False, at=requester.at)
    with pytest.raises(ClinicError) as refused:
        _record(unverified, order, doctor)
    assert refused.value.code is ErrorCode.FORBIDDEN
    _record(requester, order, doctor)


def test_g03_01_the_approval_time_lies_between_the_request_and_now_with_authority_at_both(
    requester: Authority, doctor: Authority, supplier: Supplier, paracetamol: Item,
    frozen_clock: Clock,
) -> None:  # fmt: skip
    asked = Authority(requester.user, mfa_verified=True, at=frozen_clock.advance(hours=1))
    order = _awaiting(asked, supplier, paracetamol)
    with pytest.raises(ClinicError, match="earlier than the request"):
        _record(asked, order, doctor, given_at=asked.at - timedelta(minutes=1))
    with pytest.raises(ClinicError, match="future"):
        _record(asked, order, doctor, given_at=asked.at + timedelta(minutes=1))
    frozen_clock.advance(hours=2)
    later = Authority(requester.user, mfa_verified=True, at=frozen_clock.now())
    CapabilityGrant.objects.filter(user=doctor.user, capability_id="purchase.approve").update(
        revoked_at=frozen_clock.now(), revoked_by=requester.user
    )
    with pytest.raises(ClinicError, match="could not approve"):
        _record(later, order, doctor, given_at=asked.at)


def test_g03_01_the_approval_screen_never_offers_the_requester_or_the_recorder(
    staff: Staff, doctor: Authority, supplier: Supplier, paracetamol: Item, password: str,
    frozen_clock: Clock,
) -> None:  # fmt: skip
    asker = staff("syn-asker", "purchase.request", "purchase.approve")
    clerk = staff("syn-clerk", "purchase.request", "purchase.approve")
    order = _awaiting(asker, supplier, paracetamol)
    html = client_for(clerk, password, frozen_clock).get(
        f"/purchases/requests/{order.pk}/approval/"
    ).content.decode()  # fmt: skip
    offered = set(re.findall(r"<option[^>]*>([^<]+)</option>", html))
    assert "SYN Doctor" in offered
    assert not offered & {"SYN Asker", "SYN Clerk"}


def test_g03_09_one_delivery_cannot_be_recorded_twice_under_its_two_references(
    staff: Staff, receiver: Authority, supplier: Supplier, frozen_clock: Clock
) -> None:
    other = staff("syn-receiver-2", "receipt.create", "supplier.read")
    day = frozen_clock.now().date()
    first = receiving.start(receiver, supplier=supplier, delivery_date=day,
                            delivery_reference="SYN-DN-001")  # fmt: skip
    with pytest.raises(ClinicError, match="already recorded as DC-000001"):
        receiving.start(other, supplier=supplier, delivery_date=day, delivery_reference="syn dn001")
    receiving.set_invoice_and_payment(receiver, first.pk, 1, invoice_reference="SYN-INV-9")
    with pytest.raises(ClinicError, match="invoice reference of DC-000001"):
        receiving.start(other, supplier=supplier, delivery_date=day, delivery_reference="SYN INV 9")
    second = receiving.start(other, supplier=supplier, delivery_date=day,
                             delivery_reference="SYN-DN-002")  # fmt: skip
    with pytest.raises(ClinicError, match="delivery reference of DC-000001"):
        receiving.set_invoice_and_payment(other, second.pk, 1, invoice_reference="SYNDN001")
    receiving.set_invoice_and_payment(other, second.pk, 1, invoice_reference="SYN-INV-9")
    with pytest.raises(ClinicError, match="delivery reference"):
        receiving.start(other, supplier=supplier, delivery_date=day, delivery_reference="--")


def test_g03_14_the_read_only_screens_answer_get_only(
    staff: Staff, password: str, frozen_clock: Clock
) -> None:
    everyone = staff("syn-everyone", "purchase.request", "supplier.read", "stock.read",
                     "receipt.create", "receipt.verify", "order.line.update")  # fmt: skip
    supplier = orders.create_supplier(everyone, name="SYN Supplier B")
    client = client_for(everyone, password, frozen_clock)
    for url in ("/purchases/", f"/suppliers/{supplier.pk}/", "/purchases/awaiting-verification/",
                "/purchases/not-supplied/", "/stock/reorder/"):  # fmt: skip
        assert client.get(url).status_code == 200, url
        for method in (client.post, client.put, client.delete):
            assert method(url).status_code == 405, (url, method)
    assert client.post(f"/purchases/attachments/{uuid.uuid4()}/").status_code == 405


def test_x1_nobody_who_prepared_the_request_approves_it(
    staff: Staff, doctor: Authority, supplier: Supplier, paracetamol: Item, password: str,
    frozen_clock: Clock,
) -> None:  # fmt: skip
    """Gate round 2: A opens an empty draft; B (who may approve) adds the lines and asks for
    approval; A names B as approver. B acted on the request, so B is refused and not offered."""
    clerk = staff("syn-clerk", "purchase.request")
    preparer = staff("syn-preparer", "purchase.request", "purchase.approve")
    order = orders.create_order(clerk, supplier=supplier)
    orders.add_line(preparer, order.pk, 1, item=paracetamol, conversion=None, quantity="10")
    order = orders.request_approval(preparer, order.pk, 2)
    with pytest.raises(ClinicError, match="prepared this purchase"):
        _record(clerk, order, preparer)
    html = client_for(clerk, password, frozen_clock).get(
        f"/purchases/requests/{order.pk}/approval/"
    ).content.decode()  # fmt: skip
    offered = set(re.findall(r"<option[^>]*>([^<]+)</option>", html))
    assert "SYN Doctor" in offered and "SYN Preparer" not in offered
    _record(clerk, order, doctor)


def test_x3_a_grant_reviewed_after_the_approval_time_does_not_count_then(
    requester: Authority, doctor: Authority, supplier: Supplier, paracetamol: Item,
    frozen_clock: Clock,
) -> None:  # fmt: skip
    asked = Authority(requester.user, mfa_verified=True, at=frozen_clock.advance(hours=1))
    order = _awaiting(asked, supplier, paracetamol)
    CapabilityGrant.objects.filter(user=doctor.user, capability_id="purchase.approve").update(
        reviewed_at=asked.at + timedelta(minutes=30)
    )
    later = Authority(requester.user, mfa_verified=True, at=frozen_clock.advance(hours=1))
    with pytest.raises(ClinicError, match="could not approve"):
        _record(later, order, doctor, given_at=asked.at)
    _record(later, order, doctor, given_at=asked.at + timedelta(minutes=30))


def test_x4_an_approver_whose_grant_ended_since_is_refused_now(
    requester: Authority, doctor: Authority, supplier: Supplier, paracetamol: Item,
    frozen_clock: Clock,
) -> None:  # fmt: skip
    order = _awaiting(requester, supplier, paracetamol)
    CapabilityGrant.objects.filter(user=doctor.user, capability_id="purchase.approve").update(
        effective_until=requester.at + timedelta(minutes=1)
    )
    later = Authority(requester.user, mfa_verified=True, at=frozen_clock.advance(hours=1))
    with pytest.raises(ClinicError, match="could not approve"):
        _record(later, order, doctor, given_at=requester.at)


def test_x5_an_approval_in_the_same_minute_as_the_request_can_be_entered(
    requester: Authority, doctor: Authority, supplier: Supplier, paracetamol: Item,
    frozen_clock: Clock,
) -> None:  # fmt: skip
    asked = Authority(requester.user, mfa_verified=True, at=frozen_clock.advance(seconds=31))
    order = _awaiting(asked, supplier, paracetamol)
    _record(asked, order, doctor, given_at=asked.at.replace(second=0))  # the form gives minutes


def test_x6_correcting_step_1_applies_the_same_reference_rules(
    staff: Staff, receiver: Authority, supplier: Supplier, frozen_clock: Clock
) -> None:
    other = staff("syn-receiver-2", "receipt.create", "supplier.read")
    day = frozen_clock.now().date()
    first = receiving.start(receiver, supplier=supplier, delivery_date=day,
                            delivery_reference="SYN-DN-001")  # fmt: skip
    receiving.set_invoice_and_payment(receiver, first.pk, 1, invoice_reference="SYN-INV-9")
    second = receiving.start(other, supplier=supplier, delivery_date=day,
                             delivery_reference="SYN-DN-002")  # fmt: skip
    with pytest.raises(ClinicError, match="invoice reference of DC-000001"):
        receiving.update_delivery(other, second.pk, 1, delivery_date=day,
                                  delivery_reference="syn inv 9")  # fmt: skip
    with pytest.raises(ClinicError, match="delivery reference"):
        receiving.update_delivery(other, second.pk, 1, delivery_date=day, delivery_reference="--")
    # Its own invoice reference is allowed.
    receiving.update_delivery(receiver, first.pk, 2, delivery_date=day,
                              delivery_reference="SYN-INV-9")  # fmt: skip
