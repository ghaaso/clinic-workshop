"""S06 supplier credits and opening balances (T08, T09, T14).

Expected values are worked by hand from the synthetic inputs. Every supplier, reference and
amount is synthetic (LCU/2).
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import date
from typing import Any

import pytest
from django.db import DatabaseError, IntegrityError, transaction

from clinic.finance import ledger, supplier_money, suppliers
from clinic.finance.models import (
    JournalLine,
    Obligation,
    Payment,
    Settlement,
    SupplierCredit,
    SupplierInvoice,
    SupplierOpening,
)
from clinic.finance.supplier_testing import SupplierWorld
from clinic.identity.models import User
from clinic.inventory.models import StockMovement
from clinic.operations import reversal
from clinic.operations.kernel import Outcome
from clinic.operations.testing import lcu
from clinic.shared.errors import ClinicError, ErrorCode

pytestmark = pytest.mark.django_db

CUTOFF = date(2026, 10, 31)


def invoice(world: SupplierWorld, total: int, reference: str = "SYN-INV-1") -> Obligation:
    """A posted invoice of ``total`` for a fresh receipt of 10 units."""
    line = world.receive("10")
    draft = suppliers.start_invoice(
        world.authority(), supplier=world.supplier, reference=reference,
        invoice_date=date(2026, 11, 3), stated_total=lcu(total),
    )  # fmt: skip
    suppliers.add_line(world.authority(), draft.pk, draft.version, amount=lcu(total),
                       receipt_line_id=line.pk, quantity="10")  # fmt: skip
    draft.refresh_from_db()
    world.post_invoice(draft)
    obligation = SupplierInvoice.objects.get(pk=draft.pk).obligation
    assert obligation is not None
    return obligation


def credit(
    world: SupplierWorld,
    amount: int,
    *,
    reference: str = "SYN-CN-1",
    allocations: Any = (),
    by: User | None = None,
    **extra: Any,
) -> Outcome:
    return supplier_money.post_credit(
        world.ctx(by), key=uuid.uuid4(), supplier_id=world.supplier.pk, reference=reference,
        credit_date=date(2026, 11, 3), amount=lcu(amount), basis="price",
        evidence="SYN credit note seen", allocations=allocations, **extra,
    )  # fmt: skip


def balance(world: SupplierWorld, category: str) -> int:
    """Credit minus debit on the supplier's lines of a control account."""
    rows = JournalLine.objects.filter(
        account=world.controls[category], counterparty_id=world.supplier.pk
    )
    return sum(r.credit_minor - r.debit_minor for r in rows)


def opening(world: SupplierWorld, kind: str, amount: int, **fields: Any) -> SupplierOpening:
    fields.setdefault("basis", "aggregate")
    fields.setdefault("cutoff_date", CUTOFF)
    return supplier_money.start_opening(
        world.authority(), supplier=world.supplier, kind=kind, amount=lcu(amount),
        evidence="SYN statement at cutoff (PROPOSED)", **fields,
    )  # fmt: skip


def post_opening(world: SupplierWorld, draft: SupplierOpening, by: User | None = None) -> Outcome:
    draft.refresh_from_db()
    return supplier_money.post_opening(
        world.ctx(by or world.reviewer), key=uuid.uuid4(), opening_id=draft.pk,
        version=draft.version,
    )  # fmt: skip


# --- credits ----------------------------------------------------------------------------------


def test_a_recognized_credit_settles_an_invoice_without_stock_or_cash(
    supplier_world: SupplierWorld,
) -> None:
    world = supplier_world
    owed = invoice(world, 1_000)
    movements = StockMovement.objects.count()
    outcome = credit(world, 100, allocations=[(owed.pk, lcu(100))]).to_wire()
    assert outcome["credit"].startswith("SCR-")
    assert (outcome["applied_minor"], outcome["unapplied_minor"]) == ("100", "0")
    assert supplier_money.remaining_due(owed) == 900
    assert balance(world, "supplier_payable") == 900
    assert balance(world, "purchases_control") == -900
    assert StockMovement.objects.count() == movements
    assert not Payment.objects.exists()


