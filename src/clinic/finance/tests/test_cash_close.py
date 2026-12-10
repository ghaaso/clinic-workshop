"""S07 cash close: expected from the posted journal, counted entered independently, variance
shown and never posted, review by a second person, authorized correction (T10, T18).

Expected amounts are worked out by hand from the postings each test makes.
"""

from __future__ import annotations

import uuid
from datetime import date, timedelta
from typing import Any

import pytest
from django.db import IntegrityError

from clinic.finance import cash, reports
from clinic.finance.cash import ExpenseInput
from clinic.finance.models import (
    CashClose,
    CashCloseReview,
    CashCorrection,
    Journal,
)
from clinic.finance.testing import CASH_CAPABILITIES, CashWorld, make_person
from clinic.finance.tests.test_expenses import net
from clinic.inventory.models import StockBalance, StockLayer, StockMovement
from clinic.operations import periods
from clinic.operations.kernel import CommandContext, Outcome, Posting, run_command
from clinic.operations.models import AuditEvent, PostedDocument
from clinic.operations.reversal import reverse_document
from clinic.operations.testing import context_for, lcu, random_tag
from clinic.shared.errors import ClinicError, ErrorCode

pytestmark = pytest.mark.django_db

TODAY = date(2026, 11, 3)  # the frozen clock's business date (UTC)
YESTERDAY = TODAY - timedelta(days=1)


def receive(world: CashWorld, minor: int, **kwargs: object) -> None:
    cash.receive_cash(
        world.ctx(),
        key=uuid.uuid4(),
        cash_account_id=world.till.pk,
        amount=lcu(minor),
        reference_source="bill_book",
        reference=f"SYN-BB-{random_tag(8)}",
        **kwargs,  # type: ignore[arg-type]
    )


def close(world: CashWorld, counted: int, cutoff: date = TODAY, **kwargs: object) -> Outcome:
    return cash.record_cash_close(
        kwargs.pop("ctx", world.ctx()),  # type: ignore[arg-type]
        key=uuid.uuid4(),
        cash_account_id=kwargs.pop("account", world.till.pk),  # type: ignore[arg-type]
        cutoff_date=cutoff,
        counted=lcu(counted),
        evidence="SYN-COUNT-SHEET-1",
        **kwargs,  # type: ignore[arg-type]
    )


def review(world: CashWorld, close_id: uuid.UUID | str) -> None:
    cash.review_cash_close(world.reviewer_ctx(), key=uuid.uuid4(), close_id=close_id, note="SYN ok")


def busy_yesterday(world: CashWorld) -> None:
    """Receipts 1,000.00 and 300.00 yesterday: expected through yesterday 130,000."""
    receive(world, 100_000, posting_date=YESTERDAY, received_date=YESTERDAY)
    receive(world, 30_000, posting_date=YESTERDAY, received_date=YESTERDAY)


def busy_today(world: CashWorld) -> None:
    """Today a receipt of 50.00, an expense of 300.00 paid from the till and 200.00 moved to
    the bank: expected through today 130,000 + 5,000 - 30,000 - 20,000 = 85,000."""
    receive(world, 5_000)
    cash.post_expense(
        world.ctx(),
        key=uuid.uuid4(),
        expense=ExpenseInput(world.utilities.pk, "SYN Power Company", lcu(30_000)),
        pay_from=world.till.pk,
    )
    cash.transfer_cash(
        world.ctx(),
        key=uuid.uuid4(),
        source_id=world.till.pk,
        target_id=world.bank.pk,
        amount=lcu(20_000),
    )


def test_expected_ties_to_the_posted_journal_through_the_cutoff(cash_world: CashWorld) -> None:
    busy_yesterday(cash_world)
    yesterday = close(cash_world, 130_000, YESTERDAY)
    busy_today(cash_world)
    today = close(cash_world, 84_500)
    assert yesterday.result["expected_minor"] == 130_000
    assert yesterday.result["variance_minor"] == 0
    assert today.result["expected_minor"] == 85_000
    assert today.result["variance_minor"] == -500  # counted 845.00 against 850.00: short 5.00
    assert today.result["expected_minor"] == net(cash_world.till.account)
    row = CashClose.objects.get(document_id=today.document_id)
    assert (row.expected_minor, row.counted_minor, row.variance_minor) == (85_000, 84_500, -500)
    assert today.document_number.startswith("CCL-")


