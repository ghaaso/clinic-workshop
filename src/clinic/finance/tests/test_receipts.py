"""S07 cash receipts: actual cash linked to an external reference, the unclassified case and
its later classification (T10, T18). Amounts are LCU/2 minor units written out by hand."""

from __future__ import annotations

import uuid
from datetime import timedelta

import pytest

from clinic.finance import cash
from clinic.finance.models import CashReceipt, JournalLine, ReceiptClassification
from clinic.finance.testing import CashWorld, make_person
from clinic.finance.tests.test_expenses import net
from clinic.operations import periods
from clinic.operations.kernel import Outcome
from clinic.operations.models import AuditEvent, PostedDocument
from clinic.operations.reversal import reverse_document
from clinic.operations.testing import context_for, lcu
from clinic.shared.errors import ClinicError, ErrorCode

pytestmark = pytest.mark.django_db


def receive(
    world: CashWorld, minor: int, source: str = "", reference: str = "", **kw: object
) -> Outcome:
    return cash.receive_cash(
        world.ctx(),
        key=uuid.uuid4(),
        cash_account_id=kw.pop("account", world.till.pk),  # type: ignore[arg-type]
        amount=lcu(minor),
        reference_source=source,
        reference=reference,
        **kw,  # type: ignore[arg-type]
    )


def test_a_bill_referenced_receipt_is_a_recorded_sales_receipt(cash_world: CashWorld) -> None:
    outcome = receive(cash_world, 8_500, "bill_book", "SYN-BB-0007")
    row = CashReceipt.objects.get(document_id=outcome.document_id)
    assert (row.classification, row.reference, row.reference_key) == (
        "sales",
        "SYN-BB-0007",
        "syn-bb-0007",
    )
    assert outcome.document_number.startswith("CSR-")
    assert net(cash_world.till.account) == 8_500
    assert net(cash_world.controls["sales_receipt_control"]) == -8_500
    assert net(cash_world.controls["unclassified_receipt_control"]) == 0
    # No receivable and no stock: the journal touches only cash and the sales control.
    accounts = {
        line.account.category
        for line in JournalLine.objects.filter(journal__document_id=outcome.document_id)
    }
    assert accounts == {"cash", "sales_receipt_control"}


def test_a_receipt_nobody_can_classify_is_recorded_as_unclassified(cash_world: CashWorld) -> None:
    no_reference = receive(cash_world, 500)
    with_slip = receive(cash_world, 300, "slip", "SYN-SLIP-12")
    for outcome in (no_reference, with_slip):
        row = CashReceipt.objects.get(document_id=outcome.document_id)
        assert row.classification == "unclassified"
        assert cash.current_class(row) == "unclassified"
    assert net(cash_world.controls["unclassified_receipt_control"]) == -800
    assert net(cash_world.till.account) == 800


def test_the_same_external_reference_cannot_be_received_twice(cash_world: CashWorld) -> None:
    first = receive(cash_world, 1_000, "bill_book", "SYN-BB-0100")
    for reference in ("SYN-BB-0100", "  syn-bb-0100 "):
        with pytest.raises(ClinicError) as duplicate:
            receive(cash_world, 1_000, "bill_book", reference)
        assert duplicate.value.code is ErrorCode.INVALID_VALUE
        assert first.document_number in duplicate.value.message
    # Another account does not make it a different receipt.
    with pytest.raises(ClinicError):
        receive(cash_world, 1_000, "bill_book", "SYN-BB-0100", account=cash_world.bank.pk)
    # The same text from another source is another reference.
    receive(cash_world, 1_000, "external_system", "SYN-BB-0100")
    assert CashReceipt.objects.count() == 2
    # Once the first is reversed, the reference can be received (corrected) again.
    reverse_document(
        cash_world.ctx(), key=uuid.uuid4(), document_id=first.document_id, reason="SYN amount"
    )
    receive(cash_world, 950, "bill_book", "SYN-BB-0100")


def test_a_reference_needs_its_type_and_a_type_needs_its_reference(cash_world: CashWorld) -> None:
    for source, reference in (("bill_book", ""), ("", "SYN-BB-1")):
        with pytest.raises(ClinicError) as refused:
            receive(cash_world, 10, source, reference)
        assert refused.value.code is ErrorCode.INVALID_VALUE
    assert not CashReceipt.objects.exists()


