"""S06 supplier invoices: zero-tolerance matching, reviewed variance, cost revisions (T08, T18).

Expected values are worked by hand from the synthetic inputs, not recomputed with the service's
own formulas. Every supplier, reference and amount is synthetic (LCU/2).
"""

from __future__ import annotations

import uuid
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

import pytest
from django.db import DatabaseError, IntegrityError, transaction

from clinic.finance import suppliers
from clinic.finance.models import (
    CostRevision,
    InvoiceMatch,
    Journal,
    JournalLine,
    Obligation,
    Payment,
    SupplierInvoice,
    SupplierInvoiceLine,
)
from clinic.finance.supplier_testing import SupplierWorld
from clinic.identity.models import User
from clinic.inventory.models import StockLayer, StockMovement
from clinic.operations import periods, reversal
from clinic.operations.kernel import Outcome
from clinic.operations.models import PostedDocument
from clinic.operations.testing import lcu
from clinic.purchasing.models import DeliveryCheckLine
from clinic.shared.errors import ClinicError, ErrorCode

pytestmark = pytest.mark.django_db


def draft(
    world: SupplierWorld,
    total: int,
    lines: list[tuple[DeliveryCheckLine | None, str | None, int, str]],
    *,
    reference: str = "SYN-INV-001",
    reason: str = "",
) -> SupplierInvoice:
    """An invoice draft entered by the clerk: (receipt line or None, quantity, amount, text)."""
    clerk = world.authority()
    invoice = suppliers.start_invoice(
        clerk,
        supplier=world.supplier,
        reference=reference,
        invoice_date=date(2026, 11, 2),
        due_date=date(2026, 12, 2),
        stated_total=lcu(total),
    )
    for receipt_line, quantity, amount, text in lines:
        invoice.refresh_from_db()
        suppliers.add_line(
            clerk,
            invoice.pk,
            invoice.version,
            amount=lcu(amount),
            receipt_line_id=receipt_line.pk if receipt_line else None,
            quantity=quantity,
            description=text,
        )
    if reason:
        invoice.refresh_from_db()
        suppliers.set_mismatch_reason(clerk, invoice.pk, invoice.version, reason=reason)
    invoice.refresh_from_db()
    return invoice


def post(
    world: SupplierWorld,
    invoice: SupplierInvoice,
    *,
    by: User | None = None,
    seen: str | None = None,
    **extra: Any,
) -> Outcome:
    invoice.refresh_from_db()
    return suppliers.post_invoice(
        world.ctx(by),
        key=uuid.uuid4(),
        invoice_id=invoice.pk,
        version=invoice.version,
        variance_seen=seen,
        **extra,
    )


def post_first(world: SupplierWorld, invoice: SupplierInvoice, **extra: Any) -> Outcome:
    """Post a receipt's first invoice: receipts carry no cost, so its price is the delivery's
    first and a second person accepts it (gate round 2, Z1)."""
    invoice.refresh_from_db()
    seen = suppliers.variance(invoice).token
    return post(world, invoice, by=world.reviewer, seen=seen, **extra)


def posted_id(invoice: SupplierInvoice) -> uuid.UUID:
    """The posted document of ``invoice`` (it must be posted)."""
    document_id = SupplierInvoice.objects.get(pk=invoice.pk).posted_document_id
    assert document_id is not None
    return document_id


def payable_lines(world: SupplierWorld) -> tuple[int, int]:
    rows = JournalLine.objects.filter(account=world.controls["supplier_payable"])
    return (sum(r.debit_minor for r in rows), sum(r.credit_minor for r in rows))


