"""S06 physical returns and their separate settlement (T08, T09, T18).

A return moves stock only; a credit, refund or replacement is recognized by its own document
and linked afterwards. Expected values are worked by hand from synthetic inputs (LCU/2).
"""

from __future__ import annotations

import uuid
from datetime import date
from decimal import Decimal
from typing import Any

import pytest
from django.db import DatabaseError, IntegrityError, transaction

from clinic.finance import supplier_money, supplier_returns, suppliers
from clinic.finance.models import (
    CostRevision,
    Journal,
    Obligation,
    ReturnSettlementLink,
    SupplierCredit,
    SupplierInvoice,
    SupplierRefund,
)
from clinic.finance.supplier_testing import SupplierWorld
from clinic.identity.models import User
from clinic.identity.permissions import Authority
from clinic.inventory import ledger as stock_ledger
from clinic.inventory.models import Location, StockLayer
from clinic.operations import reversal
from clinic.operations.kernel import CommandContext, Outcome
from clinic.operations.models import PostedDocument
from clinic.operations.testing import Move, lcu, post_reference, random_tag
from clinic.purchasing import orders, returns
from clinic.purchasing.models import DeliveryCheckLine, SupplierReturnLine
from clinic.shared.errors import ClinicError, ErrorCode

pytestmark = pytest.mark.django_db

DELIVERED = date(2026, 10, 1)


def layer_of(line: DeliveryCheckLine) -> StockLayer:
    layer = suppliers.receipt_layer(line)
    assert layer is not None
    return layer


def on_hand(layer: StockLayer) -> Decimal:
    return stock_ledger.on_hand(layer.batch, layer.location)


def invoice(world: SupplierWorld, line: DeliveryCheckLine, total: int, qty: str) -> Obligation:
    draft = suppliers.start_invoice(
        world.authority(), supplier=world.supplier, reference=f"SYN-INV-{random_tag(6)}",
        invoice_date=date(2026, 11, 3), stated_total=lcu(total),
    )  # fmt: skip
    suppliers.add_line(world.authority(), draft.pk, draft.version, amount=lcu(total),
                       receipt_line_id=line.pk, quantity=qty)  # fmt: skip
    draft.refresh_from_db()
    world.post_invoice(draft)
    obligation = SupplierInvoice.objects.get(pk=draft.pk).obligation
    assert obligation is not None
    return obligation


def dispatch(
    world: SupplierWorld,
    *lines: tuple[StockLayer, str, str],
    by: User | None = None,
    on: date = date(2026, 11, 3),
    supplier: Any = None,
    posting_date: date | None = None,
) -> Outcome:
    return returns.dispatch_return(
        world.ctx(by or world.keeper), key=uuid.uuid4(),
        supplier_id=(supplier or world.supplier).pk, dispatch_date=on,
        reference=f"SYN-RN-{random_tag(6)}", reason="expired",
        lines=[returns.ReturnLineInput(layer.pk, qty, evidence) for layer, qty, evidence in lines],
        posting_date=posting_date,
    )  # fmt: skip


def confirm_policy(world: SupplierWorld, days: int, effective: date = date(2026, 1, 1)) -> None:
    orders.record_return_policy(
        Authority(world.cash.poster, mfa_verified=True, at=world.at), world.supplier,
        status="confirmed", effective_from=effective, duration_days=days,
        evidence="SYN supplier letter",
    )  # fmt: skip


def return_line(outcome: Outcome, number: int = 1) -> SupplierReturnLine:
    return SupplierReturnLine.objects.get(
        supplier_return__document_id=outcome.document_id, line_no=number
    )