def test_counted_cash_is_what_was_entered_never_the_journal(cash_world: CashWorld) -> None:
    receive(cash_world, 10_000)
    first = close(cash_world, 0)
    second = close(cash_world, 99_999, account=cash_world.bank.pk)
    assert first.result["counted_minor"] == 0 and first.result["variance_minor"] == -10_000
    assert second.result["expected_minor"] == 0 and second.result["counted_minor"] == 99_999
    with pytest.raises(ClinicError) as negative:
        close(cash_world, -1, YESTERDAY)
    assert negative.value.code is ErrorCode.INVALID_VALUE


def test_a_variance_changes_no_cash_and_no_stock(cash_world: CashWorld) -> None:
    receive(cash_world, 10_000)
    stock_before = (
        StockMovement.objects.count(),
        StockLayer.objects.count(),
        StockBalance.objects.count(),
    )
    journals_before = Journal.objects.count()
    outcome = close(cash_world, 9_000)
    review(cash_world, outcome.result["close_id"])
    assert outcome.result["variance_minor"] == -1_000
    assert net(cash_world.till.account) == 10_000  # no automatic adjustment
    assert Journal.objects.count() == journals_before  # a close and its review post no journal
    assert (
        StockMovement.objects.count(),
        StockLayer.objects.count(),
        StockBalance.objects.count(),
    ) == stock_before
    events = AuditEvent.objects.filter(operation_key=outcome.key)
    assert {event.classification for event in events} == {"finance"}


def test_one_close_per_account_and_cutoff(cash_world: CashWorld) -> None:
    close(cash_world, 0)
    with pytest.raises(ClinicError) as again:
        close(cash_world, 0)
    assert again.value.code is ErrorCode.VERSION_CONFLICT
    close(cash_world, 0, account=cash_world.bank.pk)
    with pytest.raises(ClinicError) as future:
        close(cash_world, 0, TODAY + timedelta(days=1))
    assert future.value.code is ErrorCode.INVALID_VALUE


def test_maker_and_reviewer_stay_separate(cash_world: CashWorld) -> None:
    outcome = close(cash_world, 0)
    with pytest.raises(ClinicError) as own:
        cash.review_cash_close(
            cash_world.ctx(), key=uuid.uuid4(), close_id=outcome.result["close_id"]
        )
    assert own.value.code is ErrorCode.INVALID_VALUE
    assert "Maker and reviewer" in own.value.message
    review(cash_world, outcome.result["close_id"])
    with pytest.raises(ClinicError) as twice:
        review(cash_world, outcome.result["close_id"])
    assert twice.value.code is ErrorCode.VERSION_CONFLICT
    assert CashCloseReview.objects.count() == 1