def test_an_exact_match_posts_one_payable_and_no_stock_or_cash(
    supplier_world: SupplierWorld,
) -> None:
    """5 tablets at 50 000 (a first price, accepted by a second person) set the reference
    10 000 a tablet; 5 more at 50 000 match it exactly and the maker posts them alone."""
    world = supplier_world
    line = world.receive("10")
    movements_before = StockMovement.objects.count()
    post_first(world, draft(world, 50_000, [(line, "5", 50_000, "")]))
    invoice = draft(world, 50_000, [(line, "5", 50_000, "")], reference="SYN-INV-002")
    assert not suppliers.variance(invoice).needs_review
    outcome = post(world, invoice)
    invoice.refresh_from_db()
    assert invoice.status == "posted"
    assert invoice.reviewed_by is None
    assert outcome.to_wire()["invoice"].startswith("SIV-")
    obligation = Obligation.objects.get(pk=str(invoice.obligation_id))
    assert (obligation.kind, obligation.amount_minor) == ("supplier_invoice", 50_000)
    assert obligation.counterparty_id == world.supplier.pk
    assert payable_lines(world) == (0, 100_000)
    purchases = JournalLine.objects.filter(account=world.controls["purchases_control"])
    assert [row.debit_minor for row in purchases] == [50_000, 50_000]
    assert StockMovement.objects.count() == movements_before
    assert not Payment.objects.exists()
    match = InvoiceMatch.objects.get(invoice_line__invoice=invoice)
    assert (match.quantity, match.unbilled_before, match.over_quantity) == (
        Decimal(5),
        Decimal(5),
        Decimal(0),
    )
    assert (match.reference_unit_cost, match.price_difference_minor) == (Decimal(10_000), 0)
    # 50 000 minor over 5 tablets: 10 000 minor a tablet, from unknown; the second is the same.
    revision = CostRevision.objects.get()
    assert revision.previous_unit_cost_minor is None
    assert revision.unit_cost_minor == Decimal("10000")
    assert revision.remaining_delta_minor is None


def test_lines_that_differ_from_the_total_by_one_minor_unit_are_never_posted(
    supplier_world: SupplierWorld,
) -> None:
    """Zero tolerance: no rounding adjustment, not even by a reviewer."""
    world = supplier_world
    line = world.receive("3")
    invoice = draft(world, 1_000, [(line, "3", 999, "")])
    for person in (world.clerk, world.reviewer):
        with pytest.raises(ClinicError) as refused:
            post(world, invoice, by=person, seen="charges=0;over=0")
        assert refused.value.code is ErrorCode.INVALID_VALUE
        assert "exactly" in str(refused.value.field_errors)
    assert not Journal.objects.exists()
    invoice.refresh_from_db()
    assert invoice.status == "draft"


def test_a_charge_line_is_a_variance_a_second_person_reviews(supplier_world: SupplierWorld) -> None:
    world = supplier_world
    line = world.receive("10")
    invoice = draft(
        world, 100_150, [(line, "10", 100_000, ""), (None, None, 150, "SYN delivery fee")]
    )
    found = suppliers.variance(invoice)
    assert (found.difference, found.charge_total, found.needs_review) == (0, 150, True)
    with pytest.raises(ClinicError) as no_reason:
        post(world, invoice, by=world.reviewer, seen=found.token)
    assert "mismatch_reason" in no_reason.value.field_errors
    invoice.refresh_from_db()
    suppliers.set_mismatch_reason(
        world.authority(), invoice.pk, invoice.version, reason="SYN fee printed on the invoice"
    )
    with pytest.raises(ClinicError) as own:
        post(world, invoice, by=world.clerk, seen=found.token)
    assert own.value.code is ErrorCode.FORBIDDEN
    with pytest.raises(ClinicError) as stale:
        post(world, invoice, by=world.reviewer, seen="charges=0;over=0")
    assert stale.value.code is ErrorCode.VERSION_CONFLICT
    post(world, invoice, by=world.reviewer, seen=found.token)
    invoice.refresh_from_db()
    assert invoice.reviewed_by_id == world.reviewer.pk
    assert Obligation.objects.get().amount_minor == 100_150


def test_billing_beyond_the_accepted_quantity_is_a_reviewed_variance(
    supplier_world: SupplierWorld,
) -> None:
    """12 billed against 10 accepted (2 rejected at the door): 2 over, reviewed, never stock."""
    world = supplier_world
    line = world.receive("10", "2")
    invoice = draft(world, 1_200, [(line, "12", 1_200, "")], reason="SYN billed rejected packs")
    found = suppliers.variance(invoice)
    assert found.over_quantity == Decimal(2)
    with pytest.raises(ClinicError):
        post(world, invoice, by=world.clerk, seen=found.token)
    post(world, invoice, by=world.reviewer, seen=found.token)
    match = InvoiceMatch.objects.get()
    assert (match.unbilled_before, match.over_quantity) == (Decimal(10), Decimal(2))
    layer = match.layer
    assert layer is not None
    assert layer.original == Decimal(10)


