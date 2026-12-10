"""Synthetic S06 test world: a supplier, posted receipts, supplier control accounts and cash.

Everything is invented (``syn-*`` usernames, ``SYN`` names and references, the synthetic LCU/2
currency). Builds on S07's ``build_cash_world`` (till, bank, cash controls) and S03's receiving
services (a receipt is saved by a receiver and posted by another person).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import Any

import pytest

from clinic.catalogue.models import Item
from clinic.finance import cash, ledger
from clinic.finance.models import Account
from clinic.finance.testing import CashWorld, build_cash_world, make_person
from clinic.identity.models import User
from clinic.identity.permissions import Authority
from clinic.inventory.models import Location
from clinic.operations.kernel import CommandContext
from clinic.operations.models import PostedDocument
from clinic.operations.testing import context_for, lcu, random_tag
from clinic.purchasing import orders, posting, receiving
from clinic.purchasing.models import DeliveryCheck, DeliveryCheckLine, Supplier

FINANCE_CAPABILITIES = [
    "supplier.read",
    "invoice.post",
    "credit.post",
    "money.pay",
    "money.receive",
    "report.finance",
    "audit.read",
    "data.export",
]
STOCK_CAPABILITIES = [
    "stock.read",
    "stock.adjust",
    "stock.reverse",
    "receipt.create",
    "receipt.verify",
    "supplier.read",
    "purchase.request",
    "audit.read",
]
SUPPLIER_CONTROLS = ("supplier_payable", "supplier_advance", "purchases_control", "opening_control")


def _control(authority: Authority, category: str) -> Account:
    existing = Account.objects.filter(category=category, is_active=True, restricted=False).first()
    return existing or ledger.create_account(
        authority, code=f"SYN-{category}"[:32], name=f"SYN {category}", category=category
    )


@dataclass(slots=True)
class SupplierWorld:
    cash: CashWorld
    clerk: User
    reviewer: User
    keeper: User
    receiver: User
    verifier: User
    supplier: Supplier
    other_supplier: Supplier
    item: Item
    pharmacy: Location
    controls: dict[str, Account]
    at: datetime
    deliveries: int = field(default=0)

    def ctx(self, user: User | None = None, at: datetime | None = None) -> CommandContext:
        return context_for(user or self.clerk, at or self.at)

    def authority(self, user: User | None = None, at: datetime | None = None) -> Authority:
        return Authority(user or self.clerk, mfa_verified=True, at=at or self.at)

    def fund(self, minor: int, account: Any = None) -> None:
        """Put actual cash into the till (or ``account``) with a synthetic sales reference."""
        cash.receive_cash(
            self.cash.ctx(),
            key=uuid.uuid4(),
            cash_account_id=(account or self.cash.till).pk,
            amount=lcu(minor),
            reference_source="bill_book",
            reference=f"SYN-BB-{random_tag(8)}",
        )

    def receive(
        self,
        accepted: str = "10",
        rejected: str = "0",
        *,
        supplier: Supplier | None = None,
        lot: str = "SYN-LOT-A",
        expiry: date | None = date(2028, 5, 31),
        delivery_date: date = date(2026, 11, 2),
        reference: str | None = None,
        reason: str = "",
        custody: str = "",
    ) -> DeliveryCheckLine:
        """One delivery of ``self.item`` in base units, saved by the receiver and posted by the
        verifier; returns its (posted) line."""
        self.deliveries += 1
        receiver = self.authority(self.receiver)
        check = receiving.start(
            receiver,
            supplier=supplier or self.supplier,
            delivery_date=delivery_date,
            delivery_reference=reference or f"SYN-DN-{self.deliveries:03d}",
        )
        line = receiving.add_line(receiver, check.pk, check.version, item=self.item,
                                  conversion=None, order_line=None)  # fmt: skip
        check.refresh_from_db()
        offered = str(Decimal(accepted) + Decimal(rejected))
        receiving.set_quantities(
            receiver, check.pk, check.version, line_id=line.pk, offered=offered,
            accepted=accepted, rejected=rejected,
            rejected_reason=reason or ("damaged_on_arrival" if Decimal(rejected) else ""),
        )  # fmt: skip
        check.refresh_from_db()
        receiving.set_batch(
            receiver, check.pk, check.version, line_id=line.pk, lot=lot, expiry_date=expiry,
            expiry_precision="day" if expiry else "unknown",
            rejected_custody=custody or ("returned_with_delivery" if Decimal(rejected) else ""),
        )  # fmt: skip
        check.refresh_from_db()
        check = receiving.submit(receiver, check.pk, check.version)
        posting.verify_and_post(
            context_for(self.verifier, self.at), key=uuid.uuid4(), check_id=check.pk,
            version=check.version,
        )  # fmt: skip
        return DeliveryCheckLine.objects.select_related("check_document").get(pk=line.pk)

    def post_invoice(self, draft: Any, user: User | None = None) -> Any:
        """Post ``draft`` as the reviewer (or ``user``), confirming the variance as it stands.

        A receipt's first invoice always has one: receipts carry no cost, so its price is the
        delivery's first and a second person accepts it (gate round 2, Z1).
        """
        from clinic.finance import suppliers

        draft.refresh_from_db()
        return suppliers.post_invoice(
            self.ctx(user or self.reviewer), key=uuid.uuid4(), invoice_id=draft.pk,
            version=draft.version, variance_seen=suppliers.variance(draft).token,
        )  # fmt: skip

    def check_of(self, line: DeliveryCheckLine) -> DeliveryCheck:
        return DeliveryCheck.objects.get(pk=line.check_document_id)

    def receipt_document(self, line: DeliveryCheckLine) -> PostedDocument:
        """The posted receipt document of ``line``."""
        document = self.check_of(line).posted_document
        if document is None:
            raise RuntimeError("The delivery check is not posted.")
        return document


def build_supplier_world(at: datetime, item: Item, suffix: str = "") -> SupplierWorld:
    tag = suffix or random_tag(6)
    world = build_cash_world(at, tag)
    clerk = make_person(f"syn-clerk-{tag}", FINANCE_CAPABILITIES, at)
    reviewer = make_person(f"syn-checker-{tag}", FINANCE_CAPABILITIES, at)
    keeper = make_person(f"syn-keeper-{tag}", STOCK_CAPABILITIES, at)
    receiver = make_person(f"syn-receiver-{tag}", ["receipt.create", "supplier.read"], at)
    verifier = make_person(f"syn-verifier-{tag}", ["receipt.verify", "supplier.read"], at)
    configure = Authority(world.poster, mfa_verified=True, at=at)
    controls = {category: _control(configure, category) for category in SUPPLIER_CONTROLS}
    buyer = Authority(keeper, mfa_verified=True, at=at)
    supplier = orders.create_supplier(buyer, name=f"SYN Supplier {tag}")
    other = orders.create_supplier(buyer, name=f"SYN Other Supplier {tag}")
    pharmacy = Location.objects.filter(kind="usable", is_active=True).first()
    if pharmacy is None:
        pharmacy = Location.objects.create(code=f"SYN-PH-{tag}", name="SYN Pharmacy", kind="usable")
    return SupplierWorld(
        world, clerk, reviewer, keeper, receiver, verifier, supplier, other, item, pharmacy,
        controls, at,
    )  # fmt: skip


@pytest.fixture
def supplier_world(frozen_clock: Any, paracetamol: Item) -> SupplierWorld:
    return build_supplier_world(frozen_clock.now(), paracetamol)


__all__ = ["SupplierWorld", "build_supplier_world", "lcu", "supplier_world"]