def test_an_unapplied_credit_stays_visible_and_reconciles_the_payable(
    supplier_world: SupplierWorld,
) -> None:
    world = supplier_world
    owed = invoice(world, 1_000)
    credit(world, 250, allocations=[(owed.pk, lcu(100))])
    settlement = Settlement.objects.get(kind="supplier_credit")
    free = settlement.amount_minor - ledger.allocated_from(settlement)
    assert (supplier_money.remaining_due(owed), free) == (900, 150)
    # payable = remaining due - unapplied credits = 900 - 150
    assert balance(world, "supplier_payable") == 750


def test_a_credit_cannot_settle_more_than_is_due(supplier_world: SupplierWorld) -> None:
    world = supplier_world
    owed = invoice(world, 1_000)
    with pytest.raises(ClinicError) as refused:
        credit(world, 1_200, allocations=[(owed.pk, lcu(1_200))])
    assert refused.value.code is ErrorCode.ALLOCATION_EXCEEDS_DUE
    assert not SupplierCredit.objects.exists()
    assert balance(world, "supplier_payable") == 1_000


def test_a_credit_is_applied_only_to_its_own_suppliers_obligations(
    supplier_world: SupplierWorld,
) -> None:
    world = supplier_world
    owed = invoice(world, 1_000)
    with pytest.raises(ClinicError) as refused:
        supplier_money.post_credit(
            world.ctx(), key=uuid.uuid4(), supplier_id=world.other_supplier.pk,
            reference="SYN-CN-X", credit_date=date(2026, 11, 3), amount=lcu(100),
            basis="price", evidence="SYN", allocations=[(owed.pk, lcu(100))],
        )  # fmt: skip
    assert "allocations" in refused.value.field_errors
    assert not SupplierCredit.objects.exists()


def test_a_credit_reference_is_recorded_once_while_it_stands(
    supplier_world: SupplierWorld,
) -> None:
    world = supplier_world
    invoice(world, 1_000)
    first = credit(world, 100, reference="SYN-CN/7").to_wire()
    with pytest.raises(ClinicError) as refused:
        credit(world, 100, reference="syn cn 7")
    assert "reference" in refused.value.field_errors
    document = SupplierCredit.objects.get().document
    assert document.number == first["credit"]
    reversal.reverse_document(world.ctx(), key=uuid.uuid4(), document_id=document.pk,
                              reason="SYN entered twice")  # fmt: skip
    credit(world, 100, reference="SYN-CN-7")
    assert SupplierCredit.objects.count() == 2


def test_reversing_a_credit_releases_its_allocation(supplier_world: SupplierWorld) -> None:
    world = supplier_world
    owed = invoice(world, 1_000)
    credit(world, 100, allocations=[(owed.pk, lcu(100))])
    document = SupplierCredit.objects.get().document
    reversal.reverse_document(world.ctx(), key=uuid.uuid4(), document_id=document.pk,
                              reason="SYN wrong supplier")  # fmt: skip
    assert supplier_money.remaining_due(owed) == 1_000
    assert balance(world, "supplier_payable") == 1_000
    assert balance(world, "purchases_control") == -1_000


def test_posting_a_credit_needs_credit_post(supplier_world: SupplierWorld) -> None:
    world = supplier_world
    invoice(world, 1_000)
    with pytest.raises(ClinicError) as refused:
        credit(world, 100, by=world.keeper)
    assert refused.value.code is ErrorCode.FORBIDDEN
    assert not SupplierCredit.objects.exists()


def test_a_credit_row_is_append_only_for_the_runtime_role(supplier_world: SupplierWorld) -> None:
    world = supplier_world
    invoice(world, 1_000)
    credit(world, 100)
    for change in (
        lambda: SupplierCredit.objects.update(amount_minor=1),
        lambda: SupplierCredit.objects.all().delete(),
    ):
        with (
            pytest.raises(DatabaseError, match=r"permission denied|append-only"),
            transaction.atomic(),
        ):
            change()
    assert SupplierCredit.objects.get().amount_minor == 100


# --- openings ---------------------------------------------------------------------------------


def test_an_opening_payable_is_owed_without_purchases_again(
    supplier_world: SupplierWorld,
) -> None:
    world = supplier_world
    draft = opening(world, "payable", 5_000, due_date=date(2026, 11, 30))
    outcome = post_opening(world, draft).to_wire()
    assert outcome["evidence_status"] == "PROPOSED"
    draft.refresh_from_db()
    obligation = draft.obligation
    assert obligation is not None
    assert (obligation.kind, obligation.amount_minor) == ("opening", 5_000)
    assert balance(world, "supplier_payable") == 5_000
    assert balance(world, "opening_control") == -5_000
    assert balance(world, "purchases_control") == 0
    assert draft.reviewed_by == world.reviewer