def test_classifying_moves_control_balances_without_moving_cash(cash_world: CashWorld) -> None:
    outcome = receive(cash_world, 2_000)
    receipt = CashReceipt.objects.get(document_id=outcome.document_id)
    till_before = net(cash_world.till.account)
    classified = cash.classify_receipt(
        cash_world.ctx(),
        key=uuid.uuid4(),
        receipt_id=receipt.pk,
        reference_source="bill_book",
        reference="SYN-BB-0200",
        reason="SYN bill found in the book",
    )
    assert classified.document_number.startswith("CRC-")
    assert cash.current_class(receipt) == "sales"
    assert net(cash_world.till.account) == till_before
    assert net(cash_world.controls["unclassified_receipt_control"]) == 0
    assert net(cash_world.controls["sales_receipt_control"]) == -2_000
    # Classified once: a second classification is a conflict.
    with pytest.raises(ClinicError) as again:
        cash.classify_receipt(
            cash_world.ctx(),
            key=uuid.uuid4(),
            receipt_id=receipt.pk,
            reference_source="bill_book",
            reference="SYN-BB-0201",
            reason="SYN second try",
        )
    assert again.value.code is ErrorCode.VERSION_CONFLICT
    # The classification's reference is taken for later receipts too.
    with pytest.raises(ClinicError):
        receive(cash_world, 2_000, "bill_book", "SYN-BB-0200")
    # The receipt cannot be reversed while classified; the classification can.
    with pytest.raises(ClinicError) as blocked:
        reverse_document(
            cash_world.ctx(), key=uuid.uuid4(), document_id=receipt.document_id, reason="SYN"
        )
    assert blocked.value.code is ErrorCode.DEPENDENT_POSTINGS
    reverse_document(
        cash_world.ctx(), key=uuid.uuid4(), document_id=classified.document_id, reason="SYN"
    )
    assert cash.current_class(receipt) == "unclassified"
    assert net(cash_world.controls["unclassified_receipt_control"]) == -2_000
    assert ReceiptClassification.objects.count() == 1  # history kept


def test_a_sales_receipt_is_not_classified_again(cash_world: CashWorld) -> None:
    outcome = receive(cash_world, 100, "bill_book", "SYN-BB-0300")
    receipt = CashReceipt.objects.get(document_id=outcome.document_id)
    with pytest.raises(ClinicError) as refused:
        cash.classify_receipt(
            cash_world.ctx(),
            key=uuid.uuid4(),
            receipt_id=receipt.pk,
            reference_source="bill_book",
            reference="SYN-BB-0301",
            reason="SYN",
        )
    assert refused.value.code is ErrorCode.VERSION_CONFLICT


def test_reversing_a_receipt_whose_cash_was_spent_is_refused(cash_world: CashWorld) -> None:
    outcome = receive(cash_world, 500, "bill_book", "SYN-BB-0400")
    cash.transfer_cash(
        cash_world.ctx(),
        key=uuid.uuid4(),
        source_id=cash_world.till.pk,
        target_id=cash_world.bank.pk,
        amount=lcu(400),
    )
    with pytest.raises(ClinicError) as refused:
        reverse_document(
            cash_world.ctx(), key=uuid.uuid4(), document_id=outcome.document_id, reason="SYN"
        )
    assert refused.value.code is ErrorCode.INVALID_VALUE
    assert "less than nothing" in refused.value.message
    assert not PostedDocument.objects.filter(reversal_of_id=outcome.document_id).exists()


def test_receiving_needs_money_receive(cash_world: CashWorld) -> None:
    payer = make_person("syn-payer", ["money.pay"], cash_world.at)
    with pytest.raises(ClinicError) as refused:
        cash.receive_cash(
            context_for(payer, cash_world.at),
            key=uuid.uuid4(),
            cash_account_id=cash_world.till.pk,
            amount=lcu(10),
        )
    assert refused.value.code is ErrorCode.FORBIDDEN
    assert AuditEvent.objects.filter(action="finance.cash_receipt.post", outcome="denied").exists()


