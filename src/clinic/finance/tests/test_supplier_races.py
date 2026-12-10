"""S06 two-connection races with real commits (T13), on the S02 harness.

Each race uses two different document types, because two documents of one type already queue
on their number counter row and would pass without the lock under test (D02-32). Each test
names the lock it proves and, while the second call waits, reads from a third connection which
row it is queued for (the S03 root-gate pattern, G03-02). The lock-removal experiments that
made these tests fail are recorded in docs/tasks/s06-suppliers/evidence/. Timing
(``second_was_blocked``) is evidence from this machine only; the outcomes asserted afterwards
do not depend on it. Nothing here says anything about production load or interleavings not
tried.
"""

from __future__ import annotations

import uuid
from datetime import date
from typing import Any

import pytest

from clinic.catalogue import services as catalogue
from clinic.finance import supplier_money, supplier_returns, suppliers
from clinic.finance.models import (
    Obligation,
    Payment,
    ReturnSettlementLink,
    Settlement,
    SettlementApplication,
    SupplierCredit,
    SupplierInvoice,
    SupplierOpening,
    SupplierRefund,
)
from clinic.finance.supplier_testing import SupplierWorld, build_supplier_world
from clinic.finance.testing import make_person
from clinic.identity.permissions import Authority
from clinic.identity.testing import Clock
from clinic.operations import reversal
from clinic.operations.models import PostedDocument
from clinic.operations.testing import SeenRace, lcu, race_and_see
from clinic.purchasing import returns
from clinic.purchasing.models import DeliveryCheckLine, Supplier, SupplierReturnLine
from clinic.shared.errors import ClinicError, ErrorCode

pytestmark = pytest.mark.serial


@pytest.fixture
def committed_suppliers(committed_db: None, frozen_clock: Clock) -> SupplierWorld:
    at = frozen_clock.now()
    editor = make_person("syn-editor-s06race", ["catalogue.read", "catalogue.edit"], at)
    item = catalogue.create_item(
        Authority(editor, mfa_verified=True, at=at), sku="SYN-0601",
        display_name="SYN Race Tablet", strength_text="500 mg", dosage_form="tablet",
        base_unit="tablet", quantum="1", pack_label="strip", units_per_pack="10",
        effective_from=date(2026, 1, 1),
    )  # fmt: skip
    return build_supplier_world(at, item, "race")


def _code(error: BaseException | None) -> ErrorCode | None:
    return error.code if isinstance(error, ClinicError) else None


def waited_for_supplier(seen: SeenRace) -> bool:
    """The second call queued for the supplier row in a SELECT ... FOR NO KEY UPDATE (its
    waiter holds ExclusiveLock on the tuple, where a FOR UPDATE waiter holds
    AccessExclusiveLock)."""
    table = Supplier._meta.db_table
    return [(w.statement.startswith(f'SELECT "{table}".'), w.table, w.mode)
            for w in seen.waits] == [(True, table, "ExclusiveLock")]  # fmt: skip


def invoice(world: SupplierWorld, line: DeliveryCheckLine, total: int, ref: str) -> Obligation:
    draft = suppliers.start_invoice(
        world.authority(), supplier=world.supplier, reference=ref,
        invoice_date=date(2026, 11, 3), stated_total=lcu(total),
    )  # fmt: skip
    suppliers.add_line(world.authority(), draft.pk, draft.version, amount=lcu(total),
                       receipt_line_id=line.pk, quantity=str(line.accepted_base))  # fmt: skip
    draft.refresh_from_db()
    world.post_invoice(draft)
    obligation = SupplierInvoice.objects.get(pk=draft.pk).obligation
    assert obligation is not None
    return obligation


def standing_credit(world: SupplierWorld, minor: int, reference: str) -> Settlement:
    outcome = supplier_money.post_credit(
        world.ctx(), key=uuid.uuid4(), supplier_id=world.supplier.pk, reference=reference,
        credit_date=date(2026, 11, 3), amount=lcu(minor), basis="return", evidence="SYN note",
    )  # fmt: skip
    return SupplierCredit.objects.get(document_id=outcome.document_id).settlement