def test_an_opening_is_posted_by_a_second_person(supplier_world: SupplierWorld) -> None:
    world = supplier_world
    draft = opening(world, "payable", 5_000)
    with pytest.raises(ClinicError) as refused:
        post_opening(world, draft, by=world.clerk)
    assert refused.value.code is ErrorCode.FORBIDDEN
    draft.refresh_from_db()
    assert draft.status == "draft"


def test_opening_advance_and_credit_are_settlements(supplier_world: SupplierWorld) -> None:
    world = supplier_world
    post_opening(world, opening(world, "advance", 300))
    post_opening(world, opening(world, "credit", 200))
    kinds = sorted(Settlement.objects.values_list("kind", "amount_minor"))
    assert kinds == [("opening", 200), ("opening", 300)]
    assert balance(world, "supplier_advance") == -300
    assert balance(world, "supplier_payable") == -200
    assert balance(world, "opening_control") == 500


def test_aggregate_and_detailed_openings_never_overlap(supplier_world: SupplierWorld) -> None:
    world = supplier_world
    post_opening(world, opening(world, "payable", 5_000))
    with pytest.raises(ClinicError) as detailed:
        post_opening(world, opening(world, "payable", 1_000, basis="detailed",
                                    reference="SYN-OLD-1"))  # fmt: skip
    assert "basis" in detailed.value.field_errors
    with pytest.raises(ClinicError) as second:
        post_opening(world, opening(world, "payable", 1_000))
    assert "basis" in second.value.field_errors
    with pytest.raises(ClinicError) as cutoff:
        post_opening(world, opening(world, "advance", 100, cutoff_date=date(2026, 10, 1)))
    assert "cutoff_date" in cutoff.value.field_errors
    assert Obligation.objects.filter(kind="opening").count() == 1


def test_detailed_open_items_are_not_carried_in_twice(supplier_world: SupplierWorld) -> None:
    world = supplier_world
    post_opening(world, opening(world, "payable", 1_000, basis="detailed",
                                reference="SYN-OLD-1"))  # fmt: skip
    post_opening(world, opening(world, "payable", 2_000, basis="detailed",
                                reference="SYN-OLD-2"))  # fmt: skip
    with pytest.raises(ClinicError) as again:
        post_opening(world, opening(world, "payable", 1_000, basis="detailed",
                                    reference="syn old 1"))  # fmt: skip
    assert "reference" in again.value.field_errors
    assert balance(world, "supplier_payable") == 3_000


def test_an_opening_item_and_an_invoice_never_share_a_reference(
    supplier_world: SupplierWorld,
) -> None:
    world = supplier_world
    invoice(world, 1_000, reference="SYN-INV-9")
    with pytest.raises(ClinicError) as opening_refused:
        post_opening(world, opening(world, "payable", 1_000, basis="detailed",
                                    reference="SYN-INV-9"))  # fmt: skip
    assert "reference" in opening_refused.value.field_errors
    post_opening(world, opening(world, "payable", 700, basis="detailed",
                                reference="SYN-OLD-5"))  # fmt: skip
    line = world.receive("10")
    draft = suppliers.start_invoice(
        world.authority(), supplier=world.supplier, reference="SYN-OLD-5",
        invoice_date=date(2026, 11, 3), stated_total=lcu(700),
    )  # fmt: skip
    suppliers.add_line(world.authority(), draft.pk, draft.version, amount=lcu(700),
                       receipt_line_id=line.pk, quantity="10")  # fmt: skip
    draft.refresh_from_db()
    with pytest.raises(ClinicError) as invoice_refused:
        world.post_invoice(draft)
    assert "reference" in invoice_refused.value.field_errors


def test_a_posted_opening_never_changes(supplier_world: SupplierWorld) -> None:
    world = supplier_world
    draft = opening(world, "payable", 5_000)
    post_opening(world, draft)
    with transaction.atomic(), pytest.raises(IntegrityError, match="does not change"):
        SupplierOpening.objects.filter(pk=draft.pk).update(amount_minor=1)
    with transaction.atomic(), pytest.raises(IntegrityError, match="never deleted"):
        SupplierOpening.objects.filter(pk=draft.pk).delete()


