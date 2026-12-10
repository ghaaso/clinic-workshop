"""Cash opening cutoff guards (wave board G10-20; D10-40, D07-30).

A cash opening is the account's balance at the end of its cutoff date (here 2 November 2026,
the clock's business date being 3 November). Once it stands, nothing that moves the account may
be dated on or before that date. Every figure, person and account is synthetic (LCU/2).
"""

from __future__ import annotations

import uuid
from datetime import date

import pytest
from django.db import IntegrityError

from clinic.finance import cash
from clinic.finance.cash import ExpenseInput
from clinic.finance.ledger import Entry
from clinic.finance.models import CashAccount, CashClose, CashReceipt, Expense
from clinic.finance.testing import CashWorld, build_cash_world
from clinic.imports.cutoffs import no_reversal_into_an_opening
from clinic.imports.models import CashOpening
from clinic.imports.testing import CUTOFF, ImportWorld, cash_row
from clinic.operations.kernel import Outcome
from clinic.operations.models import PostedDocument
from clinic.operations.reversal import reverse_document
from clinic.operations.testing import SYN_MONEY, lcu, post_reference, random_tag
from clinic.shared.errors import ClinicError

pytestmark = pytest.mark.django_db

DAY_AFTER = date(2026, 11, 3)
ON_OR_BEFORE = ("On or before the opening's cutoff.",)


def open_cash(w: ImportWorld, account: CashAccount, minor: int = 50000) -> CashOpening:
    w.run(
        "cash",
        [cash_row(f"SYN-C-{random_tag()}", account.account.code, f"{minor / 100:.2f}")],
        {"rows": 1, "amount_minor": minor},
    )
    return CashOpening.objects.get(cash_account=account)


@pytest.fixture
def worlds(import_world: ImportWorld) -> tuple[ImportWorld, CashWorld]:
    return import_world, build_cash_world(import_world.at)


def receive(
    c: CashWorld,
    account: CashAccount,
    received_date: date | None = None,
    posting_date: date | None = None,
) -> Outcome:
    return cash.receive_cash(
        c.ctx(), key=uuid.uuid4(), cash_account_id=account.pk, amount=lcu(1000),
        received_date=received_date, posting_date=posting_date,
    )  # fmt: skip


def refused_at_cutoff(error: pytest.ExceptionInfo[ClinicError]) -> None:
    assert "already contains everything up to its cutoff 2026-11-02" in error.value.message


def test_without_an_opening_nothing_changes(worlds: tuple[ImportWorld, CashWorld]) -> None:
    """No opening: a receipt and a close dated on the would-be cutoff post as before."""
    _, c = worlds
    receive(c, c.till, received_date=CUTOFF, posting_date=CUTOFF)
    cash.record_cash_close(
        c.ctx(), key=uuid.uuid4(), cash_account_id=c.till.pk, cutoff_date=CUTOFF,
        counted=lcu(1000), evidence="SYN count sheet",
    )  # fmt: skip
    assert CashReceipt.objects.filter(cash_account=c.till).count() == 1


def test_receipt_on_the_cutoff_is_refused_and_the_day_after_posts(
    worlds: tuple[ImportWorld, CashWorld],
) -> None:
    w, c = worlds
    open_cash(w, c.till)
    with pytest.raises(ClinicError) as by_posting:
        receive(c, c.till, posting_date=CUTOFF, received_date=CUTOFF)
    refused_at_cutoff(by_posting)
    assert dict(by_posting.value.field_errors) == {"received_date": ON_OR_BEFORE}
    # Posted the day after but received on the cutoff: the opening's count already has it.
    with pytest.raises(ClinicError):
        receive(c, c.till, received_date=CUTOFF)
    with pytest.raises(ClinicError):
        receive(c, c.till, received_date=date(2026, 10, 30))
    receive(c, c.till, received_date=DAY_AFTER)
    assert CashReceipt.objects.filter(cash_account=c.till).count() == 1