def test_the_supplier_balance_sequence_1000_400_return_then_credit(
    supplier_world: SupplierWorld,
) -> None:
    """S06 required case: 1000 invoice - 400 payment = 600 due; a return of 100 without credit
    leaves 600; a recognized credit of 100 leaves 500."""
    world = supplier_world
    world.fund(2_000)
    line = world.receive("10", delivery_date=DELIVERED)
    owed = invoice(world, line, 1_000, "10")
    supplier_money.pay_supplier(world.ctx(), key=uuid.uuid4(), supplier_id=world.supplier.pk,
                                cash_account_id=world.cash.till.pk, amount=lcu(400),
                                allocations=[(owed.pk, lcu(400))])  # fmt: skip
    assert supplier_money.remaining_due(owed) == 600
    layer = layer_of(line)
    sent = dispatch(world, (layer, "1", "SYN supplier agreed by phone"))
    assert sent.to_wire()["settlement"] == "pending"
    assert on_hand(layer) == Decimal(9)
    assert supplier_money.remaining_due(owed) == 600
    assert not Journal.objects.filter(document_id=sent.document_id).exists()
    returned = return_line(sent)
    assert supplier_returns.pending_quantity(returned) == Decimal(1)
    supplier_money.post_credit(
        world.ctx(), key=uuid.uuid4(), supplier_id=world.supplier.pk, reference="SYN-CN-1",
        credit_date=date(2026, 11, 3), amount=lcu(100), basis="return", evidence="SYN note",
        allocations=[(owed.pk, lcu(100))], return_links=[(returned.pk, "1")],
    )  # fmt: skip
    assert supplier_money.remaining_due(owed) == 500
    assert supplier_returns.pending_quantity(returned) == Decimal(0)
    assert on_hand(layer) == Decimal(9)


def test_the_unknown_policy_is_visible_and_needs_evidence(supplier_world: SupplierWorld) -> None:
    world = supplier_world
    layer = layer_of(world.receive("10", delivery_date=DELIVERED))
    [row] = returns.returnable_layers(world.supplier)
    assert (row.period.known, row.period.label) == (False, returns.POLICY_UNKNOWN)
    assert "three months after delivery" in returns.REPORTED_PERIOD
    with pytest.raises(ClinicError) as refused:
        dispatch(world, (layer, "1", ""))
    assert "line-1" in refused.value.field_errors
    sent = dispatch(world, (layer, "1", "SYN supplier accepted on the phone"))
    line = return_line(sent)
    assert (line.policy_id, line.deadline, line.within_period) == (None, None, None)
    assert sent.to_wire()["policy_unknown_lines"] == 1


def test_a_confirmed_policy_gives_a_delivery_based_deadline(
    supplier_world: SupplierWorld,
) -> None:
    world = supplier_world
    confirm_policy(world, 90)
    layer = layer_of(world.receive("10", delivery_date=DELIVERED))
    [row] = returns.returnable_layers(world.supplier)
    assert row.period.deadline == date(2026, 12, 30)
    within = return_line(dispatch(world, (layer, "1", "")))
    assert (within.deadline, within.within_period, within.evidence) == (
        date(2026, 12, 30), True, "",
    )  # fmt: skip


def test_after_the_deadline_a_return_needs_evidence(supplier_world: SupplierWorld) -> None:
    world = supplier_world
    confirm_policy(world, 30)
    layer = layer_of(world.receive("10", delivery_date=DELIVERED))
    with pytest.raises(ClinicError):
        dispatch(world, (layer, "1", ""))
    late = return_line(dispatch(world, (layer, "1", "SYN exception agreed")))
    assert (late.deadline, late.within_period) == (date(2026, 10, 31), False)


def test_a_back_dated_dispatch_recorded_after_the_deadline_needs_evidence(
    supplier_world: SupplierWorld,
) -> None:
    """Gate G06-14: delivered 1 October with 30 days (deadline 31 October), a dispatch typed
    as 30 October but recorded today is measured from today, so it is outside the period."""
    world = supplier_world
    confirm_policy(world, 30)
    layer = layer_of(world.receive("10", delivery_date=DELIVERED))
    with pytest.raises(ClinicError) as refused:
        dispatch(world, (layer, "1", ""), on=date(2026, 10, 30))
    assert "line-1" in refused.value.field_errors
    late = return_line(dispatch(world, (layer, "1", "SYN supplier agreed"), on=date(2026, 10, 30)))
    assert (late.deadline, late.within_period) == (date(2026, 10, 31), False)