def test_receipts_and_classifications_in_a_closed_period_are_refused(cash_world: CashWorld) -> None:
    outcome = receive(cash_world, 700)
    receipt = CashReceipt.objects.get(document_id=outcome.document_id)
    yesterday = cash_world.at.date() - timedelta(days=1)
    periods.close_period(cash_world.ctx().authority, through=yesterday, reason="SYN day end")
    with pytest.raises(ClinicError) as closed:
        receive(cash_world, 700, posting_date=yesterday)
    assert closed.value.code is ErrorCode.PERIOD_CLOSED
    with pytest.raises(ClinicError) as closed_classification:
        cash.classify_receipt(
            cash_world.ctx(),
            key=uuid.uuid4(),
            receipt_id=receipt.pk,
            reference_source="bill_book",
            reference="SYN-BB-0500",
            reason="SYN",
            posting_date=yesterday,
        )
    assert closed_classification.value.code is ErrorCode.PERIOD_CLOSED
    # Received yesterday, recorded today: the event date is kept.
    late = receive(cash_world, 700, received_date=yesterday)
    row = CashReceipt.objects.get(document_id=late.document_id)
    assert row.received_date == yesterday
    assert PostedDocument.objects.get(pk=late.document_id).posting_date == cash_world.at.date()


def test_a_reference_longer_than_its_column_is_refused_not_cut(cash_world: CashWorld) -> None:
    """Gate G07-09: 65 characters, or 64 that case folding lengthens (``ß`` to ``ss``), are
    refused as a field error; two references sharing their first 64 characters stay apart."""
    for text in ("SYN-" + "9" * 61, "ß" * 64):
        with pytest.raises(ClinicError) as refused:
            receive(cash_world, 100, source="bill_book", reference=text)
        assert refused.value.code is ErrorCode.INVALID_VALUE
        assert dict(refused.value.field_errors or {}).keys() == {"reference"}
    with pytest.raises(ClinicError):
        cash.post_expense(
            cash_world.ctx(),
            key=uuid.uuid4(),
            expense=cash.ExpenseInput(cash_world.utilities.pk, "ß" * 61, lcu(100)),
        )
    receive(cash_world, 100, source="bill_book", reference="SYN-" + "1" * 60)
    receive(cash_world, 100, source="bill_book", reference="SYN-" + "1" * 59 + "2")
    assert CashReceipt.objects.count() == 2


def test_a_retry_with_a_blank_date_replays_after_midnight(cash_world: CashWorld) -> None:
    """Gate G07-12: the payload holds the date as entered, so a blank received date resolved
    to yesterday's business date still replays today instead of conflicting."""
    key = uuid.uuid4()
    first = cash.receive_cash(cash_world.ctx(), key=key, cash_account_id=cash_world.till.pk,
                              amount=lcu(500))  # fmt: skip
    later = cash_world.at + timedelta(days=1)
    again = cash.receive_cash(cash_world.ctx(at=later), key=key,
                              cash_account_id=cash_world.till.pk, amount=lcu(500))  # fmt: skip
    assert again.replayed and again.document_id == first.document_id
    assert CashReceipt.objects.count() == 1


def test_reversing_a_salary_account_classification_needs_cash_full(cash_world: CashWorld) -> None:
    """Gate G07-10: the classification's lines sit on control accounts, but it classifies cash
    in a salary-paying account, so its reversal needs cash.full as posting it did."""
    payroll = cash.open_cash_account(cash_world.ctx().authority, code="SYN-PAYROLL",
                                     name="SYN Payroll Account", kind="bank",
                                     pays_salaries=True)  # fmt: skip
    outcome = cash.receive_cash(cash_world.ctx(), key=uuid.uuid4(), cash_account_id=payroll.pk,
                                amount=lcu(800))  # fmt: skip
    receipt = CashReceipt.objects.get(document_id=outcome.document_id)
    classified = cash.classify_receipt(cash_world.ctx(), key=uuid.uuid4(), receipt_id=receipt.pk,
                                       reference_source="bill_book", reference="SYN-BB-PAY",
                                       reason="SYN found")  # fmt: skip
    document = PostedDocument.objects.get(pk=classified.document_id)
    assert document.classification == "restricted"
    held = ["money.receive", "audit.read", "payroll.read"]
    person = context_for(make_person("syn-receiver", held, cash_world.at), cash_world.at)
    with pytest.raises(ClinicError) as refused:
        reverse_document(person, key=uuid.uuid4(), document_id=document.pk, reason="SYN")
    assert refused.value.code is ErrorCode.FORBIDDEN
    assert cash.current_class(receipt) == "sales"
