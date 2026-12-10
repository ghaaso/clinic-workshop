"""Shared S03 test fixtures: synthetic people holding exactly the capabilities a test names, a
synthetic supplier and an ordered request. Import into a test module's conftest."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from clinic.catalogue.models import Item
from clinic.identity import services as identity
from clinic.identity.permissions import Authority
from clinic.identity.testing import Clock
from clinic.inventory.models import Location
from clinic.purchasing import orders, receiving
from clinic.purchasing.models import (
    DeliveryCheck,
    PurchaseOrder,
    PurchaseOrderLine,
    Supplier,
)

Staff = Callable[..., Authority]


@pytest.fixture
def staff(frozen_clock: Clock) -> Staff:
    """``staff("syn-name", "cap", ...)``: an MFA-verified authority for a new synthetic person
    holding exactly those capabilities (console grants, reviewed, as in the S02 harness)."""

    def make(username: str, *capabilities: str) -> Authority:
        user, _ = identity.console_bootstrap(
            username,
            "SYN " + username.removeprefix("syn-").title(),
            list(capabilities),
            reason="synthetic S03 test",
            at=frozen_clock.now(),
        )
        return Authority(user, mfa_verified=True, at=frozen_clock.now())

    return make


@pytest.fixture
def requester(staff: Staff) -> Authority:
    return staff("syn-requester", "purchase.request", "order.line.update", "supplier.read")


@pytest.fixture
def doctor(staff: Staff) -> Authority:
    """The designated authority for purchases (USER-17, REPORTED): holds purchase.approve."""
    return staff("syn-doctor", "purchase.approve", "receipt.verify", "supplier.read")


@pytest.fixture
def supplier(requester: Authority) -> Supplier:
    return orders.create_supplier(requester, name="SYN Supplier A")


def place_order(
    requester: Authority,
    approver: Authority,
    supplier: Supplier,
    lines: list[tuple[Item, object]],
) -> PurchaseOrder:
    """A request with ``lines`` (item, base quantity), approved verbally and marked ordered."""
    order = orders.create_order(requester, supplier=supplier)
    for item, quantity in lines:
        orders.add_line(requester, order.pk, order.version, item=item, conversion=None,
                        quantity=quantity)  # fmt: skip
        order.refresh_from_db()
    order = orders.request_approval(requester, order.pk, order.version)
    assert approver.user is not None
    order = orders.record_verbal_approval(
        requester,
        order.pk,
        order.version,
        approver=approver.user,
        method="verbal_in_person",
        given_at=requester.at,
    )
    return orders.mark_ordered(requester, order.pk, order.version, reference="SYN-CALL-1")


@pytest.fixture
def receiver(staff: Staff) -> Authority:
    """The person who checks deliveries in: receipt.create, not receipt.verify."""
    return staff("syn-receiver", "receipt.create", "supplier.read")


@pytest.fixture
def documents_root(settings: Any, scratch_dir: Path) -> Path:
    """Attachments are written under a fresh scratch directory for the test."""
    settings.CLINIC_DOCUMENTS_ROOT = str(scratch_dir)
    return scratch_dir


@pytest.fixture
def pharmacy() -> Location:
    """The one usable pharmacy location (S01 configures it in Settings)."""
    return Location.objects.create(code="SYN-PH", name="SYN Pharmacy", kind="usable")


@dataclass(frozen=True, slots=True)
class LineSpec:
    """One delivery-check line as the receiver enters it (pack ``None``: base units)."""

    pack: str | None
    offered: str
    accepted: str
    rejected: str
    reason: str = ""
    custody: str = ""
    lot: str = "SYN-LOT-A"
    expiry: date | None = date(2028, 5, 31)
    precision: str = "day"


def saved_check(
    receiver: Authority,
    supplier: Supplier,
    lines: list[tuple[Item, LineSpec]],
    *,
    reference: str = "SYN-DN-1",
    delivery_date: date = date(2026, 11, 2),
    order: PurchaseOrder | None = None,
    order_line: PurchaseOrderLine | None = None,
) -> DeliveryCheck:
    """A delivery check entered step by step and saved for verification (not posted)."""
    check = receiving.start(
        receiver,
        supplier=supplier,
        delivery_date=delivery_date,
        delivery_reference=reference,
        purchase_order=order,
    )
    for item, spec in lines:
        pack = item.conversions.get(unit_label=spec.pack) if spec.pack else None
        line = receiving.add_line(
            receiver, check.pk, check.version, item=item, conversion=pack, order_line=order_line
        )
        check.refresh_from_db()
        receiving.set_quantities(
            receiver, check.pk, check.version, line_id=line.pk, offered=spec.offered,
            accepted=spec.accepted, rejected=spec.rejected, rejected_reason=spec.reason,
        )  # fmt: skip
        check.refresh_from_db()
        receiving.set_batch(
            receiver, check.pk, check.version, line_id=line.pk, lot=spec.lot,
            expiry_date=spec.expiry, expiry_precision=spec.precision,
            rejected_custody=spec.custody,
        )  # fmt: skip
        check.refresh_from_db()
    return receiving.submit(receiver, check.pk, check.version)