def test_a_second_invoice_cannot_bill_the_same_quantity_without_review(
    supplier_world: SupplierWorld,
) -> None:
    world = supplier_world
    line = world.receive("10")
    post_first(world, draft(world, 600, [(line, "6", 600, "")]))
    assert suppliers.unbilled_quantity(line) == Decimal(4)
    second = draft(world, 1_000, [(line, "10", 1_000, "")], reference="SYN-INV-002")
    found = suppliers.variance(second)
    assert found.over_quantity == Decimal(6)
    with pytest.raises(ClinicError) as refused:
        post(world, second)
    assert "mismatch_reason" in refused.value.field_errors
    third = draft(world, 400, [(line, "4", 400, "")], reference="SYN-INV-003")
    post(world, third)
    assert suppliers.unbilled_quantity(line) == Decimal(0)


def test_a_reference_is_posted_once_while_it_stands(supplier_world: SupplierWorld) -> None:
    world = supplier_world
    line = world.receive("10")
    first = draft(world, 500, [(line, "5", 500, "")], reference="SYN-INV-9")
    post_first(world, first)
    again = draft(world, 500, [(line, "5", 500, "")], reference="syn inv 9")
    assert "already posted" in suppliers.duplicate_warning(again)
    with pytest.raises(ClinicError) as refused:
        post(world, again)
    assert "reference" in refused.value.field_errors
    first.refresh_from_db()
    reversal.reverse_document(
        world.ctx(), key=uuid.uuid4(), document_id=posted_id(first),
        reason="SYN wrong amount",
    )  # fmt: skip
    post_first(world, again)  # its price is the delivery's first again
    standing = suppliers.posted_reference(world.supplier, again.reference_key)
    assert standing is not None
    assert standing.pk == posted_id(again)


def test_a_receipt_with_a_standing_invoice_cannot_be_reversed(
    supplier_world: SupplierWorld,
) -> None:
    world = supplier_world
    line = world.receive("10")
    invoice = draft(world, 1_000, [(line, "10", 1_000, "")])
    post_first(world, invoice)
    receipt = world.receipt_document(line)
    with pytest.raises(ClinicError) as blocked:
        reversal.reverse_document(
            world.ctx(world.keeper), key=uuid.uuid4(), document_id=receipt.pk,
            reason="SYN wrong delivery",
        )  # fmt: skip
    assert blocked.value.code is ErrorCode.DEPENDENT_POSTINGS
    invoice.refresh_from_db()
    reversal.reverse_document(
        world.ctx(), key=uuid.uuid4(), document_id=posted_id(invoice), reason="SYN undo"
    )
    assert payable_lines(world) == (1_000, 1_000)
    assert suppliers.unbilled_quantity(line) == Decimal(10)
    reversal.reverse_document(
        world.ctx(world.keeper), key=uuid.uuid4(), document_id=receipt.pk, reason="SYN undo"
    )


def test_a_later_invoice_revises_the_cost_with_explicit_deltas(
    supplier_world: SupplierWorld,
) -> None:
    """6 tablets at 600 (100 each), then 4 at 480 (120 each, a reviewed price variance of
    +80 against the reference 100): the layer's estimate becomes 1080 / 10 = 108, a step of 8
    over its 10 remaining tablets = 80 minor; nothing consumed."""
    world = supplier_world
    line = world.receive("10")
    post_first(world, draft(world, 600, [(line, "6", 600, "")]))
    dearer = draft(world, 480, [(line, "4", 480, "")], reference="SYN-INV-002",
                   reason="SYN price rose")  # fmt: skip
    post(world, dearer, by=world.reviewer, seen="charges=0;over=0;price=1:+80")
    first, second = CostRevision.objects.order_by("document__number")
    assert (first.previous_unit_cost_minor, first.unit_cost_minor) == (None, Decimal(100))
    assert (second.previous_unit_cost_minor, second.unit_cost_minor) == (Decimal(100), Decimal(108))
    assert (second.remaining_at, second.consumed_at) == (Decimal(10), Decimal(0))
    assert second.remaining_delta_minor == Decimal(80)
    assert second.consumed_delta_minor == Decimal(0)
    layer = StockLayer.objects.get(pk=second.layer_id)
    assert layer.unit_cost is None  # the layer itself never changes
    assert suppliers.current_unit_cost(layer) == Decimal(108)


def test_a_cost_that_does_not_divide_is_rounded_once_to_six_decimals(
    supplier_world: SupplierWorld,
) -> None:
    world = supplier_world
    line = world.receive("3")
    post_first(world, draft(world, 1_000, [(line, "3", 1_000, "")]))
    assert CostRevision.objects.get().unit_cost_minor == Decimal("333.333333")
    assert Obligation.objects.get().amount_minor == 1_000  # money is never rounded


