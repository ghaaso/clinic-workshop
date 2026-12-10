"""S07 read queries: cash positions, the Money figures and the control-account reconciliation.

Report metric contract (contracts, "Report metric contract"): figures come from posted journals
only; reversals count as their own signed lines, so an original and its reversal sum to zero
and nothing is filtered out by state; drafts never count; internal transfers are shown apart
from cash in and out; a salary-paying account's figures need ``cash.full``. A reconciliation
reads one database snapshot when it owns the transaction.

The control-account reconciliation compares, as of a date, each S07 control account's journal
balance with the same balance rebuilt from the typed records (expenses less allocations,
receipts by class, corrections, and each cash account's receipts, payments, transfers and
corrections). It writes nothing and returns the same answer every time it is run for a date,
however much is posted later (repeatable; D07-17).

Withholding (D07-23 to D07-28; one rule with S09's D09-15 and D09-23): for a viewer without
``cash.full``, lines of a document the viewer may not see (one that moved a salary-paying cash
account, or one a registered ``HIDDEN_RULES`` rule hides) are added into nothing shown, and a
figure of a cash account that has ever had such a line, at any date, is ``WITHHELD`` at every
date and in every period, so that neither one figure nor the difference of two rebuilds the hidden
amount. ``hidden_line_filter`` and ``touched`` are the one implementation; S09's metrics import
them from here.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import date
from typing import Any, Final

from django.db import connection, transaction
from django.db.models import (
    Exists,
    F,
    IntegerField,
    OuterRef,
    Q,
    QuerySet,
    Subquery,
    Sum,
    Value,
)
from django.db.models.functions import Coalesce, Length

from clinic.finance.cash import may_see
from clinic.finance.models import (
    Allocation,
    CashAccount,
    CashClose,
    CashCloseReview,
    CashCorrection,
    CashReceipt,
    CashTransfer,
    Expense,
    JournalLine,
    Payment,
    ReceiptClassification,
    SupplierRefund,
)
from clinic.identity.permissions import Authority
from clinic.operations.models import PostedDocument
from clinic.operations.visibility import HIDDEN_RULES, HiddenRule, hidden_from


@contextmanager
def snapshot() -> Iterator[None]:
    """One consistent snapshot for a report: REPEATABLE READ, READ ONLY when this call owns
    the transaction; inside an outer transaction (a test) it reads that transaction's view."""
    if connection.in_atomic_block:
        yield
        return
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        yield


def in_snapshot[T](fn: Callable[[], T]) -> T:
    with snapshot():
        return fn()


def _sum(rows: QuerySet[Any], field: str) -> int:
    return int(rows.aggregate(s=Sum(field))["s"] or 0)


def _net(lines: QuerySet[JournalLine]) -> int:
    """Debits less credits."""
    return _sum(lines, "debit_minor") - _sum(lines, "credit_minor")


def live_as_of(rows: QuerySet[Any], as_of: date) -> QuerySet[Any]:
    """Rows whose document is posted on or before ``as_of`` and not reversed by then."""
    reversed_by_then = PostedDocument.objects.filter(
        reversal_of__isnull=False, posting_date__lte=as_of
    ).values("reversal_of_id")
    return rows.filter(document__posting_date__lte=as_of).exclude(document_id__in=reversed_by_then)


# --- withholding (one rule with S09) ----------------------------------------------------------


class Withheld:
    """A figure that would include what the viewer may not see: shown as "withheld", never as a
    number, never as zero and never as "unknown" (D09-23). Only ``WITHHELD`` is ever made."""

    __slots__ = ()

    def __repr__(self) -> str:
        return "WITHHELD"

    def __str__(self) -> str:
        return "withheld"


WITHHELD: Final = Withheld()
type Shown = int | Withheld

WITHHELD_NOTE = (
    "A figure that would include movements you may not see is withheld, not shown as a number; "
    "those movements are not listed."
)


def is_withheld(value: object) -> bool:
    return value is WITHHELD