def test_payments_out_of_the_account_respect_the_cutoff(
    worlds: tuple[ImportWorld, CashWorld],
) -> None:
    """``pay_out`` (S07 expense payments, S06 supplier and S08 pay payments) is guarded."""
    w, c = worlds
    open_cash(w, c.till)
    expense = ExpenseInput(category_id=c.utilities.pk, payee="SYN Power Co", amount=lcu(2000))
    with pytest.raises(ClinicError) as combined:
        cash.post_expense(
            c.ctx(), key=uuid.uuid4(), expense=expense, posting_date=CUTOFF, pay_from=c.till.pk
        )
    refused_at_cutoff(combined)
    posted = cash.post_expense(c.ctx(), key=uuid.uuid4(), expense=expense)
    expense_id = Expense.objects.get(document_id=posted.document_id).pk
    for posting_date in (None, CUTOFF):
        with pytest.raises(ClinicError) as paid:
            cash.pay_expense(
                c.ctx(), key=uuid.uuid4(), expense_id=expense_id, cash_account_id=c.till.pk,
                amount=lcu(2000), paid_date=CUTOFF, posting_date=posting_date,
            )  # fmt: skip
        assert dict(paid.value.field_errors) == {"paid_date": ON_OR_BEFORE}
    cash.pay_expense(
        c.ctx(), key=uuid.uuid4(), expense_id=expense_id, cash_account_id=c.till.pk,
        amount=lcu(2000), paid_date=DAY_AFTER,
    )  # fmt: skip


def test_transfers_are_refused_on_either_side(worlds: tuple[ImportWorld, CashWorld]) -> None:
    w, c = worlds
    open_cash(w, c.till)
    receive(c, c.bank, received_date=CUTOFF, posting_date=CUTOFF)  # the bank has no opening
    for source, target in ((c.till, c.bank), (c.bank, c.till)):
        with pytest.raises(ClinicError) as moved:
            cash.transfer_cash(
                c.ctx(), key=uuid.uuid4(), source_id=source.pk, target_id=target.pk,
                amount=lcu(500), transfer_date=CUTOFF,
            )  # fmt: skip
        refused_at_cutoff(moved)
    cash.transfer_cash(
        c.ctx(), key=uuid.uuid4(), source_id=c.bank.pk, target_id=c.till.pk, amount=lcu(500)
    )


def test_a_close_at_the_cutoff_is_the_opening_and_is_refused(
    worlds: tuple[ImportWorld, CashWorld],
) -> None:
    w, c = worlds
    open_cash(w, c.till)
    for cutoff in (CUTOFF, date(2026, 11, 1)):
        with pytest.raises(ClinicError) as closed:
            cash.record_cash_close(
                c.ctx(), key=uuid.uuid4(), cash_account_id=c.till.pk, cutoff_date=cutoff,
                counted=lcu(50000), evidence="SYN count sheet",
            )  # fmt: skip
        assert dict(closed.value.field_errors) == {"cutoff_date": ON_OR_BEFORE}
    cash.record_cash_close(
        c.ctx(), key=uuid.uuid4(), cash_account_id=c.till.pk, cutoff_date=DAY_AFTER,
        counted=lcu(50000), evidence="SYN count sheet",
    )  # fmt: skip
    assert CashClose.objects.filter(cash_account=c.till).count() == 1


def test_a_correction_dated_on_the_cutoff_is_refused(
    worlds: tuple[ImportWorld, CashWorld],
) -> None:
    w, c = worlds
    open_cash(w, c.till)
    recorded = cash.record_cash_close(
        c.ctx(), key=uuid.uuid4(), cash_account_id=c.till.pk, cutoff_date=DAY_AFTER,
        counted=lcu(49000), evidence="SYN count sheet",
    )  # fmt: skip
    close_id = recorded.result["close_id"]
    cash.review_cash_close(c.reviewer_ctx(), key=uuid.uuid4(), close_id=close_id)
    with pytest.raises(ClinicError) as corrected:
        cash.correct_cash(
            c.reviewer_ctx(), key=uuid.uuid4(), close_id=close_id, amount=lcu(1000),
            reason="SYN shortfall", source="SYN count sheet", posting_date=CUTOFF,
        )  # fmt: skip
    refused_at_cutoff(corrected)
    cash.correct_cash(
        c.reviewer_ctx(), key=uuid.uuid4(), close_id=close_id, amount=lcu(1000),
        reason="SYN shortfall", source="SYN count sheet",
    )  # fmt: skip