def test_the_database_refuses_overlapping_openings(
    supplier_world: SupplierWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With the service's overlap check removed, the posting trigger still refuses a second
    aggregate payable, and nothing of it is posted."""
    world = supplier_world
    post_opening(world, opening(world, "payable", 5_000))
    monkeypatch.setattr(supplier_money, "_refuse_overlap", lambda opening: None)
    second = opening(world, "payable", 1_000)
    with pytest.raises(IntegrityError, match="overlap"):
        post_opening(world, second)
    assert Obligation.objects.filter(kind="opening").count() == 1
    assert balance(world, "supplier_payable") == 5_000


def test_the_database_refuses_an_invoice_under_an_opening_items_reference(
    supplier_world: SupplierWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review R4: with the service's reference check removed, the invoice posting trigger
    still refuses a reference owed as a detailed opening item, and the opening trigger refuses
    the reverse."""
    world = supplier_world
    post_opening(world, opening(world, "payable", 700, basis="detailed", reference="SYN-OLD-7"))
    monkeypatch.setattr(suppliers, "posted_reference", lambda *args, **kwargs: None)
    with pytest.raises(IntegrityError, match="already posted"):
        invoice(world, 700, reference="SYN-OLD-7")
    invoice(world, 900, reference="SYN-INV-77")
    monkeypatch.setattr(supplier_money, "posted_reference", lambda *args, **kwargs: None)
    with pytest.raises(IntegrityError, match="already posted"):
        post_opening(world, opening(world, "payable", 900, basis="detailed",
                                    reference="SYN-INV-77"))  # fmt: skip
    assert balance(world, "supplier_payable") == 1_600


def _early_invoice(world: SupplierWorld, dated: date) -> SupplierInvoice:
    """A draft for a fresh receipt of 10, dated ``dated`` (on or before the cutoff)."""
    draft = suppliers.start_invoice(
        world.authority(), supplier=world.supplier, reference="SYN-INV-EARLY",
        invoice_date=dated, stated_total=lcu(1_000),
    )  # fmt: skip
    suppliers.add_line(world.authority(), draft.pk, draft.version, amount=lcu(1_000),
                       receipt_line_id=world.receive("10").pk, quantity="10")  # fmt: skip
    draft.refresh_from_db()
    return draft


def _pay(world: SupplierWorld, minor: int, paid: date | None = None) -> Outcome:
    return supplier_money.pay_supplier(
        world.ctx(), key=uuid.uuid4(), supplier_id=world.supplier.pk,
        cash_account_id=world.cash.till.pk, amount=lcu(minor), advance=True, paid_date=paid,
    )  # fmt: skip


def _refund(world: SupplierWorld, paid: Outcome, received: date | None = None) -> Outcome:
    return supplier_money.receive_refund(
        world.ctx(), key=uuid.uuid4(),
        settlement_id=supplier_money.settlement_of(paid.document_id).pk,
        cash_account_id=world.cash.till.pk, amount=lcu(50), evidence="SYN slip",
        received_date=received,
    )  # fmt: skip


def _early_credit(world: SupplierWorld) -> Outcome:
    return supplier_money.post_credit(
        world.ctx(), key=uuid.uuid4(), supplier_id=world.supplier.pk, reference="SYN-CN-EARLY",
        credit_date=CUTOFF, amount=lcu(100), basis="price", evidence="SYN note",
    )  # fmt: skip


def test_nothing_dated_by_a_standing_openings_cutoff_is_posted_after_it(
    supplier_world: SupplierWorld,
) -> None:
    """Gate G06-01, later direction: after an aggregate payable at 31 October, an invoice dated
    15 October, and a credit, payment or refund dated 31 October, would each count twice: all
    are refused. Dated after the cutoff, they post."""
    world = supplier_world
    world.fund(5_000)
    post_opening(world, opening(world, "payable", 5_000))
    early = _early_invoice(world, date(2026, 10, 15))
    attempts: tuple[tuple[Callable[[], object], str], ...] = (
        (lambda: suppliers.post_invoice(world.ctx(), key=uuid.uuid4(), invoice_id=early.pk,
                                        version=early.version), "invoice_date"),
        (lambda: _early_credit(world), "credit_date"),
        (lambda: _pay(world, 100, CUTOFF), "paid_date"),
    )  # fmt: skip
    for attempt, field_name in attempts:
        with pytest.raises(ClinicError) as refused:
            attempt()
        assert field_name in refused.value.field_errors
    paid = _pay(world, 100)
    with pytest.raises(ClinicError) as refunded:
        _refund(world, paid, CUTOFF)
    assert "received_date" in refunded.value.field_errors
    _refund(world, paid)
    assert balance(world, "supplier_payable") == 5_000
    assert not SupplierCredit.objects.exists()


def test_an_opening_is_refused_while_a_document_by_its_cutoff_stands(
    supplier_world: SupplierWorld,
) -> None:
    """Gate G06-01, earlier direction, for every basis: a payment dated 30 October is already
    in the books, so neither an aggregate nor a detailed opening at 31 October is posted."""
    world = supplier_world
    world.fund(1_000)
    _pay(world, 100, date(2026, 10, 30))
    for basis, reference in (("aggregate", ""), ("detailed", "SYN-OPEN-ITEM")):
        with pytest.raises(ClinicError) as refused:
            post_opening(world, opening(world, "payable", 500, basis=basis, reference=reference))
        assert "cutoff_date" in refused.value.field_errors
    post_opening(world, opening(world, "payable", 500, cutoff_date=date(2026, 10, 29)))
    assert balance(world, "supplier_payable") == 500


def test_the_database_refuses_what_a_standing_opening_already_contains(
    supplier_world: SupplierWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Gate G06-01, database half of the later direction: with the service check bypassed,
    the invoice, credit, payment and refund triggers still refuse a date on or before the
    cutoff of a standing opening."""
    world = supplier_world
    world.fund(5_000)
    post_opening(world, opening(world, "payable", 5_000))
    paid = _pay(world, 100)
    early = _early_invoice(world, date(2026, 10, 15))
    for module in (suppliers, supplier_money):
        monkeypatch.setattr(module, "refuse_before_opening", lambda *args: None)
    database_attempts: tuple[Callable[[], object], ...] = (
        lambda: world.post_invoice(early),
        lambda: _early_credit(world),
        lambda: _pay(world, 100, CUTOFF),
        lambda: _refund(world, paid, CUTOFF),
    )  # fmt: skip
    for attempt in database_attempts:
        with pytest.raises(IntegrityError, match="already contains"):
            attempt()
    assert SupplierInvoice.objects.get(pk=early.pk).status == "draft"


def test_the_database_refuses_an_opening_inside_the_books(
    supplier_world: SupplierWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Gate G06-01, database half of the earlier direction, and gate G06-06: the opening trigger
    refuses a cutoff on or after a recorded payment, and an opening inserted as posted."""
    world = supplier_world
    world.fund(1_000)
    _pay(world, 100, date(2026, 10, 30))
    monkeypatch.setattr(supplier_money, "_recorded_through", lambda supplier, cutoff: None)
    with pytest.raises(IntegrityError, match="on or before the cutoff"):
        post_opening(world, opening(world, "payable", 500))
    with transaction.atomic(), pytest.raises(IntegrityError, match="entered as a draft"):
        SupplierOpening.objects.create(
            supplier=world.supplier, kind="payable", basis="aggregate", cutoff_date=CUTOFF,
            amount_minor=1, currency_code="LCU", evidence="SYN", status="posted",
            created_by=world.clerk, created_at=world.at, updated_at=world.at,
        )  # fmt: skip


def test_an_aggregate_opening_never_contains_a_document_recorded_here(
    supplier_world: SupplierWorld,
) -> None:
    """Review R12: an aggregate balance at a cutoff on or after an invoice recorded here would
    count that invoice twice."""
    world = supplier_world
    invoice(world, 1_000)  # invoice date 3 November 2026
    with pytest.raises(ClinicError) as refused:
        post_opening(world, opening(world, "payable", 5_000, cutoff_date=date(2026, 11, 3)))
    assert "cutoff_date" in refused.value.field_errors
    post_opening(world, opening(world, "payable", 5_000))  # cutoff 31 October: before it
    assert balance(world, "supplier_payable") == 6_000