def test_a_back_dated_posting_date_does_not_make_a_late_return_in_time(
    supplier_world: SupplierWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Gate round 2, Z4: a direct command call may post on an earlier day of an open period.
    Dispatched 30 October and posted as of 31 October, but recorded today, the return is
    measured from today: outside the period, in the service and (with the service's measure
    suppressed) in the return-line trigger."""
    world = supplier_world
    confirm_policy(world, 30)
    layer = layer_of(world.receive("10", delivery_date=DELIVERED))
    with pytest.raises(ClinicError) as refused:
        dispatch(world, (layer, "1", ""), on=date(2026, 10, 30), posting_date=date(2026, 10, 31))
    assert "line-1" in refused.value.field_errors
    late = return_line(dispatch(world, (layer, "1", "SYN supplier agreed"), on=date(2026, 10, 30),
                                posting_date=date(2026, 10, 31)))  # fmt: skip
    assert late.within_period is False
    # The database half: the service measuring from the posting date (as before Z4).
    monkeypatch.setattr(CommandContext, "business_date", property(lambda self: date(2026, 10, 31)))
    with pytest.raises(IntegrityError, match="records its confirmed return period"):
        dispatch(world, (layer, "1", ""), on=date(2026, 10, 30), posting_date=date(2026, 10, 31))


def test_a_policy_recorded_after_the_delivery_does_not_apply(
    supplier_world: SupplierWorld,
) -> None:
    world = supplier_world
    layer = layer_of(world.receive("10", delivery_date=DELIVERED))
    confirm_policy(world, 90, effective=date(2026, 10, 15))
    [row] = returns.returnable_layers(world.supplier)
    assert row.period.known is False
    with pytest.raises(ClinicError):
        dispatch(world, (layer, "1", ""))


def test_a_return_comes_out_of_the_named_layer_or_is_refused(
    supplier_world: SupplierWorld,
) -> None:
    world = supplier_world
    first = layer_of(world.receive("5", delivery_date=date(2026, 10, 1), lot="SYN-LOT-R"))
    second = layer_of(world.receive("5", delivery_date=date(2026, 10, 5), lot="SYN-LOT-R"))
    assert (first.batch_id, first.location_id) == (second.batch_id, second.location_id)
    # Gate G06-15: only the layer stock leaves first is offered for a return.
    assert [row.layer.pk for row in returns.returnable_layers(world.supplier)] == [first.pk]
    with pytest.raises(ClinicError) as refused:
        dispatch(world, (second, "1", "SYN agreed"))
    assert "line-1" in refused.value.field_errors
    assert on_hand(first) == Decimal(10)
    line = return_line(dispatch(world, (first, "2", "SYN agreed")))
    assert line.layer_id == first.pk
    first.refresh_from_db()
    assert first.remaining == Decimal(3)


def test_only_the_suppliers_own_stock_is_returned(supplier_world: SupplierWorld) -> None:
    world = supplier_world
    layer = layer_of(world.receive("10", supplier=world.other_supplier))
    with pytest.raises(ClinicError) as refused:
        dispatch(world, (layer, "1", "SYN agreed"))
    assert "line-1" in refused.value.field_errors


def test_credit_refund_and_replacement_never_duplicate_stock(
    supplier_world: SupplierWorld,
) -> None:
    world = supplier_world
    line = world.receive("10", delivery_date=DELIVERED)
    invoice(world, line, 1_000, "10")  # 100 a unit
    layer = layer_of(line)
    sent = dispatch(world, (layer, "3", "SYN agreed"))
    returned = return_line(sent)
    assert on_hand(layer) == Decimal(7)
    # Credit of 300; 100 of it counted for one unit, linked when the credit is recognized.
    credited = supplier_money.post_credit(
        world.ctx(), key=uuid.uuid4(), supplier_id=world.supplier.pk, reference="SYN-CN-2",
        credit_date=date(2026, 11, 3), amount=lcu(300), basis="return", evidence="SYN note",
        return_links=[(returned.pk, "1", lcu(100))],
    )  # fmt: skip
    # Refund of the unapplied credit, linked to a second unit.
    settlement = supplier_money.settlement_of(credited.document_id)
    refunded = supplier_money.receive_refund(
        world.ctx(), key=uuid.uuid4(), settlement_id=settlement.pk,
        cash_account_id=world.cash.till.pk, amount=lcu(100), evidence="SYN cheque",
    )  # fmt: skip
    refund = SupplierRefund.objects.get(document_id=refunded.document_id)
    supplier_returns.link_settlement(
        world.ctx(), key=uuid.uuid4(), return_line_id=returned.pk, kind="refund",
        quantity="1", refund_id=refund.pk, amount=lcu(100),
    )  # fmt: skip
    # Replacement goods arrive on a normal receipt (the only stock coming back).
    replacement = world.receive("1", delivery_date=date(2026, 11, 3), lot="SYN-LOT-A")
    assert on_hand(layer) == Decimal(8)
    supplier_returns.link_settlement(
        world.ctx(world.keeper), key=uuid.uuid4(), return_line_id=returned.pk,
        kind="replacement", quantity="1", replacement_line_id=replacement.pk,
    )  # fmt: skip
    assert on_hand(layer) == Decimal(8)
    assert supplier_returns.pending_quantity(returned) == Decimal(0)
    assert suppliers.unbilled_quantity(replacement) == Decimal(0)  # replaced, not bought
    with pytest.raises(ClinicError) as more:
        supplier_returns.link_settlement(
            world.ctx(), key=uuid.uuid4(), return_line_id=returned.pk, kind="refund",
            quantity="1", refund_id=refund.pk, amount=lcu(1),
        )  # fmt: skip
    assert "quantity" in more.value.field_errors
    kinds = sorted(ReturnSettlementLink.objects.values_list("kind", flat=True))
    assert kinds == ["credit", "refund", "replacement"]


def test_a_settled_return_is_reversed_only_after_its_links(
    supplier_world: SupplierWorld,
) -> None:
    world = supplier_world
    line = world.receive("10", delivery_date=DELIVERED)
    invoice(world, line, 1_000, "10")
    layer = layer_of(line)
    sent = dispatch(world, (layer, "2", "SYN agreed"))
    returned = return_line(sent)
    credited = supplier_money.post_credit(
        world.ctx(), key=uuid.uuid4(), supplier_id=world.supplier.pk, reference="SYN-CN-3",
        credit_date=date(2026, 11, 3), amount=lcu(200), basis="return", evidence="SYN note",
        return_links=[(returned.pk, "2")],
    )  # fmt: skip
    with pytest.raises(ClinicError) as blocked:
        reversal.reverse_document(world.ctx(world.keeper), key=uuid.uuid4(),
                                  document_id=sent.document_id, reason="SYN wrong")  # fmt: skip
    assert blocked.value.code is ErrorCode.DEPENDENT_POSTINGS
    reversal.reverse_document(world.ctx(), key=uuid.uuid4(), document_id=credited.document_id,
                              reason="SYN wrong credit")  # fmt: skip
    reversal.reverse_document(world.ctx(world.keeper), key=uuid.uuid4(),
                              document_id=sent.document_id, reason="SYN wrong")  # fmt: skip
    assert on_hand(layer) == Decimal(10)
    assert supplier_returns.pending_quantity(returned) == Decimal(0)


def test_dispatch_needs_the_interim_stock_adjust_guard(supplier_world: SupplierWorld) -> None:
    world = supplier_world
    layer = layer_of(world.receive("10"))
    with pytest.raises(ClinicError) as refused:
        dispatch(world, (layer, "1", "SYN"), by=world.clerk)
    assert refused.value.code is ErrorCode.FORBIDDEN
    assert on_hand(layer) == Decimal(10)


def test_return_rows_are_append_only(supplier_world: SupplierWorld) -> None:
    world = supplier_world
    layer = layer_of(world.receive("10"))
    sent = dispatch(world, (layer, "1", "SYN"))
    assert PostedDocument.objects.get(pk=sent.document_id).doc_type == (
        "purchasing.supplier_return"
    )
    for change in (
        lambda: SupplierReturnLine.objects.update(quantity=5),
        lambda: SupplierReturnLine.objects.all().delete(),
    ):
        with (
            pytest.raises(DatabaseError, match=r"permission denied|append-only"),
            transaction.atomic(),
        ):
            change()


def test_a_credit_counts_against_returns_no_more_than_its_value(
    supplier_world: SupplierWorld,
) -> None:
    """Review R3 and gate G06-02: a credit counts no more than its amount, and a part settles
    only the units it covers at the delivery's unit value (300 / 10 = 30 a unit)."""
    world = supplier_world
    line = world.receive("10", delivery_date=DELIVERED)
    invoice(world, line, 300, "10")
    layer = layer_of(line)
    sent = dispatch(world, (layer, "4", "SYN agreed"))
    returned = return_line(sent)
    with pytest.raises(ClinicError) as refused:
        supplier_money.post_credit(
            world.ctx(), key=uuid.uuid4(), supplier_id=world.supplier.pk, reference="SYN-CN-V1",
            credit_date=date(2026, 11, 3), amount=lcu(100), basis="return", evidence="SYN",
            return_links=[(returned.pk, "1", lcu(60)), (returned.pk, "1", lcu(60))],
        )  # fmt: skip
    assert "return_links" in refused.value.field_errors
    credited = supplier_money.post_credit(
        world.ctx(), key=uuid.uuid4(), supplier_id=world.supplier.pk, reference="SYN-CN-V2",
        credit_date=date(2026, 11, 3), amount=lcu(100), basis="return", evidence="SYN",
        return_links=[(returned.pk, "1", lcu(70))],
    )  # fmt: skip
    credit = SupplierCredit.objects.get(document_id=credited.document_id)
    assert supplier_returns.value_linked(credit=credit) == 70
    with pytest.raises(ClinicError) as more:
        supplier_returns.link_settlement(
            world.ctx(), key=uuid.uuid4(), return_line_id=returned.pk, kind="credit",
            quantity="1", credit_id=credit.pk, amount=lcu(31),
        )  # fmt: skip
    assert "left to count" in more.value.message
    with pytest.raises(ClinicError) as few:
        supplier_returns.link_settlement(
            world.ctx(), key=uuid.uuid4(), return_line_id=returned.pk, kind="credit",
            quantity="3", credit_id=credit.pk, amount=lcu(30),
        )  # fmt: skip
    assert few.value.field_errors["amount"] == ("Covers fewer units.",)
    with pytest.raises(ClinicError) as unstated:
        supplier_returns.link_settlement(
            world.ctx(), key=uuid.uuid4(), return_line_id=returned.pk, kind="credit",
            quantity="1", credit_id=credit.pk,
        )  # fmt: skip
    assert "amount" in unstated.value.field_errors
    supplier_returns.link_settlement(
        world.ctx(), key=uuid.uuid4(), return_line_id=returned.pk, kind="credit",
        quantity="1", credit_id=credit.pk, amount=lcu(30),
    )  # fmt: skip
    assert supplier_returns.value_linked(credit=credit) == 100
    assert supplier_returns.pending_quantity(returned) == Decimal(2)


def test_a_credit_and_the_refunds_drawn_from_it_share_one_value(
    supplier_world: SupplierWorld,
) -> None:
    """Gate G06-02: credit C (100) linked for one unit, then refunded as R (100): linking R to
    the next unit would count the same 100 twice."""
    world = supplier_world
    line = world.receive("10", delivery_date=DELIVERED)
    invoice(world, line, 1_000, "10")
    returned = return_line(dispatch(world, (layer_of(line), "2", "SYN agreed")))
    credited = supplier_money.post_credit(
        world.ctx(), key=uuid.uuid4(), supplier_id=world.supplier.pk, reference="SYN-CN-P1",
        credit_date=date(2026, 11, 3), amount=lcu(100), basis="return", evidence="SYN",
        return_links=[(returned.pk, "1")],
    )  # fmt: skip
    refunded = supplier_money.receive_refund(
        world.ctx(), key=uuid.uuid4(),
        settlement_id=supplier_money.settlement_of(credited.document_id).pk,
        cash_account_id=world.cash.till.pk, amount=lcu(100), evidence="SYN cheque",
    )  # fmt: skip
    refund = SupplierRefund.objects.get(document_id=refunded.document_id)
    with pytest.raises(ClinicError) as twice:
        supplier_returns.link_settlement(
            world.ctx(), key=uuid.uuid4(), return_line_id=returned.pk, kind="refund",
            quantity="1", refund_id=refund.pk, amount=lcu(100),
        )  # fmt: skip
    assert "refund's credit" in twice.value.message
    assert supplier_returns.pooled_value(refund.settlement_id) == 100
    assert supplier_returns.pending_quantity(returned) == Decimal(1)


def test_the_database_counts_units_and_the_shared_value_of_a_link(
    supplier_world: SupplierWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Gate G06-02, database half: with the service's checks bypassed, the link trigger still
    refuses a part that covers fewer units, and a refund counted again after its credit."""
    world = supplier_world
    line = world.receive("10", delivery_date=DELIVERED)
    invoice(world, line, 1_000, "10")
    returned = return_line(dispatch(world, (layer_of(line), "3", "SYN agreed")))
    credited = supplier_money.post_credit(
        world.ctx(), key=uuid.uuid4(), supplier_id=world.supplier.pk, reference="SYN-CN-P2",
        credit_date=date(2026, 11, 3), amount=lcu(100), basis="return", evidence="SYN",
    )  # fmt: skip
    credit = SupplierCredit.objects.get(document_id=credited.document_id)
    monkeypatch.setattr(supplier_returns, "_refuse_uncovered", lambda *args: None)
    with pytest.raises(IntegrityError, match="units it covers"):
        supplier_returns.link_settlement(
            world.ctx(), key=uuid.uuid4(), return_line_id=returned.pk, kind="credit",
            quantity="3", credit_id=credit.pk, amount=lcu(1),
        )  # fmt: skip
    supplier_returns.link_settlement(
        world.ctx(), key=uuid.uuid4(), return_line_id=returned.pk, kind="credit",
        quantity="1", credit_id=credit.pk, amount=lcu(100),
    )  # fmt: skip
    refunded = supplier_money.receive_refund(
        world.ctx(), key=uuid.uuid4(), settlement_id=credit.settlement_id,
        cash_account_id=world.cash.till.pk, amount=lcu(100), evidence="SYN cheque",
    )  # fmt: skip
    refund = SupplierRefund.objects.get(document_id=refunded.document_id)
    monkeypatch.setattr(supplier_returns, "pooled_value", lambda settlement_id: 0)
    with pytest.raises(IntegrityError, match="no more than the credit or refund"):
        supplier_returns.link_settlement(
            world.ctx(), key=uuid.uuid4(), return_line_id=returned.pk, kind="refund",
            quantity="1", refund_id=refund.pk, amount=lcu(100),
        )  # fmt: skip


def test_an_uninvoiced_delivery_has_no_value_to_count_returned_units_at(
    supplier_world: SupplierWorld,
) -> None:
    """Gate G06-02: receipts carry no price, so before the delivery is invoiced a credit is
    not linked to its returned units (it is recognized; the link waits)."""
    world = supplier_world
    returned = return_line(dispatch(world, (layer_of(world.receive("10")), "1", "SYN agreed")))
    with pytest.raises(ClinicError) as refused:
        supplier_money.post_credit(
            world.ctx(), key=uuid.uuid4(), supplier_id=world.supplier.pk, reference="SYN-CN-U",
            credit_date=date(2026, 11, 3), amount=lcu(100), basis="return", evidence="SYN",
            return_links=[(returned.pk, "1")],
        )  # fmt: skip
    assert "no invoice or cost yet" in refused.value.message
    assert not SupplierCredit.objects.exists()


def test_a_replacement_is_unbilled_goods_and_then_not_billable(
    supplier_world: SupplierWorld,
) -> None:
    """Gate G06-03: a billed delivery is bought, not a replacement; a counted replacement is
    billed only as a reviewed variance."""
    world = supplier_world
    returned = return_line(
        dispatch(world, (layer_of(world.receive("10", delivery_date=DELIVERED)), "2", "SYN"))
    )
    billed = world.receive("2", delivery_date=date(2026, 11, 3), lot="SYN-LOT-B")
    invoice(world, billed, 200, "2")
    with pytest.raises(ClinicError) as bought:
        supplier_returns.link_settlement(
            world.ctx(world.keeper), key=uuid.uuid4(), return_line_id=returned.pk,
            kind="replacement", quantity="1", replacement_line_id=billed.pk,
        )  # fmt: skip
    assert "unbilled" in bought.value.message
    free = world.receive("2", delivery_date=date(2026, 11, 3), lot="SYN-LOT-C")
    supplier_returns.link_settlement(
        world.ctx(world.keeper), key=uuid.uuid4(), return_line_id=returned.pk,
        kind="replacement", quantity="2", replacement_line_id=free.pk,
    )  # fmt: skip
    assert suppliers.unbilled_quantity(free) == Decimal(0)
    draft = suppliers.start_invoice(
        world.authority(), supplier=world.supplier, reference="SYN-INV-REPL",
        invoice_date=date(2026, 11, 3), stated_total=lcu(200),
    )  # fmt: skip
    suppliers.add_line(world.authority(), draft.pk, draft.version, amount=lcu(200),
                       receipt_line_id=free.pk, quantity="2")  # fmt: skip
    draft.refresh_from_db()
    assert suppliers.variance(draft).over_quantity == Decimal(2)
    with pytest.raises(ClinicError) as unreviewed:
        suppliers.post_invoice(world.ctx(), key=uuid.uuid4(), invoice_id=draft.pk,
                               version=draft.version)  # fmt: skip
    assert "mismatch_reason" in unreviewed.value.field_errors


def test_returned_units_are_not_counted_as_consumed_in_a_cost_revision(
    supplier_world: SupplierWorld,
) -> None:
    """Gate G06-04: of 10 received, 3 go back to the supplier; the invoice's revision counts 7
    remaining and none consumed (not 3 consumed)."""
    world = supplier_world
    line = world.receive("10", delivery_date=DELIVERED)
    dispatch(world, (layer_of(line), "3", "SYN agreed"))
    invoice(world, line, 1_000, "10")
    revision = CostRevision.objects.get()
    assert (revision.remaining_at, revision.consumed_at) == (Decimal(7), Decimal(0))


def test_transferred_and_returned_units_are_not_counted_as_consumed(
    supplier_world: SupplierWorld,
) -> None:
    """Gate round 2, Z5: of 10 received, 4 move to the hold (a child layer) and 3 of
    those go back to the supplier from there. The revision counts 7 still held (6 here, 1
    there) and none consumed."""
    world = supplier_world
    line = world.receive("10", delivery_date=DELIVERED)
    root = layer_of(line)
    store = Location.objects.filter(kind="hold", is_active=True).first() or Location.objects.create(
        code="SYN-HOLD-Z5", name="SYN Hold", kind="hold"
    )
    post_reference(world.ctx(world.keeper), uuid.uuid4(), capability="stock.adjust",
                   move=Move(root.batch, root.location, store, "4"))  # fmt: skip
    child = StockLayer.objects.get(parent=root)
    dispatch(world, (child, "3", "SYN agreed"))
    invoice(world, line, 1_000, "10")
    revision = CostRevision.objects.get()
    assert (revision.remaining_at, revision.consumed_at) == (Decimal(7), Decimal(0))


def test_a_replacement_is_another_delivery_than_the_returned_one(
    supplier_world: SupplierWorld,
) -> None:
    """Review R2: the delivery the goods came from does not also replace them."""
    world = supplier_world
    line = world.receive("10", delivery_date=date(2026, 11, 3))
    returned = return_line(dispatch(world, (layer_of(line), "3", "SYN agreed")))
    with pytest.raises(ClinicError) as refused:
        supplier_returns.link_settlement(
            world.ctx(world.keeper), key=uuid.uuid4(), return_line_id=returned.pk,
            kind="replacement", quantity="3", replacement_line_id=line.pk,
        )  # fmt: skip
    assert "replacement_line" in refused.value.field_errors
    assert supplier_returns.pending_quantity(returned) == Decimal(3)


def test_goods_go_back_on_or_after_their_delivery(supplier_world: SupplierWorld) -> None:
    """Review R2: a dispatch dated before the delivery is refused."""
    world = supplier_world
    layer = layer_of(world.receive("10", delivery_date=date(2026, 11, 2)))
    with pytest.raises(ClinicError) as refused:
        dispatch(world, (layer, "1", "SYN agreed"), on=date(2026, 11, 1))
    assert "dispatch_date" in refused.value.field_errors
    assert on_hand(layer) == Decimal(10)


def test_a_policy_that_lists_items_is_unknown_for_each_item(
    supplier_world: SupplierWorld,
) -> None:
    """Review R8: free-text eligible items cannot be applied to an item, so evidence is asked."""
    world = supplier_world
    orders.record_return_policy(
        Authority(world.cash.poster, mfa_verified=True, at=world.at), world.supplier,
        status="confirmed", effective_from=date(2026, 1, 1), duration_days=90,
        eligible_items="SYN expired tablets only", evidence="SYN supplier letter",
    )  # fmt: skip
    layer = layer_of(world.receive("10", delivery_date=DELIVERED))
    [row] = returns.returnable_layers(world.supplier)
    assert (row.period.known, row.period.label) == (False, returns.POLICY_UNKNOWN_FOR_ITEM)
    with pytest.raises(ClinicError):
        dispatch(world, (layer, "1", ""))
    line = return_line(dispatch(world, (layer, "1", "SYN supplier agreed")))
    assert (line.policy_id, line.deadline, line.within_period) == (None, None, None)


def test_a_reversed_credit_is_not_linked_to_a_return(supplier_world: SupplierWorld) -> None:
    """Review R1, sequential half: a link stands only on a standing credit (the concurrent half
    is in test_supplier_races.py)."""
    world = supplier_world
    returned = return_line(dispatch(world, (layer_of(world.receive("10")), "2", "SYN agreed")))
    credited = supplier_money.post_credit(
        world.ctx(), key=uuid.uuid4(), supplier_id=world.supplier.pk, reference="SYN-CN-W1",
        credit_date=date(2026, 11, 3), amount=lcu(100), basis="return", evidence="SYN",
    )  # fmt: skip
    credit = SupplierCredit.objects.get(document_id=credited.document_id)
    reversal.reverse_document(world.ctx(), key=uuid.uuid4(), document_id=credited.document_id,
                              reason="SYN entered twice")  # fmt: skip
    with pytest.raises(ClinicError) as refused:
        supplier_returns.link_settlement(
            world.ctx(), key=uuid.uuid4(), return_line_id=returned.pk, kind="credit",
            quantity="1", credit_id=credit.pk, amount=lcu(50),
        )  # fmt: skip
    assert "credit" in refused.value.field_errors
    assert supplier_returns.pending_quantity(returned) == Decimal(2)