def hidden_line_filter(authority: Authority, *, skip: HiddenRule | None = None) -> Q | None:
    """Journal lines the viewer may not see, or None when there are none: the lines of every
    document a registered rule hides from the viewer, and of every document that touches a cash
    account the viewer may not see (a salary-paying account without ``cash.full``). Such a line is
    neither listed nor added into any figure shown to the viewer (G09-01, G07-21).

    ``skip`` leaves one registered rule out: the rule that hides corrections of a touched
    account's closes (``finance.visibility``) asks which accounts the other rules touch."""
    found: Q | None = None
    if skip is None:
        rule = hidden_from(authority)
    else:
        rule = None
        for other in HIDDEN_RULES:
            part = other(authority) if other is not skip else None
            if part is not None:
                rule = part if rule is None else rule | part
    if rule is not None:
        found = Q(journal__document_id__in=PostedDocument.objects.filter(rule).values("pk"))
    unseen = [c.account_id for c in CashAccount.objects.all() if not may_see(authority, c)]
    if unseen:
        touching = JournalLine.objects.filter(account_id__in=unseen).values("journal__document_id")
        part = Q(journal__document_id__in=touching)
        found = part if found is None else found | part
    return found


def touched(lines: Any, hidden: Q | None, by: str) -> dict[Any, tuple[bool, bool]]:
    """For each value of ``by`` among ``lines``: whether any hidden line, at any date, is a debit
    and whether any is a credit. Deliberately not limited to the report's dates: a figure is
    withheld for as long as the thing it describes has ever mixed with what the viewer may not
    see, so the withholding itself does not move from one day to the next and mark the dates."""
    if hidden is None:
        return {}
    rows = lines.filter(hidden).values(by).annotate(d=Sum("debit_minor"), c=Sum("credit_minor"))
    return {row[by]: (bool(row["d"]), bool(row["c"])) for row in rows}


@dataclass(frozen=True, slots=True)
class Withholding:
    """What one viewer may not see, read once per request: the hidden lines' filter and, per
    cash ledger account, whether a hidden line has ever been a debit and a credit on it."""

    hidden: Q | None
    marks: dict[Any, tuple[bool, bool]]

    def mixed(self, cash: CashAccount) -> bool:
        """The account has ever had a line the viewer may not see: its balance, at any date,
        would include it."""
        return any(self.marks.get(cash.account_id, (False, False)))

    def sides(self, cash: CashAccount) -> tuple[bool, bool]:
        return self.marks.get(cash.account_id, (False, False))


def withholding(authority: Authority) -> Withholding:
    hidden = hidden_line_filter(authority)
    cash_ledgers = CashAccount.objects.values("account_id")
    marks = touched(JournalLine.objects.filter(account_id__in=cash_ledgers), hidden, "account_id")
    return Withholding(hidden, marks)


# --- cash positions ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Position:
    cash: CashAccount
    opening: Shown
    cash_in: Shown
    cash_out: Shown
    transfers_in: Shown
    transfers_out: Shown

    @property
    def closing(self) -> Shown:
        parts = (self.opening, self.cash_in, self.cash_out, self.transfers_in, self.transfers_out)
        values = [part for part in parts if not isinstance(part, Withheld)]
        if len(values) != len(parts):
            return WITHHELD
        opening, cash_in, cash_out, t_in, t_out = values
        return opening + cash_in - cash_out + t_in - t_out

    @property
    def withheld(self) -> bool:
        return isinstance(self.closing, Withheld)


def _position(cash: CashAccount, lines: QuerySet[JournalLine], start: date, end: date) -> Position:
    in_period = lines.filter(journal__posting_date__gte=start, journal__posting_date__lte=end)
    transfers = in_period.filter(journal__purpose="transfer")
    other = in_period.exclude(journal__purpose="transfer")
    return Position(
        cash=cash,
        opening=_net(lines.filter(journal__posting_date__lt=start)),
        cash_in=_sum(other, "debit_minor"),
        cash_out=_sum(other, "credit_minor"),
        transfers_in=_sum(transfers, "debit_minor"),
        transfers_out=_sum(transfers, "credit_minor"),
    )