def test_only_the_maker_edits_a_draft_and_a_posted_invoice_never_changes(
    supplier_world: SupplierWorld,
) -> None:
    world = supplier_world
    line = world.receive("10")
    invoice = draft(world, 1_000, [(line, "10", 1_000, "")])
    with pytest.raises(ClinicError) as other:
        suppliers.set_mismatch_reason(
            world.authority(world.reviewer), invoice.pk, invoice.version, reason="SYN"
        )
    assert other.value.code is ErrorCode.FORBIDDEN
    post_first(world, invoice)
    invoice.refresh_from_db()
    with pytest.raises(ClinicError) as posted:
        suppliers.add_line(world.authority(), invoice.pk, invoice.version, amount=lcu(1),
                           description="SYN late")  # fmt: skip
    assert posted.value.code is ErrorCode.VERSION_CONFLICT
    with transaction.atomic(), pytest.raises(IntegrityError, match="does not change"):
        SupplierInvoice.objects.filter(pk=invoice.pk).update(stated_total_minor=1)
    with transaction.atomic(), pytest.raises(IntegrityError, match="do not change"):
        SupplierInvoiceLine.objects.create(
            invoice=invoice, line_no=9, kind="charge", amount_minor=1, description="SYN"
        )
    for change in (
        lambda: InvoiceMatch.objects.update(amount_minor=1),
        lambda: InvoiceMatch.objects.all().delete(),
    ):
        with (
            pytest.raises(DatabaseError, match=r"permission denied|append-only"),
            transaction.atomic(),
        ):
            change()
    assert InvoiceMatch.objects.get().amount_minor == 1_000


def test_the_database_refuses_a_match_that_misstates_the_unbilled_quantity(
    supplier_world: SupplierWorld,
) -> None:
    world = supplier_world
    line = world.receive("10")
    invoice = draft(world, 1_000, [(line, "10", 1_000, "")])
    post_first(world, invoice)
    invoice_line = SupplierInvoiceLine.objects.get(invoice=invoice)
    document = PostedDocument.objects.get(pk=posted_id(invoice))
    with transaction.atomic(), pytest.raises(IntegrityError, match="unbilled quantity"):
        InvoiceMatch.objects.create(
            document=document, invoice_line=invoice_line, receipt_line=line, quantity=10,
            amount_minor=1_000, currency_code="LCU", unbilled_before=10, over_quantity=0,
        )  # fmt: skip


def test_a_closed_period_refuses_the_posting_date_but_keeps_the_invoice_date(
    supplier_world: SupplierWorld,
) -> None:
    world = supplier_world
    line = world.receive("10", delivery_date=date(2026, 10, 30))
    yesterday = world.at.date() - timedelta(days=1)
    periods.close_period(world.cash.ctx().authority, through=yesterday, reason="SYN day end")
    invoice = draft(world, 1_000, [(line, "10", 1_000, "")])
    with pytest.raises(ClinicError) as closed:
        post_first(world, invoice, posting_date=yesterday)
    assert closed.value.code is ErrorCode.PERIOD_CLOSED
    post_first(world, invoice)
    document = PostedDocument.objects.get(pk=posted_id(invoice))
    assert (document.posting_date, document.source_date) == (world.at.date(), date(2026, 11, 2))


def test_posting_needs_invoice_post(supplier_world: SupplierWorld) -> None:
    world = supplier_world
    line = world.receive("10")
    invoice = draft(world, 1_000, [(line, "10", 1_000, "")])
    with pytest.raises(ClinicError) as refused:
        post(world, invoice, by=world.keeper)
    assert refused.value.code is ErrorCode.FORBIDDEN
    with pytest.raises(ClinicError):
        suppliers.start_invoice(
            world.authority(world.keeper), supplier=world.supplier, reference="SYN-X",
            invoice_date=date(2026, 11, 2), stated_total=lcu(1),
        )  # fmt: skip


def test_another_suppliers_receipt_cannot_be_matched(supplier_world: SupplierWorld) -> None:
    world = supplier_world
    theirs = world.receive("10", supplier=world.other_supplier)
    invoice = draft(world, 1_000, [])
    with pytest.raises(ClinicError) as refused:
        suppliers.add_line(world.authority(), invoice.pk, invoice.version, amount=lcu(1_000),
                           receipt_line_id=theirs.pk, quantity="10")  # fmt: skip
    assert "receipt_line" in (refused.value.field_errors or {})