def test_a_payment_and_a_credit_application_cannot_together_exceed_the_invoice(
    committed_suppliers: SupplierWorld,
) -> None:
    """Lock proved: the invoice's obligation row, FOR UPDATE in ``ledger.lock_allocation_plan``
    (and again in ``ledger.allocate``). The payment and the credit application share no
    account, settlement or counter row: the payment locks the till and payable control
    accounts and its own settlement; the application locks only the credit's settlement and
    the obligation. Each alone fits the 600 due; together (500 + 200) they do not."""
    world = committed_suppliers
    world.fund(5_000)
    owed = invoice(world, world.receive("10"), 600, "SYN-INV-R1")
    credit = standing_credit(world, 200, "SYN-CN-R1")

    def pay() -> Any:
        return supplier_money.pay_supplier(
            world.ctx(), key=uuid.uuid4(), supplier_id=world.supplier.pk,
            cash_account_id=world.cash.till.pk, amount=lcu(500), allocations=[(owed.pk, lcu(500))],
        )  # fmt: skip

    def apply() -> Any:
        return supplier_money.apply_unapplied(
            world.ctx(world.reviewer), key=uuid.uuid4(), settlement_id=credit.pk,
            allocations=[(owed.pk, lcu(200))],
        )  # fmt: skip

    seen = race_and_see(pay, apply)
    race = seen.race
    assert race.first.error is None, race.first.error
    assert _code(race.second.error) is ErrorCode.ALLOCATION_EXCEEDS_DUE, race.second.error
    assert supplier_money.remaining_due(Obligation.objects.get(pk=owed.pk)) == 100
    assert not SettlementApplication.objects.exists()
    assert race.second_was_blocked
    assert seen.waited_for_update_of(Obligation._meta.db_table), seen.waits


def test_one_credit_applied_and_refunded_at_once_is_used_once(
    committed_suppliers: SupplierWorld,
) -> None:
    """Lock proved: the credit's settlement row, FOR UPDATE in ``ledger.lock_allocation_plan``.
    The application touches no account (a credit application has no journal); the refund locks
    the supplier row (FOR NO KEY UPDATE, which the application's insert referencing the
    supplier does not conflict with) and the till and payable accounts. They meet only on the
    settlement. Each alone fits the 300 unapplied; together (200 + 200) they do not."""
    world = committed_suppliers
    owed = invoice(world, world.receive("10"), 1_000, "SYN-INV-R2")
    credit = standing_credit(world, 300, "SYN-CN-R2")

    def apply() -> Any:
        return supplier_money.apply_unapplied(
            world.ctx(), key=uuid.uuid4(), settlement_id=credit.pk,
            allocations=[(owed.pk, lcu(200))],
        )  # fmt: skip

    def refund() -> Any:
        return supplier_money.receive_refund(
            world.ctx(world.reviewer), key=uuid.uuid4(), settlement_id=credit.pk,
            cash_account_id=world.cash.till.pk, amount=lcu(200), evidence="SYN slip",
        )  # fmt: skip

    seen = race_and_see(apply, refund)
    race = seen.race
    assert race.first.error is None, race.first.error
    assert _code(race.second.error) is ErrorCode.ALLOCATION_EXCEEDS_DUE, race.second.error
    assert supplier_money.unapplied(Settlement.objects.get(pk=credit.pk)) == 100
    assert not SupplierRefund.objects.exists()
    assert race.second_was_blocked
    assert seen.waited_for_update_of(Settlement._meta.db_table), seen.waits


def test_one_returned_line_linked_twice_at_once_is_settled_once(
    committed_suppliers: SupplierWorld,
) -> None:
    """Lock proved: the supplier row, FOR NO KEY UPDATE in ``post_credit`` and in
    ``supplier_returns.link_settlement`` before the pending quantity is measured. A credit that
    links the returned line as it posts (SCR) races a link of another credit (RSL). Each alone
    fits the 2 pending; together (2 + 2) they do not. The delivery is invoiced at 50 a unit, so
    each credit of 100 covers the 2 units it is linked to (G06-02)."""
    world = committed_suppliers
    line = world.receive("10", delivery_date=date(2026, 10, 1))
    invoice(world, line, 500, "SYN-INV-R3")
    layer = suppliers.receipt_layer(line)
    assert layer is not None
    sent = returns.dispatch_return(
        world.ctx(world.keeper), key=uuid.uuid4(), supplier_id=world.supplier.pk,
        dispatch_date=date(2026, 11, 3), reference="SYN-RN-R3", reason="expired",
        lines=[returns.ReturnLineInput(layer.pk, "2", "SYN agreed by phone")],
    )  # fmt: skip
    returned = SupplierReturnLine.objects.get(supplier_return__document_id=sent.document_id)
    earlier = SupplierCredit.objects.get(settlement=standing_credit(world, 100, "SYN-CN-R3"))

    def credit_and_link() -> Any:
        return supplier_money.post_credit(
            world.ctx(), key=uuid.uuid4(), supplier_id=world.supplier.pk,
            reference="SYN-CN-R4", credit_date=date(2026, 11, 3), amount=lcu(100),
            basis="return", evidence="SYN note", return_links=[(returned.pk, "2")],
        )  # fmt: skip

    def link() -> Any:
        return supplier_returns.link_settlement(
            world.ctx(world.reviewer), key=uuid.uuid4(), return_line_id=returned.pk,
            kind="credit", quantity="2", credit_id=earlier.pk, amount=lcu(100),
        )  # fmt: skip

    seen = race_and_see(credit_and_link, link)
    race = seen.race
    assert race.first.error is None, race.first.error
    assert _code(race.second.error) is ErrorCode.INVALID_VALUE, race.second.error
    assert ReturnSettlementLink.objects.count() == 1
    assert supplier_returns.pending_quantity(returned) == 0
    assert race.second_was_blocked
    assert waited_for_supplier(seen), seen.waits