def _positions(
    accounts: list[CashAccount], lines: QuerySet[JournalLine], start: date, end: date
) -> list[Position]:
    """``_position`` of every account in one grouped query over ``lines``: the same five sums,
    each a filtered aggregate per ledger account."""
    in_period = Q(journal__posting_date__gte=start, journal__posting_date__lte=end)
    transfer = Q(journal__purpose="transfer")
    before = Q(journal__posting_date__lt=start)
    rows = {
        row["account_id"]: row
        for row in lines.filter(account_id__in=[c.account_id for c in accounts])
        .values("account_id")
        .annotate(
            opening_d=Sum("debit_minor", filter=before),
            opening_c=Sum("credit_minor", filter=before),
            in_d=Sum("debit_minor", filter=in_period & ~transfer),
            in_c=Sum("credit_minor", filter=in_period & ~transfer),
            transfer_d=Sum("debit_minor", filter=in_period & transfer),
            transfer_c=Sum("credit_minor", filter=in_period & transfer),
        )
    }

    def part(cash: CashAccount, name: str) -> int:
        return int(rows.get(cash.account_id, {}).get(name) or 0)

    return [
        Position(
            cash=cash,
            opening=part(cash, "opening_d") - part(cash, "opening_c"),
            cash_in=part(cash, "in_d"),
            cash_out=part(cash, "in_c"),
            transfers_in=part(cash, "transfer_d"),
            transfers_out=part(cash, "transfer_c"),
        )
        for cash in accounts
    ]


def cash_position(cash: CashAccount, start: date, end: date) -> Position:
    """Opening balance before ``start``; cash in, cash out and transfers posted in
    [start, end]; closing through ``end``. A reversal's lines count where they are posted.
    Every line counts: this is the figure for a viewer who may see everything (``cash.full``);
    ``shown_position`` is what any other viewer is shown."""
    return _position(cash, JournalLine.objects.filter(account_id=cash.account_id), start, end)


def shown_positions(
    held: Withholding, accounts: list[CashAccount], start: date, end: date
) -> list[Position]:
    """``shown_position`` of each of ``accounts``, in their order, from one query whatever the
    number of accounts (query follow-up of S11 N1): the same figures, the same withholding."""
    lines = JournalLine.objects.all()
    if held.hidden is not None:
        lines = lines.exclude(held.hidden)
    shown = []
    for position in _positions(accounts, lines, start, end):
        debit, credit = held.sides(position.cash) if held.hidden is not None else (False, False)
        if debit or credit:
            position = replace(
                position,
                opening=WITHHELD,
                cash_in=WITHHELD if debit else position.cash_in,
                cash_out=WITHHELD if credit else position.cash_out,
            )
        shown.append(position)
    return shown


def shown_position(held: Withholding, cash: CashAccount, start: date, end: date) -> Position:
    """The position as this viewer is shown it (D07-24, the rule of D09-15): lines the viewer may
    not see are left out of every figure; an account that has ever had such a line has its
    opening and closing withheld, and its cash in (a hidden debit) or cash out (a hidden credit)
    withheld, at every date and in every period. Transfers between two accounts the viewer may see
    stay shown; a transfer to or from a hidden account is a hidden line and is in neither."""
    if held.hidden is None:
        return cash_position(cash, start, end)
    lines = JournalLine.objects.filter(account_id=cash.account_id).exclude(held.hidden)
    position = _position(cash, lines, start, end)
    debit, credit = held.sides(cash)
    if not (debit or credit):
        return position
    return replace(
        position,
        opening=WITHHELD,
        cash_in=WITHHELD if debit else position.cash_in,
        cash_out=WITHHELD if credit else position.cash_out,
    )


def visible_cash_accounts(authority: Authority, *, active_only: bool = True) -> list[CashAccount]:
    accounts = CashAccount.objects.select_related("account")
    if active_only:
        accounts = accounts.filter(account__is_active=True)
    return [cash for cash in accounts.order_by("account__code") if may_see(authority, cash)]


def sees_all_cash(authority: Authority) -> bool:
    """Whether the viewer may see every cash account. Totals that mix accounts (the receipt and
    correction controls, for example) would otherwise reveal a salary-paying account's figures
    to someone without ``cash.full`` by difference."""
    return authority.has("cash.full") or not CashAccount.objects.filter(pays_salaries=True).exists()