def test_an_authorized_correction_carries_reason_and_source(cash_world: CashWorld) -> None:
    receive(cash_world, 10_000)
    outcome = close(cash_world, 9_400)  # short 6.00
    close_id = outcome.result["close_id"]

    def correct(minor: int, **kwargs: object) -> Outcome:
        return cash.correct_cash(
            cash_world.reviewer_ctx(),
            key=uuid.uuid4(),
            close_id=close_id,
            amount=lcu(minor),
            reason=str(kwargs.pop("reason", "SYN counted twice by the reviewer")),
            source=str(kwargs.pop("source", "SYN-RECOUNT-SHEET-2")),
            **kwargs,  # type: ignore[arg-type]
        )

    with pytest.raises(ClinicError) as unreviewed:
        correct(600)
    assert unreviewed.value.code is ErrorCode.INVALID_VALUE
    review(cash_world, close_id)
    with pytest.raises(ClinicError, match="Maker and corrector"):
        cash.correct_cash(
            cash_world.ctx(),  # the person who recorded the close
            key=uuid.uuid4(),
            close_id=close_id,
            amount=lcu(600),
            reason="SYN",
            source="SYN-SHEET",
        )
    for bad in ({"reason": " "}, {"source": ""}):
        with pytest.raises(ClinicError):
            correct(100, **bad)
    with pytest.raises(ClinicError) as beyond:
        correct(601)
    assert beyond.value.code is ErrorCode.INVALID_VALUE
    first = correct(400)
    second = correct(200)
    with pytest.raises(ClinicError):
        correct(1)  # nothing is left to correct
    rows = list(CashCorrection.objects.order_by("amount_minor"))
    assert [row.amount_minor for row in rows] == [-400, -200]
    assert {(row.reason, row.source) for row in rows} == {
        ("SYN counted twice by the reviewer", "SYN-RECOUNT-SHEET-2")
    }
    assert net(cash_world.till.account) == 9_400  # recorded cash now agrees with the count
    assert net(cash_world.controls["correction_control"]) == 600
    # The close itself never changes.
    row = CashClose.objects.get(pk=close_id)
    assert (row.expected_minor, row.counted_minor, row.variance_minor) == (10_000, 9_400, -600)
    assert first.document_number.startswith("CCO-")
    document = PostedDocument.objects.get(pk=second.document_id)
    assert document.reason == "SYN counted twice by the reviewer"
    # Reversing a correction frees that part of the variance again.
    reverse_document(
        cash_world.ctx(), key=uuid.uuid4(), document_id=second.document_id, reason="SYN undo"
    )
    assert cash.corrected_so_far(row) == -400
    correct(200)


def corrector(
    world: CashWorld, close_id: object, minor: int, ctx: CommandContext | None = None, **kw: Any
) -> Outcome:
    return cash.correct_cash(
        ctx or world.reviewer_ctx(),
        key=uuid.uuid4(),
        close_id=close_id,  # type: ignore[arg-type]
        amount=lcu(minor),
        reason="SYN shortfall",
        source="SYN-SHEET",
        **kw,
    )


def row(close_id: str) -> CashClose:
    return CashClose.objects.get(pk=close_id)


def test_a_later_close_correction_does_not_reopen_an_earlier_close(cash_world: CashWorld) -> None:
    """Gate G07-01: close A agreed with the journal, close B was 6.00 short and corrected. A
    has nothing to correct and is replaced by B; nothing ping-pongs between them."""
    receive(cash_world, 10_000, posting_date=YESTERDAY, received_date=YESTERDAY)
    earlier = close(cash_world, 10_000, YESTERDAY).result["close_id"]
    review(cash_world, earlier)
    later = close(cash_world, 9_400).result["close_id"]
    review(cash_world, later)
    corrector(cash_world, later, 600)
    assert (cash.correctable(row(earlier)), cash.correctable(row(later))) == (0, 0)
    assert cash.superseded(row(earlier)) and not cash.superseded(row(later))
    with pytest.raises(ClinicError) as replaced:
        corrector(cash_world, earlier, 1)
    assert replaced.value.code is ErrorCode.VERSION_CONFLICT
    with pytest.raises(ClinicError, match="Nothing of this close"):
        corrector(cash_world, later, 1)
    assert net(cash_world.till.account) == 9_400


def test_one_shortfall_seen_by_two_closes_is_corrected_once(cash_world: CashWorld) -> None:
    """Review F2 under the per-close rule: yesterday's and today's close both find the same
    6.00 short; only the latest close, whose count carries it, is corrected."""
    receive(cash_world, 10_000, posting_date=YESTERDAY, received_date=YESTERDAY)
    earlier = close(cash_world, 9_400, YESTERDAY).result["close_id"]
    review(cash_world, earlier)
    later = close(cash_world, 9_400).result["close_id"]
    review(cash_world, later)
    with pytest.raises(ClinicError) as replaced:
        corrector(cash_world, earlier, 600)
    assert replaced.value.code is ErrorCode.VERSION_CONFLICT
    corrector(cash_world, later, 600)
    with pytest.raises(ClinicError):
        corrector(cash_world, later, 1)
    assert net(cash_world.till.account) == 9_400