def test_reversing_an_invoice_gives_back_the_estimate_of_those_that_stand(
    supplier_world: SupplierWorld,
) -> None:
    """Review R6: A bills 5 at 100, B bills 5 at 200 (estimate 150); reversing A leaves 200."""
    world = supplier_world
    line = world.receive("10")
    first = draft(world, 500, [(line, "5", 500, "")])
    post_first(world, first)
    second = draft(world, 1_000, [(line, "5", 1_000, "")], reference="SYN-INV-002",
                   reason="SYN second price")  # fmt: skip
    post(world, second, by=world.reviewer, seen="charges=0;over=0;price=1:+500")
    layer = StockLayer.objects.get(pk=CostRevision.objects.first().layer_id)  # type: ignore[union-attr]
    assert suppliers.current_unit_cost(layer) == Decimal(150)
    reversal.reverse_document(world.ctx(), key=uuid.uuid4(), document_id=posted_id(first),
                              reason="SYN entered twice")  # fmt: skip
    assert suppliers.current_unit_cost(layer) == Decimal(200)


def test_a_price_off_the_reference_cost_is_a_reviewed_variance(
    supplier_world: SupplierWorld,
) -> None:
    """Gate G06-04: 5 billed at 500 set the reference 100; 5 more at 600 (a fee folded into the
    line) is +100. The maker cannot post it; a second person posts it with the token."""
    world = supplier_world
    line = world.receive("10")
    post_first(world, draft(world, 500, [(line, "5", 500, "")]))
    folded = draft(world, 600, [(line, "5", 600, "")], reference="SYN-INV-002",
                   reason="SYN delivery fee in the line")  # fmt: skip
    found = suppliers.variance(folded)
    assert (found.lines[0].reference, found.lines[0].price_difference) == (Decimal(100), 100)
    assert found.needs_review
    assert found.token == "charges=0;over=0;price=1:+100"  # noqa: S105 (not a secret)
    with pytest.raises(ClinicError) as maker:
        post(world, folded, seen=found.token)
    assert maker.value.code is ErrorCode.FORBIDDEN
    with pytest.raises(ClinicError) as stale:
        post(world, folded, by=world.reviewer, seen="charges=0;over=0")
    assert stale.value.code is ErrorCode.VERSION_CONFLICT
    post(world, folded, by=world.reviewer, seen=found.token)
    match = InvoiceMatch.objects.get(invoice_line__invoice=folded)
    assert (match.reference_unit_cost, match.price_difference_minor) == (Decimal(100), 100)
    assert SupplierInvoice.objects.get(pk=folded.pk).reviewed_by == world.reviewer


def test_the_first_invoice_of_a_receipt_is_a_first_price_a_second_person_accepts(
    supplier_world: SupplierWorld,
) -> None:
    """Gate round 2, Z1: receipts carry no cost, so the first invoice of a delivery has no
    reference to compare with. Its price is a variance: the maker cannot post it alone; a
    second person does, with no typed reason, and the reason recorded is the first price."""
    world = supplier_world
    line = world.receive("10")
    invoice = draft(world, 1_234, [(line, "10", 1_234, "")])
    found = suppliers.variance(invoice)
    assert (found.lines[0].reference, found.needs_review) == (None, True)
    assert found.first_price_only
    assert found.token == "charges=0;over=0;price=1:first"  # noqa: S105 (not a secret)
    with pytest.raises(ClinicError) as maker:
        post(world, invoice, seen=found.token)
    assert maker.value.code is ErrorCode.FORBIDDEN
    post(world, invoice, by=world.reviewer, seen=found.token)
    invoice.refresh_from_db()
    assert invoice.reviewed_by_id == world.reviewer.pk
    assert invoice.mismatch_reason == suppliers.FIRST_PRICE_REASON
    match = InvoiceMatch.objects.get()
    assert (match.reference_unit_cost, match.price_difference_minor) == (None, 0)


def test_a_re_invoice_after_reversal_is_a_first_price_again(
    supplier_world: SupplierWorld,
) -> None:
    """Gate round 2, Z1: reversing the only invoice of a delivery removes its reference, so the
    re-invoice, at any price, is a first price that a second person accepts."""
    world = supplier_world
    line = world.receive("10")
    first = draft(world, 1_000, [(line, "10", 1_000, "")])
    post_first(world, first)
    reversal.reverse_document(world.ctx(), key=uuid.uuid4(), document_id=posted_id(first),
                              reason="SYN wrong price")  # fmt: skip
    again = draft(world, 9_000, [(line, "10", 9_000, "")], reference="SYN-INV-002")
    found = suppliers.variance(again)
    assert found.token == "charges=0;over=0;price=1:first"  # noqa: S105 (not a secret)
    with pytest.raises(ClinicError) as maker:
        post(world, again, seen=found.token)
    assert maker.value.code is ErrorCode.FORBIDDEN
    post(world, again, by=world.reviewer, seen=found.token)
    assert SupplierInvoice.objects.get(pk=again.pk).reviewed_by == world.reviewer