def late_change(close: CashClose) -> int:
    """How much postings dated on or before the cutoff, recorded after the close, changed the
    cash through the cutoff (zero when nothing came late). When the close was recorded no
    posting of the account was dated after its cutoff, so everything through the cutoff then
    was its expected amount; the close's own corrections, and their reversals, are left out.
    The next close counts the late entries; the close itself never changes."""
    own = CashCorrection.objects.filter(close=close).values("document_id")
    lines = (
        JournalLine.objects.filter(
            account_id=close.cash_account.account_id,
            journal__posting_date__lte=close.cutoff_date,
        )
        .exclude(journal__document_id__in=own)
        .exclude(journal__document__reversal_of_id__in=own)
    )
    return _net(lines) - close.expected_minor


def late_changes(closes: list[CashClose]) -> dict[Any, int]:
    """``late_change`` of each close, from one query: the account's net through the cutoff,
    without the close's own corrections and their reversals, is a sub-query per close row."""
    if not closes:
        return {}
    own = CashCorrection.objects.filter(close_id=OuterRef(OuterRef("pk"))).values("document_id")
    net = (
        JournalLine.objects.filter(
            account_id=OuterRef("cash_account__account_id"),
            journal__posting_date__lte=OuterRef("cutoff_date"),
        )
        .exclude(journal__document_id__in=own)
        .exclude(journal__document__reversal_of_id__in=own)
        .values("account_id")
        .annotate(n=Coalesce(Sum("debit_minor"), 0) - Coalesce(Sum("credit_minor"), 0))
        .values("n")
    )
    rows = CashClose.objects.filter(pk__in=[c.pk for c in closes]).annotate(
        net=Coalesce(Subquery(net), Value(0), output_field=IntegerField())
    )
    return {row.pk: int(row.net) - row.expected_minor for row in rows}


def reviewed_ids(close_ids: list[Any]) -> set[Any]:
    """Which of these closes are reviewed (``reviewed`` is not None), from one query."""
    if not close_ids:
        return set()
    return set(
        CashCloseReview.objects.filter(close_id__in=close_ids).values_list("close_id", flat=True)
    )


def latest_of_accounts(account_ids: set[Any]) -> dict[Any, Any]:
    """The primary key of each cash account's latest close (``cash.latest_close``), by account,
    from one query."""
    if not account_ids:
        return {}
    rows = (
        CashClose.objects.filter(cash_account_id__in=account_ids)
        .order_by("cash_account_id", Length("document__number").desc(), "-document__number")
        .distinct("cash_account_id")
        .values_list("cash_account_id", "pk")
    )
    return dict(rows)


@dataclass(frozen=True, slots=True)
class CloseFigures:
    """A close's figures as this viewer is shown them (D07-26)."""

    expected: Shown
    counted: Shown
    variance: Shown
    uncorrected: Shown
    late: Shown

    @property
    def withheld(self) -> bool:
        return isinstance(self.expected, Withheld)


def close_figures(
    held: Withholding,
    close: CashClose,
    *,
    left: int | None = None,
    late: int | None = None,
) -> CloseFigures:
    """Every amount of a close of an account that has ever had a line the viewer may not see is
    withheld, whatever the close's cutoff, so the withholding marks no date (D07-26, revised
    after the review). The expected amount is the account's whole journal when the close was
    recorded, hidden lines included. The variance is counted less that journal: the person who
    records a close types the count, so a count of zero makes the variance the whole balance; and
    a hidden posting recorded after the count sits whole in the variance. What is left to correct
    is the variance less corrections, and the late change can be one hidden posting itself.
    ``left`` and ``late``, when a list has read them for many closes at once, are this close's
    ``uncorrected(close)`` and ``late_change(close)``."""
    if held.mixed(close.cash_account):
        return CloseFigures(WITHHELD, WITHHELD, WITHHELD, WITHHELD, WITHHELD)
    return CloseFigures(
        close.expected_minor,
        close.counted_minor,
        close.variance_minor,
        uncorrected(close) if left is None else left,
        late_change(close) if late is None else late,
    )


def uncorrected(close: CashClose) -> int:
    """What the close still has to correct (``cash.correctable``): its own difference less its
    own corrections; postings after it never change this."""
    from clinic.finance.cash import correctable

    return correctable(close)


