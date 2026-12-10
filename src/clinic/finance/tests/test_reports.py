"""S07 reads: cash positions with period filters, the Money figures and the repeatable
control-account reconciliation (T10, T18). Amounts are LCU/2 minor units written out by hand."""

from __future__ import annotations

import uuid

import pytest

from clinic.finance import cash, ledger, reports
from clinic.finance.cash import ExpenseInput
from clinic.finance.ledger import Entry
from clinic.finance.models import CashReceipt, Expense
from clinic.finance.testing import CashWorld
from clinic.finance.tests.test_cash_close import TODAY, YESTERDAY, close, review
from clinic.operations.kernel import Posting, run_command
from clinic.operations.reversal import reverse_document
from clinic.operations.testing import lcu, random_tag

pytestmark = pytest.mark.django_db


def receive(world: CashWorld, minor: int, source: str = "bill_book", **kw: object) -> uuid.UUID:
    outcome = cash.receive_cash(
        world.ctx(),
        key=uuid.uuid4(),
        cash_account_id=world.till.pk,
        amount=lcu(minor),
        reference_source=source,
        reference=f"SYN-BB-{random_tag(8)}" if source else "",
        **kw,  # type: ignore[arg-type]
    )
    return CashReceipt.objects.get(document_id=outcome.document_id).pk


def mixed_month(world: CashWorld) -> None:
    """Yesterday: sales 2,000.00, unclassified 150.00, an expense of 400.00 accrued. Today: half
    of it paid, a combined 120.00 expense, the unclassified receipt classified, a classification
    reversed, 500.00 moved to the bank, a short close reviewed and half corrected."""
    receive(world, 200_000, posting_date=YESTERDAY, received_date=YESTERDAY)
    unclassified = receive(world, 15_000, "", posting_date=YESTERDAY, received_date=YESTERDAY)
    other = receive(world, 2_500, "")
    accrued = cash.post_expense(
        world.ctx(),
        key=uuid.uuid4(),
        expense=ExpenseInput(world.utilities.pk, "SYN Power Company", lcu(40_000)),
        posting_date=YESTERDAY,
    )
    expense = Expense.objects.get(document_id=accrued.document_id)
    cash.pay_expense(
        world.ctx(),
        key=uuid.uuid4(),
        expense_id=expense.pk,
        cash_account_id=world.till.pk,
        amount=lcu(20_000),
    )
    cash.post_expense(
        world.ctx(),
        key=uuid.uuid4(),
        expense=ExpenseInput(world.cleaning.pk, "SYN Cleaners", lcu(12_000)),
        pay_from=world.till.pk,
    )
    cash.classify_receipt(
        world.ctx(),
        key=uuid.uuid4(),
        receipt_id=unclassified,
        reference_source="external_system",
        reference="SYN-EXT-1",
        reason="SYN found in the patient-entry system",
    )
    second = cash.classify_receipt(
        world.ctx(),
        key=uuid.uuid4(),
        receipt_id=other,
        reference_source="bill_book",
        reference="SYN-BB-OTHER",
        reason="SYN",
    )
    reverse_document(world.ctx(), key=uuid.uuid4(), document_id=second.document_id, reason="SYN")
    cash.transfer_cash(
        world.ctx(),
        key=uuid.uuid4(),
        source_id=world.till.pk,
        target_id=world.bank.pk,
        amount=lcu(50_000),
    )
    # Till: 200,000 + 15,000 + 2,500 - 20,000 - 12,000 - 50,000 = 135,500; counted 135,000.
    outcome = close(world, 135_000)
    review(world, outcome.result["close_id"])
    cash.correct_cash(
        world.reviewer_ctx(),
        key=uuid.uuid4(),
        close_id=outcome.result["close_id"],
        amount=lcu(250),
        reason="SYN half explained",
        source="SYN-SLIP-9",
    )


def test_positions_split_cash_in_out_and_transfers_by_period(cash_world: CashWorld) -> None:
    mixed_month(cash_world)
    today = reports.cash_position(cash_world.till, TODAY, TODAY)
    assert today.opening == 215_000  # yesterday's receipts
    assert (today.cash_in, today.cash_out) == (2_500, 20_000 + 12_000 + 250)
    assert (today.transfers_in, today.transfers_out) == (0, 50_000)
    assert today.closing == 135_250 == cash.recorded_balance(cash_world.till)
    yesterday = reports.cash_position(cash_world.till, YESTERDAY, YESTERDAY)
    assert (yesterday.opening, yesterday.cash_in, yesterday.closing) == (0, 215_000, 215_000)
    both = reports.cash_position(cash_world.till, YESTERDAY, TODAY)
    assert both.closing == today.closing and both.opening == 0
    bank = reports.cash_position(cash_world.bank, YESTERDAY, TODAY)
    assert (bank.cash_in, bank.transfers_in, bank.closing) == (0, 50_000, 50_000)