def test_a_link_and_the_reversal_of_its_credit_never_both_commit(
    committed_suppliers: SupplierWorld,
) -> None:
    """Lock proved: the credit's posted document, FOR UPDATE in the generic reversal and FOR
    SHARE in ``supplier_returns.add_link`` (and in the link trigger) before the credit is checked
    as standing (review R1). The reversal holds; the link waits on the document, then finds the
    credit reversed. Without the share lock the link committed on a reversed credit."""
    world = committed_suppliers
    line = world.receive("10", delivery_date=date(2026, 10, 1))
    invoice(world, line, 500, "SYN-INV-R5")
    layer = suppliers.receipt_layer(line)
    assert layer is not None
    sent = returns.dispatch_return(
        world.ctx(world.keeper), key=uuid.uuid4(), supplier_id=world.supplier.pk,
        dispatch_date=date(2026, 11, 3), reference="SYN-RN-R5", reason="expired",
        lines=[returns.ReturnLineInput(layer.pk, "2", "SYN agreed by phone")],
    )  # fmt: skip
    returned = SupplierReturnLine.objects.get(supplier_return__document_id=sent.document_id)
    settlement = standing_credit(world, 100, "SYN-CN-R5")
    credit = SupplierCredit.objects.get(settlement=settlement)

    def reverse() -> Any:
        return reversal.reverse_document(
            world.ctx(), key=uuid.uuid4(), document_id=credit.document_id,
            reason="SYN entered twice",
        )  # fmt: skip

    def link() -> Any:
        return supplier_returns.link_settlement(
            world.ctx(world.reviewer), key=uuid.uuid4(), return_line_id=returned.pk,
            kind="credit", quantity="2", credit_id=credit.pk, amount=lcu(100),
        )  # fmt: skip

    seen = race_and_see(reverse, link)
    race = seen.race
    assert race.first.error is None, race.first.error
    assert _code(race.second.error) is ErrorCode.INVALID_VALUE, race.second.error
    assert not ReturnSettlementLink.objects.exists()
    assert supplier_returns.pending_quantity(returned) == 2
    assert race.second_was_blocked
    assert [w.table for w in seen.waits] == [PostedDocument._meta.db_table], seen.waits


@pytest.mark.parametrize("opening_first", [True, False], ids=["opening first", "payment first"])
def test_an_opening_and_a_payment_inside_its_cutoff_never_both_commit(
    committed_suppliers: SupplierWorld, opening_first: bool
) -> None:
    """Gate G06-01. Lock proved: the supplier row, FOR NO KEY UPDATE in ``post_opening`` and in
    ``pay_supplier`` before either looks for the other (and again in their triggers). An
    aggregate payable at 31 October and a payment dated 30 October would count that payment
    twice; whichever holds the supplier row first commits, and the other then finds it."""
    world = committed_suppliers
    world.fund(1_000)
    draft = supplier_money.start_opening(
        world.authority(), supplier=world.supplier, kind="payable", basis="aggregate",
        cutoff_date=date(2026, 10, 31), amount=lcu(500), evidence="SYN statement",
    )  # fmt: skip

    def post_opening() -> Any:
        return supplier_money.post_opening(
            world.ctx(world.reviewer), key=uuid.uuid4(), opening_id=draft.pk,
            version=draft.version,
        )  # fmt: skip

    def pay() -> Any:
        return supplier_money.pay_supplier(
            world.ctx(), key=uuid.uuid4(), supplier_id=world.supplier.pk,
            cash_account_id=world.cash.till.pk, amount=lcu(100), advance=True,
            paid_date=date(2026, 10, 30),
        )  # fmt: skip

    seen = race_and_see(post_opening, pay) if opening_first else race_and_see(pay, post_opening)
    race = seen.race
    assert race.first.error is None, race.first.error
    assert _code(race.second.error) is ErrorCode.INVALID_VALUE, race.second.error
    posted = SupplierOpening.objects.filter(pk=draft.pk, status="posted").exists()
    paid = Payment.objects.filter(purpose="supplier").exists()
    assert (posted, paid) == (opening_first, not opening_first)
    assert race.second_was_blocked
    assert waited_for_supplier(seen), seen.waits