def test_posting_first_then_the_opening_is_refused_by_the_first_record_rule(
    worlds: tuple[ImportWorld, CashWorld],
) -> None:
    """The other order is S10's rule (D10-13): the opening must be the account's first record."""
    w, c = worlds
    receive(c, c.till, received_date=DAY_AFTER)
    batch = w.stage("cash", [cash_row("SYN-C1", c.till.account.code, "500.00")])
    assert w.validate(batch) == {"rejected": 1}
    assert not CashOpening.objects.filter(cash_account=c.till).exists()


def test_reversing_the_opening_lifts_the_guard(worlds: tuple[ImportWorld, CashWorld]) -> None:
    w, c = worlds
    opening = open_cash(w, c.till)
    reverse_document(
        w.ctx(w.second_reviewer), key=uuid.uuid4(), document_id=opening.document_id,
        reason="SYN wrong file",
    )  # fmt: skip
    receive(c, c.till, received_date=CUTOFF, posting_date=CUTOFF)
    assert CashReceipt.objects.filter(cash_account=c.till).count() == 1


def test_reversing_a_posting_after_the_cutoff_is_not_refused(
    worlds: tuple[ImportWorld, CashWorld],
) -> None:
    w, c = worlds
    open_cash(w, c.till)
    posted = receive(c, c.till, received_date=DAY_AFTER)
    reverse_document(
        c.ctx(), key=uuid.uuid4(), document_id=posted.document_id, reason="SYN duplicate"
    )


def test_the_reversal_check_refuses_a_reversal_dated_on_the_cutoff(
    worlds: tuple[ImportWorld, CashWorld],
) -> None:
    """A reversal is dated on its own day. The services cannot leave a document on the account
    that a reversal on or before the cutoff would undo (the opening is the first record, and
    nothing dated on or before the cutoff posts afterwards), so the registered check is called
    directly with a context on the cutoff day; the opening's own reversal is never refused."""
    w, c = worlds
    opening = open_cash(w, c.till)
    posted = receive(c, c.till, received_date=DAY_AFTER)
    on_cutoff = c.ctx(at=w.at.replace(day=2))
    with pytest.raises(ClinicError) as reversed_:
        no_reversal_into_an_opening(on_cutoff, PostedDocument.objects.get(pk=posted.document_id))
    refused_at_cutoff(reversed_)
    no_reversal_into_an_opening(on_cutoff, PostedDocument.objects.get(pk=opening.document_id))


def test_the_database_refuses_a_line_dated_on_the_cutoff(
    worlds: tuple[ImportWorld, CashWorld],
) -> None:
    """Around the services (S02's reference poster writes journals through the ledger only):
    the trigger on journal lines refuses a cash line dated on or before the cutoff."""
    w, c = worlds
    open_cash(w, c.till)
    control = c.controls["unclassified_receipt_control"]
    with pytest.raises(IntegrityError, match="cash opening of this account already contains"):
        post_reference(
            w.ctx(), uuid.uuid4(), doc_type=SYN_MONEY, capability="invoice.post",
            posting_date=CUTOFF,
            entries=[Entry(c.till.account, debit=lcu(100)), Entry(control, credit=lcu(100))],
        )  # fmt: skip
    post_reference(
        w.ctx(), uuid.uuid4(), doc_type=SYN_MONEY, capability="invoice.post",
        entries=[Entry(c.till.account, debit=lcu(100)), Entry(control, credit=lcu(100))],
    )  # fmt: skip