# --- Money landing figures --------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class MoneySummary:
    expenses_accrued: int
    expenses_open_count: int
    expenses_open_due: Shown  # withheld when the due of any open expense is (D07-27)
    receipts_in_period: int
    unclassified_count: int
    unclassified_total: int
    transfers_count: int
    closes_count: int
    awaiting_review_count: int
    awaiting_review_variance: Shown  # withheld when any of those closes' amounts is (D07-26)
    to_correct_count: int
    to_correct_total: Shown
    reviewed_withheld_count: int  # reviewed latest closes whose amounts are withheld (W3)


def unseen_cash_accounts(authority: Authority) -> list[Any]:
    """Primary keys of the cash accounts the viewer may not see (``cash.may_see``)."""
    return [c.pk for c in CashAccount.objects.all() if not may_see(authority, c)]


def open_expenses(authority: Authority) -> list[tuple[Expense, int | None]]:
    """Expenses not reversed with an amount still due, oldest first, with what is due. The
    amount is None for a viewer who may not see an account that paid part of it: what is due
    would give that payment away by difference (G07-03, G07-17).

    Two queries whatever the number of expenses (query follow-up of S11 N1): what is allocated
    to each expense's obligation, and whether a payment from an account the viewer may not see
    is among those allocations, are sub-queries of the one expense query; what is due is still
    the amount less every allocation of the obligation."""
    reversed_ids = PostedDocument.objects.filter(reversal_of__isnull=False).values("reversal_of_id")
    allocated = (
        Allocation.objects.filter(obligation_id=OuterRef("obligation_id"))
        .values("obligation_id")
        .annotate(s=Sum("amount_minor"))
        .values("s")
    )
    unseen = unseen_cash_accounts(authority)
    hidden_payments = Payment.objects.filter(cash_account_id__in=unseen).values("settlement_id")
    hidden_payer = (
        Exists(
            Allocation.objects.filter(
                obligation_id=OuterRef("obligation_id"), settlement_id__in=hidden_payments
            )
        )
        if unseen
        else Value(False)
    )
    expenses = (
        Expense.objects.exclude(document_id__in=reversed_ids)
        .annotate(
            allocated=Coalesce(Subquery(allocated), Value(0), output_field=IntegerField()),
            hidden_payer=hidden_payer,
        )
        .filter(allocated__lt=F("amount_minor"))
        .select_related("payee", "category", "document", "obligation")
        .order_by("document__posting_date", "document__number")
    )
    rows: list[tuple[Expense, int | None]] = []
    for expense in expenses:
        due = expense.amount_minor - int(expense.allocated)
        rows.append((expense, None if expense.hidden_payer else due))
    return rows


def unclassified_receipts(authority: Authority) -> list[CashReceipt]:
    """Receipts still unclassified now, in accounts the viewer may see. One query: a receipt
    posted unclassified is sales once a classification of it stands (``cash.current_class``),
    asked as a sub-query rather than once per receipt (query follow-up of S11 N1)."""
    reversed_ids = PostedDocument.objects.filter(reversal_of__isnull=False).values("reversal_of_id")
    standing = ReceiptClassification.objects.filter(receipt_id=OuterRef("pk")).exclude(
        document_id__in=reversed_ids
    )
    receipts = (
        CashReceipt.objects.filter(classification="unclassified")
        .exclude(document_id__in=reversed_ids)
        .annotate(classified=Exists(standing))
        .filter(classified=False)
        .select_related("cash_account__account", "document")
        .order_by("document__posting_date", "document__number")
    )
    return [r for r in receipts if may_see(authority, r.cash_account)]


@dataclass(frozen=True, slots=True)
class LatestCloses:
    """The latest close of each cash account the viewer may see (``cash.latest_close``), in the
    accounts' order, with which of them are reviewed (``reviewed``) and what each still has to
    correct (``uncorrected``): four queries whatever the number of accounts or closes (query
    follow-up of S11 N1)."""

    accounts: list[CashAccount]
    latest: dict[Any, CashClose]
    reviewed: set[Any]
    left: dict[Any, int]

    def each(self) -> Iterator[tuple[CashAccount, CashClose | None]]:
        for cash in self.accounts:
            yield cash, self.latest.get(cash.pk)

    def uncorrected(self, close: CashClose) -> int:
        return self.left[close.pk]