def test_the_control_reconciliation_ties_after_a_mixed_month(cash_world: CashWorld) -> None:
    mixed_month(cash_world)
    rows = reports.control_reconciliation(cash_world.ctx().authority, TODAY)
    assert all(row.difference == 0 for row in rows), rows
    by_name = {row.name: row for row in rows}
    assert by_name["Expense payable"].journal == 20_000  # 400.00 accrued, 200.00 paid
    assert by_name["Unclassified receipts"].journal == 2_500  # classification reversed
    assert by_name["Recorded sales receipts"].journal == 215_000
    assert by_name["Authorized corrections"].journal == -250
    assert by_name[cash_world.till.account.name].journal == 135_250


def test_the_reconciliation_for_a_date_repeats_however_much_is_posted_later(
    cash_world: CashWorld,
) -> None:
    receive(cash_world, 10_000, posting_date=YESTERDAY, received_date=YESTERDAY)
    authority = cash_world.ctx().authority
    before = reports.control_reconciliation(authority, YESTERDAY)
    # Everything below is posted today: it changes today's answer, never yesterday's.
    receive(cash_world, 2_000, "")
    cash.post_expense(
        cash_world.ctx(),
        key=uuid.uuid4(),
        expense=ExpenseInput(cash_world.utilities.pk, "SYN Power Company", lcu(3_000)),
        pay_from=cash_world.till.pk,
    )
    cash.transfer_cash(
        cash_world.ctx(),
        key=uuid.uuid4(),
        source_id=cash_world.till.pk,
        target_id=cash_world.bank.pk,
        amount=lcu(1_000),
    )
    assert reports.control_reconciliation(authority, YESTERDAY) == before
    assert reports.control_reconciliation(authority, TODAY) != before


def test_a_journal_posted_around_the_typed_records_shows_as_a_difference(
    cash_world: CashWorld,
) -> None:
    receive(cash_world, 1_000)
    opening = ledger.create_account(
        cash_world.ctx().authority,
        code="SYN-OPEN",
        name="SYN Opening",
        category="opening_control",
    )

    def body(posting: Posting) -> dict[str, str]:
        document = posting.open_document(
            cash.TRANSFER, source_kind="syn", source_id=uuid.uuid4(), reason="SYN"
        )
        ledger.post_journal(
            posting,
            document,
            purpose="syn",
            entries=[
                Entry(cash_world.till.account, debit=lcu(700)),
                Entry(opening, credit=lcu(700)),
            ],
        )
        return {}

    run_command(
        cash_world.ctx(),
        operation="syn.around",
        key=uuid.uuid4(),
        payload={},
        capabilities=("cash.close",),
        classification="finance",
        body=body,
    )
    rows = {r.name: r for r in reports.control_reconciliation(cash_world.ctx().authority, TODAY)}
    assert rows[cash_world.till.account.name].difference == 700


def test_the_money_figures_follow_the_period(cash_world: CashWorld) -> None:
    mixed_month(cash_world)
    authority = cash_world.ctx().authority
    today = reports.money_summary(authority, TODAY, TODAY)
    assert today.expenses_accrued == 12_000
    assert (today.expenses_open_count, today.expenses_open_due) == (1, 20_000)
    assert today.receipts_in_period == 2_500
    assert (today.unclassified_count, today.unclassified_total) == (1, 2_500)
    assert (today.transfers_count, today.closes_count, today.awaiting_review_count) == (1, 1, 0)
    both = reports.money_summary(authority, YESTERDAY, TODAY)
    assert both.expenses_accrued == 52_000 and both.receipts_in_period == 217_500


def test_a_salary_paying_account_is_left_out_without_cash_full(cash_world: CashWorld) -> None:
    from clinic.finance.testing import make_person
    from clinic.operations.testing import context_for

    payroll = cash.open_cash_account(
        cash_world.ctx().authority,
        code="SYN-PAYROLL",
        name="SYN Payroll Account",
        kind="bank",
        pays_salaries=True,
    )
    viewer = make_person("syn-viewer", ["report.finance", "audit.read"], cash_world.at)
    authority = context_for(viewer, cash_world.at).authority
    names = [row.name for row in reports.control_reconciliation(authority, TODAY)]
    assert payroll.account.name not in names
    assert cash_world.till.account.name in names
    # Review finding F4: controls that mix every cash account would reveal it by difference.
    assert "Authorized corrections" not in names and "Unclassified receipts" not in names
    full = [row.name for row in reports.control_reconciliation(cash_world.ctx().authority, TODAY)]
    assert payroll.account.name in full and "Authorized corrections" in full
