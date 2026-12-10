"""Suppliers, requests, verbal-approval evidence and order-line dispositions (S03; T21, Q-17).

Expected values are written out by hand (base units: tablets; a strip is 10, a box 100).
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest
from django.db import IntegrityError, ProgrammingError, connection, transaction

from clinic.catalogue.models import Item, UnitConversion
from clinic.identity.permissions import Authority
from clinic.purchasing import orders
from clinic.purchasing.models import (
    OrderEvent,
    PurchaseOrder,
    PurchaseOrderLine,
    ReturnPolicyVersion,
    Supplier,
)
from clinic.purchasing.testing import Staff, place_order
from clinic.shared.errors import ClinicError, ErrorCode, WarningCode

pytestmark = pytest.mark.django_db


def strip(item: Item) -> UnitConversion:
    return item.conversions.get(unit_label="strip")


def test_a_line_is_converted_exactly_and_no_pack_size_is_forced(
    requester: Authority, supplier: Supplier, paracetamol: Item
) -> None:
    order = orders.create_order(requester, supplier=supplier)
    line, warnings = orders.add_line(
        requester, order.pk, 1, item=paracetamol, conversion=strip(paracetamol), quantity="7"
    )
    assert (line.entered_quantity, line.unit_label, line.ordered_base) == (
        Decimal("7"),
        "strip",
        Decimal("70"),
    )
    assert warnings == []
    loose, _ = orders.add_line(
        requester, order.pk, 2, item=paracetamol, conversion=None, quantity="13"
    )
    assert (loose.unit_label, loose.ordered_base) == ("tablet", Decimal("13"))
    with pytest.raises(ClinicError) as half:
        orders.add_line(requester, order.pk, 3, item=paracetamol, conversion=None, quantity="0.5")
    assert half.value.code is ErrorCode.UNIT_PRECISION


def test_a_stale_version_is_refused_and_nothing_changes(
    requester: Authority, supplier: Supplier, paracetamol: Item
) -> None:
    order = orders.create_order(requester, supplier=supplier)
    orders.add_line(requester, order.pk, 1, item=paracetamol, conversion=None, quantity="10")
    with pytest.raises(ClinicError) as stale:
        orders.add_line(requester, order.pk, 1, item=paracetamol, conversion=None, quantity="10")
    assert stale.value.code is ErrorCode.VERSION_CONFLICT
    assert order.lines.count() == 1


def test_verbal_approval_is_recorded_as_evidence_from_the_authority(
    requester: Authority, doctor: Authority, staff: Staff, supplier: Supplier, paracetamol: Item
) -> None:
    order = orders.create_order(requester, supplier=supplier)
    orders.add_line(requester, order.pk, 1, item=paracetamol, conversion=None, quantity="10")
    order = orders.request_approval(requester, order.pk, 2)
    assert order.status == "approval_requested"
    colleague = staff("syn-colleague", "purchase.request")
    assert colleague.user is not None and doctor.user is not None
    with pytest.raises(ClinicError) as not_authority:
        orders.record_verbal_approval(
            requester,
            order.pk,
            order.version,
            approver=colleague.user,
            method="verbal_phone",
            given_at=requester.at,
        )
    assert "could not approve" in not_authority.value.message
    approved = orders.record_verbal_approval(
        requester,
        order.pk,
        order.version,
        approver=doctor.user,
        method="verbal_phone",
        given_at=requester.at,
        note="SYN said yes on the phone",
    )
    assert approved.status == "approved"
    assert approved.approved_by == doctor.user
    assert approved.approval_recorded_by == requester.user
    assert approved.approval_method == "verbal_phone"
    actions = list(OrderEvent.objects.filter(order=order).values_list("action", flat=True))
    assert actions == [
        "order.create",
        "line.add",
        "order.approval_requested",
        "order.approval_recorded",
    ]


def test_an_unanswered_request_stays_open_and_cannot_be_ordered(
    requester: Authority, supplier: Supplier, paracetamol: Item
) -> None:
    order = orders.create_order(requester, supplier=supplier)
    orders.add_line(requester, order.pk, 1, item=paracetamol, conversion=None, quantity="10")
    order = orders.request_approval(requester, order.pk, 2)
    with pytest.raises(ClinicError):
        orders.mark_ordered(requester, order.pk, order.version)
    order.refresh_from_db()
    assert order.status == "approval_requested", "no answer is not a rejection"


def test_the_database_refuses_an_approved_order_without_its_evidence(
    requester: Authority, supplier: Supplier
) -> None:
    order = orders.create_order(requester, supplier=supplier)
    with pytest.raises(IntegrityError), transaction.atomic():
        type(order).objects.filter(pk=order.pk).update(status="approved")


def test_t21_not_supplied_twice_then_carried_and_a_new_order_warns(
    requester: Authority, doctor: Authority, supplier: Supplier, paracetamol: Item
) -> None:
    first = place_order(requester, doctor, supplier, [(paracetamol, "200")])
    line = first.lines.get()
    line, warnings = orders.set_disposition(
        requester, line.pk, line.version, disposition="not_supplied", note="SYN none delivered"
    )
    assert line.disposition == "not_supplied"
    assert warnings == []
    assert orders.open_lines(item=paracetamol) == [(line, Decimal("200"))]

    # A second request for the same item: a warning beside the added line, never an error.
    second = orders.create_order(requester, supplier=supplier)
    added, warnings = orders.add_line(
        requester, second.pk, 1, item=paracetamol, conversion=None, quantity="50"
    )
    assert [w.code for w in warnings] == [WarningCode.OPEN_ORDER_LINE]
    assert warnings[0].lines == (line,)
    assert first.number in warnings[0].message
    orders.remove_line(requester, second.pk, 2, line_id=added.pk)

    # Carry the open quantity forward: one more request, the old line closes.
    second.refresh_from_db()
    line, _ = orders.set_disposition(
        requester,
        line.pk,
        line.version,
        disposition="carry_forward",
        note="SYN ask again",
        target_order=second,
    )
    assert (line.disposition, line.carried_base) == ("carried_forward", Decimal("200"))
    carried = second.lines.get()
    assert (carried.ordered_base, carried.times_requested, carried.carried_from) == (
        Decimal("200"),
        2,
        line,
    )
    second.refresh_from_db()
    second = place_order_from(requester, doctor, second)
    carried.refresh_from_db()
    carried, _ = orders.set_disposition(
        requester, carried.pk, carried.version, disposition="not_supplied"
    )
    assert carried.times_requested == 2
    assert orders.open_lines(item=paracetamol) == [(carried, Decimal("200"))]
    # Cancel closes it; nothing is open, and nothing was received or stocked by any of this.
    carried, _ = orders.set_disposition(
        requester, carried.pk, carried.version, disposition="cancel", note="SYN stop"
    )
    assert (carried.disposition, carried.cancelled_base) == ("cancelled", Decimal("200"))
    assert orders.open_lines(item=paracetamol) == []
    with connection.cursor() as cursor:
        cursor.execute("SELECT count(*) FROM clinic_inventory_stockmovement")
        assert cursor.fetchone()[0] == 0


def place_order_from(
    requester: Authority, approver: Authority, order: PurchaseOrder
) -> PurchaseOrder:
    order = orders.request_approval(requester, order.pk, order.version)
    assert approver.user is not None
    order = orders.record_verbal_approval(
        requester,
        order.pk,
        order.version,
        approver=approver.user,
        method="written_message",
        given_at=requester.at,
    )
    return orders.mark_ordered(requester, order.pk, order.version)


def test_dispositions_need_the_capability_and_an_order_sent_to_the_supplier(
    requester: Authority, doctor: Authority, staff: Staff, supplier: Supplier, paracetamol: Item
) -> None:
    draft = orders.create_order(requester, supplier=supplier)
    line, _ = orders.add_line(
        requester, draft.pk, 1, item=paracetamol, conversion=None, quantity="10"
    )
    with pytest.raises(ClinicError, match="sent to the supplier"):
        orders.set_disposition(requester, line.pk, line.version, disposition="not_supplied")
    reader = staff("syn-reader", "supplier.read", "purchase.request")
    ordered = place_order(requester, doctor, supplier, [(paracetamol, "10")])
    sent = ordered.lines.get()
    with pytest.raises(ClinicError) as refused:
        orders.set_disposition(reader, sent.pk, sent.version, disposition="cancel")
    assert refused.value.code is ErrorCode.FORBIDDEN
    assert PurchaseOrderLine.objects.get(pk=sent.pk).disposition == "open"


def test_supplier_days_are_information_only_and_policy_is_unknown_by_default(
    requester: Authority, staff: Staff, supplier: Supplier
) -> None:
    supplier = orders.update_supplier_schedule(
        requester,
        supplier.pk,
        supplier.version,
        usual_order_days="SYN Mondays",
        usual_delivery_days="SYN two days later",
        order_channel="SYN phone",
    )
    assert supplier.usual_order_days == "SYN Mondays"
    assert orders.current_policy(supplier, date(2026, 11, 3)) is None, "no universal period"
    configurer = staff("syn-configurer", "clinic.configure")
    with pytest.raises(ClinicError):
        orders.record_return_policy(
            configurer, supplier, status="confirmed", effective_from=date(2026, 1, 1)
        )
    policy = orders.record_return_policy(
        configurer,
        supplier,
        status="confirmed",
        duration_days=90,
        evidence="SYN letter from the supplier",
        effective_from=date(2026, 1, 1),
    )
    assert orders.current_policy(supplier, date(2026, 11, 3)) == policy
    with pytest.raises(ProgrammingError, match="permission denied"), transaction.atomic():
        ReturnPolicyVersion.objects.filter(pk=policy.pk).update(duration_days=30)
    with pytest.raises(ProgrammingError, match="permission denied"), transaction.atomic():
        OrderEvent.objects.all().delete()