def corrected_by_close(close_ids: list[Any]) -> dict[Any, int]:
    """``cash.corrected_so_far`` of each close, from one grouped query."""
    if not close_ids:
        return {}
    reversed_ids = PostedDocument.objects.filter(reversal_of__isnull=False).values("reversal_of_id")
    rows = (
        CashCorrection.objects.filter(close_id__in=close_ids)
        .exclude(document_id__in=reversed_ids)
        .values("close_id")
        .annotate(s=Sum("amount_minor"))
    )
    found = {row["close_id"]: int(row["s"] or 0) for row in rows}
    return {pk: found.get(pk, 0) for pk in close_ids}


def latest_closes(authority: Authority) -> LatestCloses:
    accounts = visible_cash_accounts(authority, active_only=False)
    # the last in recording order (cash.recording_order) of each account
    closes = (
        CashClose.objects.filter(cash_account__in=accounts)
        .select_related("cash_account__account", "document")
        .order_by("cash_account_id", Length("document__number").desc(), "-document__number")
        .distinct("cash_account_id")
    )
    latest = {close.cash_account_id: close for close in closes}
    ids = [close.pk for close in latest.values()]
    done = reviewed_ids(ids)
    corrected = corrected_by_close(ids)
    left = {close.pk: close.variance_minor - corrected[close.pk] for close in latest.values()}
    return LatestCloses(accounts, latest, done, left)


def closes_to_correct(
    authority: Authority, held: Withholding | None = None, found: LatestCloses | None = None
) -> list[CashClose]:
    """Reviewed closes, each the latest of its account, with a difference left to correct. A
    close whose amounts are withheld from the viewer is not among them, whatever is left: that a
    remainder is or is not zero is itself one of its amounts (W3); ``reviewed_withheld_closes``
    counts it instead."""
    held = held if held is not None else withholding(authority)
    found = found if found is not None else latest_closes(authority)
    rows = []
    for cash, latest in found.each():
        if held.mixed(cash):
            continue
        if latest is not None and latest.pk in found.reviewed and found.uncorrected(latest) != 0:
            rows.append(latest)
    return rows


def reviewed_withheld_closes(
    authority: Authority, held: Withholding | None = None, found: LatestCloses | None = None
) -> list[CashClose]:
    """Reviewed closes, each the latest of its account, whose amounts are withheld from the
    viewer (D07-26), whether or not anything is left to correct (W3)."""
    held = held if held is not None else withholding(authority)
    found = found if found is not None else latest_closes(authority)
    return [
        latest
        for cash, latest in found.each()
        if held.mixed(cash) and latest is not None and latest.pk in found.reviewed
    ]


def closes_awaiting_review(
    authority: Authority, found: LatestCloses | None = None
) -> list[CashClose]:
    """Unreviewed closes, each the latest of its account: a replaced close is neither reviewed
    nor corrected, and one shortfall is counted once (gate round 2, W4)."""
    found = found if found is not None else latest_closes(authority)
    rows = [
        latest
        for _, latest in found.each()
        if latest is not None and latest.pk not in found.reviewed
    ]
    return sorted(rows, key=lambda c: c.cutoff_date)


def close_total(held: Withholding, closes: list[CashClose]) -> Shown:
    """What ``closes`` still have to correct, together, as this viewer is shown it: withheld
    when any of them is a close of a touched account (D07-26); one query for all of them."""
    if any(held.mixed(close.cash_account) for close in closes):
        return WITHHELD
    corrected = corrected_by_close([close.pk for close in closes])
    return sum(close.variance_minor - corrected[close.pk] for close in closes)