def test_late_entries_never_change_what_a_close_may_correct(cash_world: CashWorld) -> None:
    """Gate G07-02: a same-day close counted 94.00 against 100.00. A receipt of 10.00 and a
    cash-out of 4.00, both dated today, are recorded after the count: the close still has its
    own 6.00 to correct, and the screen shows the late entries for the next close."""
    receive(cash_world, 10_000)
    close_id = close(cash_world, 9_400).result["close_id"]
    review(cash_world, close_id)
    receive(cash_world, 1_000)
    assert (cash.correctable(row(close_id)), reports.late_change(row(close_id))) == (-600, 1_000)
    cash.post_expense(
        cash_world.ctx(),
        key=uuid.uuid4(),
        expense=ExpenseInput(cash_world.utilities.pk, "SYN Power Company", lcu(400)),
        pay_from=cash_world.till.pk,
    )
    assert (cash.correctable(row(close_id)), reports.late_change(row(close_id))) == (-600, 600)
    with pytest.raises(ClinicError, match="beyond what is still uncorrected"):
        corrector(cash_world, close_id, 601)
    corrector(cash_world, close_id, 600)
    assert net(cash_world.till.account) == 10_000 + 1_000 - 400 - 600


def test_whoever_recorded_an_earlier_open_close_does_not_correct_a_later_one(
    cash_world: CashWorld,
) -> None:
    """Gate G07-04: X counts 6.00 short yesterday and leaves it open; Y counts honestly today
    and finds the same 6.00; a third person reviews. X cannot write off the shortfall X
    counted by correcting Y's close; another person can."""
    receive(cash_world, 10_000, posting_date=YESTERDAY, received_date=YESTERDAY)
    close(cash_world, 9_400, YESTERDAY)  # X: the poster
    later = close(cash_world, 9_400, ctx=cash_world.reviewer_ctx()).result["close_id"]  # Y
    third = context_for(make_person("syn-third", CASH_CAPABILITIES, cash_world.at), cash_world.at)
    cash.review_cash_close(third, key=uuid.uuid4(), close_id=later)
    assert cash_world.poster.pk in cash.carried_makers(row(later))
    with pytest.raises(ClinicError, match="earlier close"):
        corrector(cash_world, later, 600, ctx=cash_world.ctx())
    corrector(cash_world, later, 600, ctx=third)
    assert net(cash_world.till.account) == 9_400


def test_a_correction_drawn_for_another_amount_or_direction_is_refused(
    cash_world: CashWorld,
) -> None:
    """Gate G07-06: the form carries the signed amount it showed; a different figure now
    refuses instead of posting under a reason written for something else."""
    receive(cash_world, 10_000)
    close_id = close(cash_world, 9_400).result["close_id"]
    review(cash_world, close_id)
    for shown in (600, -500):
        with pytest.raises(ClinicError) as stale:
            corrector(cash_world, close_id, 100, expected_remaining=shown)
        assert stale.value.code is ErrorCode.VERSION_CONFLICT
    assert not CashCorrection.objects.exists()
    corrector(cash_world, close_id, 100, expected_remaining=-600)
    with pytest.raises(ClinicError) as moved_on:
        corrector(cash_world, close_id, 100, expected_remaining=-600)
    assert moved_on.value.code is ErrorCode.VERSION_CONFLICT
    corrector(cash_world, close_id, 500, expected_remaining=-500)


def test_a_reviewed_shortfall_is_not_spendable_until_corrected(cash_world: CashWorld) -> None:
    """Gate G07-08: the till records 100.00, a reviewed count found 40.00; a payment of 50.00
    is refused although recorded cash covers it, 40.00 is not."""
    receive(cash_world, 10_000)
    close_id = close(cash_world, 4_000).result["close_id"]
    review(cash_world, close_id)

    def pay(minor: int) -> Outcome:
        return cash.post_expense(
            cash_world.ctx(),
            key=uuid.uuid4(),
            expense=ExpenseInput(cash_world.utilities.pk, "SYN Water Board", lcu(minor)),
            pay_from=cash_world.till.pk,
        )

    with pytest.raises(ClinicError) as refused:
        pay(5_000)
    assert refused.value.code is ErrorCode.INVALID_VALUE
    pay(4_000)
    corrector(cash_world, close_id, 6_000)  # recorded cash now agrees with the till: 0
    assert net(cash_world.till.account) == 0