def test_the_database_refuses_a_first_price_posted_without_review(
    supplier_world: SupplierWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Gate round 2, Z1, database half: with the service's review suppressed, the match
    trigger refuses a match with no reference cost on an invoice nobody reviewed."""
    world = supplier_world
    line = world.receive("10")
    invoice = draft(world, 1_000, [(line, "10", 1_000, "")])
    monkeypatch.setattr(suppliers.Variance, "needs_review", property(lambda self: False))
    with pytest.raises(IntegrityError, match="reviewed variance"):
        post(world, invoice)
    assert SupplierInvoice.objects.get(pk=invoice.pk).status == "draft"


def test_a_receipt_line_is_compared_in_total_not_line_by_line(
    supplier_world: SupplierWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Gate round 2, Z2: 2 tablets at 21 set the reference 10.5. Ten lines of 1 tablet at 11
    each round to the reference line by line (1 x 10.5 = 11), but 110 for 10 tablets is 5 over
    the 105 they are worth: a reviewed variance in the service and in the posting trigger."""
    world = supplier_world
    line = world.receive("12")
    post_first(world, draft(world, 21, [(line, "2", 21, "")]))
    split = draft(world, 110, [(line, "1", 11, "")] * 10, reference="SYN-INV-002",
                  reason="SYN split lines")  # fmt: skip
    found = suppliers.variance(split)
    assert [check.price_difference for check in found.lines] == [0] * 10
    assert found.token == (
        "charges=0;over=0;price=1+2+3+4+5+6+7+8+9+10:+5"  # noqa: S105 (not a secret)
    )
    with pytest.raises(ClinicError) as maker:
        post(world, split, seen=found.token)
    assert maker.value.code is ErrorCode.FORBIDDEN
    with transaction.atomic():
        monkeypatch.setattr(suppliers.Variance, "needs_review", property(lambda self: False))
        with pytest.raises(IntegrityError, match="reviewed by a second person"):
            post(world, split)
        monkeypatch.undo()
    post(world, split, by=world.reviewer, seen=found.token)
    assert SupplierInvoice.objects.get(pk=split.pk).reviewed_by == world.reviewer


def test_the_database_refuses_a_match_that_hides_its_price_difference(
    supplier_world: SupplierWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Gate G06-04, database half: with the service's reference suppressed, the match trigger
    measures the reference itself and refuses the misstated match."""
    world = supplier_world
    line = world.receive("10")
    post_first(world, draft(world, 500, [(line, "5", 500, "")]))
    inflated = draft(world, 900, [(line, "5", 900, "")], reference="SYN-INV-002")
    monkeypatch.setattr(suppliers, "unit_value", lambda *args, **kwargs: None)
    with pytest.raises(IntegrityError, match="reference cost"):
        post_first(world, inflated)
    assert SupplierInvoice.objects.get(pk=inflated.pk).status == "draft"


def test_the_database_refuses_an_invoice_inserted_as_posted(
    supplier_world: SupplierWorld,
) -> None:
    """Gate G06-06: the posting checks run on the draft-to-posted update, so a row inserted
    as posted is refused."""
    world = supplier_world
    with transaction.atomic(), pytest.raises(IntegrityError, match="entered as a draft"):
        SupplierInvoice.objects.create(
            supplier=world.supplier, reference="SYN-RAW", reference_key="SYNRAW",
            invoice_date=date(2026, 11, 2), stated_total_minor=1, currency_code="LCU",
            status="posted", created_by=world.clerk, created_at=world.at, updated_at=world.at,
        )  # fmt: skip


def test_the_database_refuses_an_invoice_posted_without_its_matches(
    supplier_world: SupplierWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review R5: with the service's match rows suppressed, the posting trigger still requires
    one match per receipt line, so the over-quantity a match records cannot be skipped."""
    world = supplier_world
    line = world.receive("10")
    invoice = draft(world, 1_000, [(line, "10", 1_000, "")])
    monkeypatch.setattr(InvoiceMatch.objects, "create", lambda **fields: None)
    with pytest.raises(IntegrityError, match="has its match"):
        post_first(world, invoice)
    assert not Obligation.objects.exists()