def money_summary(authority: Authority, start: date, end: date) -> MoneySummary:
    """The Money landing figures. Lines the viewer may not see are added into none of them; the
    open expenses' total is withheld when any one's due is (a total with a withheld part is
    withheld, D09-23); so are the close totals when any of those closes' amounts is (D07-26)."""

    def build() -> MoneySummary:
        held = withholding(authority)
        hidden = held.hidden
        period = {"journal__posting_date__gte": start, "journal__posting_date__lte": end}
        expense_lines = JournalLine.objects.filter(
            account__category="operating_expense", account__restricted=False, **period
        )
        visible = visible_cash_accounts(authority, active_only=False)
        receipt_lines = JournalLine.objects.filter(
            account_id__in=[c.account_id for c in visible],
            journal__purpose="cash_receipt",
            **period,
        )
        if hidden is not None:
            expense_lines = expense_lines.exclude(hidden)
            receipt_lines = receipt_lines.exclude(hidden)
        reversed_ids = PostedDocument.objects.filter(reversal_of__isnull=False).values(
            "reversal_of_id"
        )
        open_rows = open_expenses(authority)
        unclassified = unclassified_receipts(authority)
        found = latest_closes(authority)
        awaiting = closes_awaiting_review(authority, found)
        to_correct = closes_to_correct(authority, held, found)
        return MoneySummary(
            expenses_accrued=_net(expense_lines),
            expenses_open_count=len(open_rows),
            expenses_open_due=WITHHELD
            if any(due is None for _, due in open_rows)
            else sum(due for _, due in open_rows if due is not None),
            receipts_in_period=_net(receipt_lines),
            unclassified_count=len(unclassified),
            unclassified_total=sum(r.amount_minor for r in unclassified),
            transfers_count=CashTransfer.objects.filter(
                document__posting_date__gte=start,
                document__posting_date__lte=end,
                source__in=visible,
                target__in=visible,
            )
            .exclude(document_id__in=reversed_ids)
            .count(),
            closes_count=CashClose.objects.filter(
                cutoff_date__gte=start, cutoff_date__lte=end, cash_account__in=visible
            ).count(),
            awaiting_review_count=len(awaiting),
            awaiting_review_variance=close_total(held, awaiting),
            to_correct_count=len(to_correct),
            to_correct_total=close_total(held, to_correct),
            reviewed_withheld_count=len(reviewed_withheld_closes(authority, held, found)),
        )

    return in_snapshot(build)


# --- control-account reconciliation -----------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ControlRow:
    name: str
    journal: Shown  # the control's balance in the posted journal (its normal side positive)
    records: Shown  # the same balance rebuilt from the typed records
    # For a withheld row: whether its two balances differ (the amount stays withheld, D07-25).
    withheld_differs: bool = False

    @property
    def difference(self) -> Shown:
        if isinstance(self.journal, Withheld) or isinstance(self.records, Withheld):
            return WITHHELD
        return self.journal - self.records

    @property
    def differs(self) -> bool:
        if isinstance(self.difference, Withheld):
            return self.withheld_differs
        return self.difference != 0

    @property
    def withheld(self) -> bool:
        return isinstance(self.difference, Withheld)


def _credit_balance(category: str, as_of: date) -> int:
    lines = JournalLine.objects.filter(
        account__category=category, account__restricted=False, journal__posting_date__lte=as_of
    )
    return -_net(lines)


def _receipt_rows(as_of: date) -> tuple[int, int]:
    """(unclassified, sales) totals of the receipts live on ``as_of``: posted as sales, or
    posted unclassified and classified (live) by then, is sales; the rest is unclassified. One
    aggregate (query follow-up of S11 N1; it used to add the receipts up one by one)."""
    receipts = live_as_of(CashReceipt.objects.all(), as_of)
    classified = live_as_of(ReceiptClassification.objects.all(), as_of).values("receipt_id")
    sales = Q(classification="sales") | Q(pk__in=classified)
    totals = receipts.aggregate(
        sales=Sum("amount_minor", filter=sales), unclassified=Sum("amount_minor", filter=~sales)
    )
    return int(totals["unclassified"] or 0), int(totals["sales"] or 0)


def _by_account(rows: QuerySet[Any], field: str, as_of: date) -> dict[Any, int]:
    """The live amounts of ``rows`` on ``as_of``, summed per value of ``field``."""
    grouped = live_as_of(rows, as_of).values(field).annotate(s=Sum("amount_minor"))
    return {row[field]: int(row["s"] or 0) for row in grouped}