def test_the_database_refuses_a_correction_the_per_close_rule_forbids(
    cash_world: CashWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With the service's checks replaced, the ``clinic_correction_within`` trigger still
    refuses a replaced close, a correction beyond the close's own difference, and the maker of
    an earlier open close."""
    receive(cash_world, 10_000, posting_date=YESTERDAY, received_date=YESTERDAY)
    third = context_for(make_person("syn-third", CASH_CAPABILITIES, cash_world.at), cash_world.at)
    earlier = close(cash_world, 9_400, YESTERDAY).result["close_id"]
    cash.review_cash_close(third, key=uuid.uuid4(), close_id=earlier)
    later = close(cash_world, 9_400, ctx=cash_world.reviewer_ctx()).result["close_id"]
    cash.review_cash_close(third, key=uuid.uuid4(), close_id=later)
    monkeypatch.setattr(cash, "superseded", lambda close: False)
    with pytest.raises(IntegrityError, match="replaced by a later close"):
        corrector(cash_world, earlier, 600)
    monkeypatch.setattr(cash, "carried_makers", lambda close: set())
    with pytest.raises(IntegrityError, match="earlier open close"):
        corrector(cash_world, later, 600, ctx=cash_world.ctx())
    monkeypatch.setattr(cash, "correctable", lambda close: -10_000)
    with pytest.raises(IntegrityError, match="of its difference"):
        corrector(cash_world, later, 700, ctx=third)


TWO_DAYS_AGO = TODAY - timedelta(days=2)


def test_a_correction_before_a_backdated_close_is_counted_by_it(cash_world: CashWorld) -> None:
    """Gate round 2, W1: close A (cutoff two days ago) counts 94.00 against 100.00 and is
    corrected today. Yesterday's count sheet is entered afterwards: measured by date it would
    leave out the correction and write the same 6.00 off twice. A close is measured from the
    journal as it stands when recorded, so a cutoff before a recorded posting is refused, and a
    count recorded now finds nothing left to correct."""
    receive(cash_world, 10_000, posting_date=TWO_DAYS_AGO, received_date=TWO_DAYS_AGO)
    first = close(cash_world, 9_400, TWO_DAYS_AGO).result["close_id"]
    review(cash_world, first)
    corrector(cash_world, first, 600)
    with pytest.raises(ClinicError, match="postings dated after") as backdated:
        close(cash_world, 9_400, YESTERDAY, ctx=cash_world.reviewer_ctx())
    assert backdated.value.code is ErrorCode.INVALID_VALUE
    now = close(cash_world, 9_400, ctx=cash_world.reviewer_ctx()).result
    assert (now["expected_minor"], now["variance_minor"]) == (9_400, 0)
    assert net(cash_world.till.account) == 9_400


def test_a_reversal_before_a_close_is_counted_by_it(cash_world: CashWorld) -> None:
    """Gate round 2, W1: a receipt counted by close A is reversed today; a later count sees
    the reversal, whatever the dates, so there is no difference to write off."""
    receive(cash_world, 9_000, posting_date=TWO_DAYS_AGO, received_date=TWO_DAYS_AGO)
    receipt = cash.receive_cash(
        cash_world.ctx(),
        key=uuid.uuid4(),
        cash_account_id=cash_world.till.pk,
        amount=lcu(1_000),
        reference_source="bill_book",
        reference="SYN-BB-REVERSED",
        posting_date=TWO_DAYS_AGO,
        received_date=TWO_DAYS_AGO,
    )
    first = close(cash_world, 10_000, TWO_DAYS_AGO).result
    assert first["variance_minor"] == 0
    reverse_document(
        cash_world.ctx(), key=uuid.uuid4(), document_id=receipt.document_id, reason="SYN wrong"
    )
    with pytest.raises(ClinicError, match="postings dated after"):
        close(cash_world, 9_000, YESTERDAY)
    now = close(cash_world, 9_000).result
    assert (now["expected_minor"], now["variance_minor"]) == (9_000, 0)


def test_a_close_is_never_recorded_behind_a_later_close(cash_world: CashWorld) -> None:
    """Gate round 2, W1 and W2: a cutoff before the latest close's is refused, even with no
    posting in between, and so is a backdated count sheet entered after today's close was
    corrected."""
    receive(cash_world, 10_000, posting_date=TWO_DAYS_AGO, received_date=TWO_DAYS_AGO)
    quiet = close(cash_world, 10_000, YESTERDAY).result["close_id"]
    with pytest.raises(ClinicError, match="already has a close through") as behind:
        close(cash_world, 10_000, TWO_DAYS_AGO)
    assert behind.value.code is ErrorCode.INVALID_VALUE
    review(cash_world, quiet)
    today = close(cash_world, 9_400).result["close_id"]
    review(cash_world, today)
    corrector(cash_world, today, 600)
    with pytest.raises(ClinicError, match="already has a close through"):
        close(cash_world, 9_400, TWO_DAYS_AGO, ctx=cash_world.reviewer_ctx())
    assert CashClose.objects.filter(cash_account=cash_world.till).count() == 2
    assert net(cash_world.till.account) == 9_400


def test_the_database_measures_a_close_at_its_recording_position(
    cash_world: CashWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With the service's checks replaced, the ``clinic_close_expected`` trigger still refuses
    a cutoff before a recorded posting, a cutoff behind the latest close, and an expected
    amount that leaves out a line recorded before the close."""
    receive(cash_world, 10_000, posting_date=TWO_DAYS_AGO, received_date=TWO_DAYS_AGO)
    receive(cash_world, 500)
    monkeypatch.setattr(cash, "posted_after", lambda cash, cutoff: False)
    with pytest.raises(IntegrityError, match="postings dated after the cutoff"):
        close(cash_world, 10_000, YESTERDAY)
    close(cash_world, 10_500)
    monkeypatch.setattr(cash, "latest_close", lambda cash: None)
    with pytest.raises(IntegrityError, match="or later is recorded"):
        close(cash_world, 10_500, YESTERDAY)
    monkeypatch.setattr(cash, "recorded_balance", lambda cash, through=None: 10_000)
    with pytest.raises(IntegrityError, match="differs from the posted journal"):
        close(cash_world, 0, account=cash_world.bank.pk)


def test_a_reviewed_shortfall_stays_unspendable_while_the_next_close_awaits_review(
    cash_world: CashWorld,
) -> None:
    """Gate round 2, W3: a reviewed count found 40.00 of 100.00; the next close, recorded but
    not yet reviewed, does not release the 60.00, and its later correction still posts."""
    receive(cash_world, 10_000, posting_date=TWO_DAYS_AGO, received_date=TWO_DAYS_AGO)
    first = close(cash_world, 4_000, TWO_DAYS_AGO).result["close_id"]
    review(cash_world, first)
    second = close(cash_world, 4_000, YESTERDAY).result["close_id"]

    def pay(minor: int) -> Outcome:
        return cash.post_expense(
            cash_world.ctx(),
            key=uuid.uuid4(),
            expense=ExpenseInput(cash_world.utilities.pk, "SYN Water Board", lcu(minor)),
            pay_from=cash_world.till.pk,
        )

    with pytest.raises(ClinicError, match="does not cover"):
        pay(5_000)
    pay(4_000)
    review(cash_world, second)
    corrector(cash_world, second, 6_000)
    assert net(cash_world.till.account) == 0


def test_a_replaced_close_is_not_reviewed_or_counted_twice(cash_world: CashWorld) -> None:
    """Gate round 2, W4: two unreviewed closes saw one 6.00 shortfall; Money counts it once,
    under the latest close, and the replaced close is not offered for review."""
    receive(cash_world, 10_000, posting_date=TWO_DAYS_AGO, received_date=TWO_DAYS_AGO)
    first = close(cash_world, 9_400, TWO_DAYS_AGO).result["close_id"]
    second = close(cash_world, 9_400, YESTERDAY).result["close_id"]
    authority = cash_world.reviewer_ctx().authority
    assert [str(c.pk) for c in reports.closes_awaiting_review(authority)] == [second]
    summary = reports.money_summary(authority, TWO_DAYS_AGO, TODAY)
    assert (summary.awaiting_review_count, summary.awaiting_review_variance) == (1, -600)
    with pytest.raises(ClinicError) as replaced:
        review(cash_world, first)
    assert replaced.value.code is ErrorCode.VERSION_CONFLICT
    review(cash_world, second)


def test_a_surplus_is_corrected_upwards(cash_world: CashWorld) -> None:
    receive(cash_world, 1_000)
    outcome = close(cash_world, 1_250)
    review(cash_world, outcome.result["close_id"])
    cash.correct_cash(
        cash_world.reviewer_ctx(),
        key=uuid.uuid4(),
        close_id=outcome.result["close_id"],
        amount=lcu(250),
        reason="SYN receipt slip found after the count",
        source="SYN-SLIP-77",
    )
    assert net(cash_world.till.account) == 1_250
    assert net(cash_world.controls["correction_control"]) == -250


def test_a_salary_paying_account_needs_cash_full(cash_world: CashWorld) -> None:
    shared = cash.open_cash_account(
        cash_world.ctx().authority,
        code="SYN-TILL-PAY",
        name="SYN Shared till",
        kind="till",
        pays_salaries=True,
    )
    closer = make_person("syn-closer", ["cash.close"], cash_world.at)
    with pytest.raises(ClinicError) as refused:
        close(cash_world, 0, ctx=context_for(closer, cash_world.at), account=shared.pk)
    assert refused.value.code is ErrorCode.FORBIDDEN
    close(cash_world, 0, account=shared.pk)  # the poster holds cash.full
    assert not cash.may_see(context_for(closer, cash_world.at).authority, shared)


def test_closing_needs_cash_close(cash_world: CashWorld) -> None:
    operator = make_person("syn-op", ["money.pay", "money.receive"], cash_world.at)
    with pytest.raises(ClinicError) as refused:
        close(cash_world, 0, ctx=context_for(operator, cash_world.at))
    assert refused.value.code is ErrorCode.FORBIDDEN


def test_close_and_correction_in_a_closed_period_are_refused(cash_world: CashWorld) -> None:
    receive(cash_world, 1_000, posting_date=YESTERDAY, received_date=YESTERDAY)
    outcome = close(cash_world, 900, YESTERDAY, posting_date=YESTERDAY)
    review(cash_world, outcome.result["close_id"])
    periods.close_period(cash_world.ctx().authority, through=YESTERDAY, reason="SYN day end")
    with pytest.raises(ClinicError) as closed:
        close(cash_world, 900, YESTERDAY, posting_date=YESTERDAY, account=cash_world.bank.pk)
    assert closed.value.code is ErrorCode.PERIOD_CLOSED
    with pytest.raises(ClinicError) as closed_correction:
        cash.correct_cash(
            cash_world.reviewer_ctx(),
            key=uuid.uuid4(),
            close_id=outcome.result["close_id"],
            amount=lcu(100),
            reason="SYN",
            source="SYN-SHEET",
            posting_date=YESTERDAY,
        )
    assert closed_correction.value.code is ErrorCode.PERIOD_CLOSED
    # A close of the closed day is still recorded today (an observation, not a posting into
    # the closed period), and the correction posts today.
    close(cash_world, 0, YESTERDAY, account=cash_world.bank.pk)
    cash.correct_cash(
        cash_world.reviewer_ctx(),
        key=uuid.uuid4(),
        close_id=outcome.result["close_id"],
        amount=lcu(100),
        reason="SYN",
        source="SYN-SHEET",
    )


def test_the_database_refuses_an_expected_amount_that_differs_from_the_journal(
    cash_world: CashWorld,
) -> None:
    receive(cash_world, 1_000)

    def body(posting: Posting) -> dict[str, str]:
        document = posting.open_document(
            cash.CASH_CLOSE, source_kind="syn", source_id=uuid.uuid4(), reason="SYN"
        )
        CashClose.objects.create(
            document=document,
            cash_account=cash_world.till,
            cutoff_date=TODAY,
            expected_minor=999,
            counted_minor=999,
            variance_minor=0,
            currency_code="LCU",
            evidence="SYN",
        )
        return {}

    with pytest.raises(IntegrityError, match="differs from the posted journal"):
        run_command(
            cash_world.ctx(),
            operation="syn.close",
            key=uuid.uuid4(),
            payload={},
            capabilities=("cash.close",),
            classification="finance",
            body=body,
        )