def _cash_records_of(accounts: list[CashAccount], as_of: date) -> dict[Any, int]:
    """Each account's balance rebuilt from its typed records (receipts less payments, transfers
    in less out, corrections and supplier refunds, each live on ``as_of``), from six
    grouped queries whatever the number of accounts."""
    receipts = _by_account(
        CashReceipt.objects.filter(cash_account__in=accounts), "cash_account_id", as_of
    )
    payments = _by_account(
        Payment.objects.filter(cash_account__in=accounts), "cash_account_id", as_of
    )
    transfers_in = _by_account(CashTransfer.objects.filter(target__in=accounts), "target_id", as_of)
    transfers_out = _by_account(
        CashTransfer.objects.filter(source__in=accounts), "source_id", as_of
    )
    corrections = _by_account(
        CashCorrection.objects.filter(cash_account__in=accounts), "cash_account_id", as_of
    )
    # S06 (additive): money a supplier paid back into the account.
    refunds = _by_account(
        SupplierRefund.objects.filter(cash_account__in=accounts), "cash_account_id", as_of
    )
    return {
        cash.pk: receipts.get(cash.pk, 0)
        - payments.get(cash.pk, 0)
        + transfers_in.get(cash.pk, 0)
        - transfers_out.get(cash.pk, 0)
        + corrections.get(cash.pk, 0)
        + refunds.get(cash.pk, 0)
        for cash in accounts
    }


def control_reconciliation(authority: Authority, as_of: date) -> list[ControlRow]:
    """The S07 control accounts and the cash accounts the viewer may see (inactive ones too, as
    they may still hold a balance), as of a date. The expense-payable, receipt and correction
    controls mix every cash account, so they are shown only to a viewer who may see all of them
    (D07-11). A visible cash account that has ever had a line the viewer may not see has both
    balances withheld at every ``as_of`` (two readings a day apart would otherwise give the hidden
    movement less the visible ones); whether they differ is still said (D07-25)."""

    def build() -> list[ControlRow]:
        held = withholding(authority)
        expenses = _sum(live_as_of(Expense.objects.all(), as_of), "amount_minor")
        allocated = _sum(
            Allocation.objects.filter(
                obligation__kind="expense", document__posting_date__lte=as_of
            ),
            "amount_minor",
        )
        unclassified, sales = _receipt_rows(as_of)
        corrections = _sum(live_as_of(CashCorrection.objects.all(), as_of), "amount_minor")
        rows = []
        if sees_all_cash(authority):
            # Expense payable falls when an expense is paid from any account, a salary-paying
            # one included, so it is a mixed control too (G07-03).
            rows += [
                ControlRow(
                    "Expense payable",
                    _credit_balance("expense_payable", as_of),
                    expenses - allocated,
                ),
                ControlRow(
                    "Unclassified receipts",
                    _credit_balance("unclassified_receipt_control", as_of),
                    unclassified,
                ),
                ControlRow(
                    "Recorded sales receipts",
                    _credit_balance("sales_receipt_control", as_of),
                    sales,
                ),
                ControlRow(
                    "Authorized corrections",
                    _credit_balance("correction_control", as_of),
                    corrections,
                ),
            ]
        visible = visible_cash_accounts(authority, active_only=False)
        nets = {
            row["account_id"]: int(row["d"] or 0) - int(row["c"] or 0)
            for row in JournalLine.objects.filter(
                account_id__in=[c.account_id for c in visible], journal__posting_date__lte=as_of
            )
            .values("account_id")
            .annotate(d=Sum("debit_minor"), c=Sum("credit_minor"))
        }
        rebuilt = _cash_records_of(visible, as_of)
        for cash in visible:
            journal, records = nets.get(cash.account_id, 0), rebuilt[cash.pk]
            if held.mixed(cash):
                rows.append(ControlRow(cash.account.name, WITHHELD, WITHHELD, journal != records))
            else:
                rows.append(ControlRow(cash.account.name, journal, records))
        return rows

    return in_snapshot(build)


def reviewed(close: CashClose) -> CashCloseReview | None:
    return CashCloseReview.objects.filter(close=close).select_related("document").first()
