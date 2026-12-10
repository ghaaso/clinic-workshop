"""S07 screens: Money (UI-49), Expense (UI-52), Cash receipt (UI-53), Internal transfer (UI-54),
Cash close (UI-55) and the PROPOSED control-account reconciliation.

Every posting goes through the services in ``clinic.finance.cash``; a posted command opens
Operation status (UI-62) under its idempotency key, as the S02 screens do. Cash accounts that
pay salaries are listed only to holders of ``cash.full`` (``cash.may_see``), and for anyone else
a figure of a visible account that has ever moved money to or from one (its positions, its
reconciliation balances, its closes' expected and counted amounts) is shown as "withheld"
(``reports.withholding``; D07-23 to D07-27, the rule S09 applies). Amounts are entered in major
units of the one configured currency and converted to minor units here.
"""

from __future__ import annotations

import functools
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any

from django import forms
from django.conf import settings
from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect, render
from django.views.decorators.http import require_http_methods

from clinic.finance import cash, reports
from clinic.finance.ledger import ledger_currency
from clinic.finance.models import (
    CashAccount,
    CashClose,
    CashCorrection,
    CashTransfer,
    Expense,
    ExpenseCategory,
)
from clinic.identity.permissions import Authority, error_response, requires
from clinic.operations.kernel import CommandContext, Outcome
from clinic.operations.models import OperationRecord
from clinic.operations.visibility import NOT_VISIBLE
from clinic.shared import clock
from clinic.shared.errors import ClinicError, ErrorCode
from clinic.shared.money import Money
from clinic.ui.access import requires_any
from clinic.ui.forms import ClinicForm
from clinic.ui.responses import request_id

MONEY_CAPABILITIES = (("money.pay",), ("expense.post",), ("money.receive",), ("cash.close",))
MONEY_CRUMB = {"label": "Money", "url": "/money/"}
RECENT = 10


def _authority(request: HttpRequest) -> Authority:
    return request.authority  # type: ignore[attr-defined, no-any-return]


def _ctx(request: HttpRequest) -> CommandContext:
    return CommandContext(_authority(request), request_id=request_id(request))


def _posted(outcome: Outcome) -> HttpResponse:
    return redirect(f"/operations/{outcome.key}/")


View = Callable[[HttpRequest], HttpResponse]


def replays_posted_key(view: View) -> View:
    """A POST whose operation key this person already posted goes to its Operation status
    (UI-62), as the S02 contract says a retry does, before the form or the page's current
    state is looked at: a retried review, correction or classification is told what happened,
    not that it lacks access or that there is nothing to do (G07-07, G07-12)."""

    @functools.wraps(view)
    def wrapped(request: HttpRequest) -> HttpResponse:
        user = _authority(request).user
        if request.method == "POST" and user is not None:
            key = request.POST.get("key", "")
            if _is_uuid(key) and OperationRecord.objects.filter(pk=key, actor=user).exists():
                return redirect(f"/operations/{uuid.UUID(key)}/")
        return view(request)

    return wrapped


class AmountField(forms.DecimalField):
    """An amount in major units of the configured currency (LCU 120.50), above zero unless
    ``allow_zero``."""

    def __init__(self, *, allow_zero: bool = False, **kwargs: Any) -> None:
        exponent = settings.CLINIC_CURRENCY.exponent  # forms are built at import: no query
        super().__init__(
            max_digits=15,
            decimal_places=exponent,
            min_value=Decimal(0) if allow_zero else Decimal(1).scaleb(-exponent),
            **kwargs,
        )
        self.widget.attrs.setdefault("inputmode", "decimal")


def to_money(value: Decimal) -> Money:
    """Major units to minor units of the running currency; the services refuse it when the
    stored currency differs (CURRENCY_MISMATCH)."""
    currency = settings.CLINIC_CURRENCY
    return Money(int(value.scaleb(currency.exponent)), currency)


def _date_field(label: str, *, required: bool = True) -> forms.DateField:
    return forms.DateField(label=label, required=required, widget=forms.DateInput({"type": "date"}))


def _key_field() -> forms.UUIDField:
    return forms.UUIDField(widget=forms.HiddenInput)


def _account_choices(accounts: list[CashAccount]) -> list[tuple[str, str]]:
    return [(str(a.pk), f"{a.account.name} ({a.get_kind_display()})") for a in accounts]


def _chosen_account(request: HttpRequest, accounts: list[CashAccount]) -> CashAccount | None:
    wanted = request.GET.get("account") or request.POST.get("account") or ""
    for account in accounts:
        if str(account.pk) == wanted:
            return account
    return accounts[0] if accounts else None


class AccountScopeForm(ClinicForm):
    account = forms.ChoiceField(label="Account")


def _scope_form(accounts: list[CashAccount], chosen: CashAccount | None) -> AccountScopeForm:
    form = AccountScopeForm(
        initial={"account": str(chosen.pk) if chosen else ""}, auto_id="scope_%s"
    )
    field = form.fields["account"]
    if isinstance(field, forms.ChoiceField):
        field.choices = _account_choices(accounts)
    return form


# --- UI-49 Money ------------------------------------------------------------------------------


class PeriodForm(ClinicForm):
    start = _date_field("From", required=False)
    end = _date_field("To", required=False)


def _period(request: HttpRequest) -> tuple[PeriodForm, date, date]:
    """The period filter: this month to today unless chosen; an inverted window is refused."""
    today = clock.local_date()
    start, end = today.replace(day=1), today
    form = PeriodForm(request.GET or None, auto_id="period_%s")
    if form.is_bound and form.is_valid():
        start = form.cleaned_data["start"] or start
        end = form.cleaned_data["end"] or end
        if start > end:
            form.add_error("end", "The end of the period cannot be before its start.")
            start, end = today.replace(day=1), today
    return form, start, end


@requires_any(*MONEY_CAPABILITIES)
@require_http_methods(["GET"])
def money(request: HttpRequest) -> HttpResponse:
    authority = _authority(request)
    form, start, end = _period(request)
    summary = reports.money_summary(authority, start, end)
    categories = []
    if authority.has("expense.post"):
        open_text = f"{summary.expenses_open_count} awaiting payment"
        categories.append(("Expenses", "/money/expense/", "Record an expense, paid now or later",
                           open_text))  # fmt: skip
    if authority.has("money.receive"):
        categories.append(("Cash receipts", "/money/receipt/", "Record cash received",
                           f"{summary.unclassified_count} unclassified"))  # fmt: skip
    if authority.has("money.pay", "money.receive"):
        categories.append(("Internal transfers", "/money/transfer/",
                           "Move money between accounts",
                           f"{summary.transfers_count} in the period"))  # fmt: skip
    if authority.has("cash.close"):
        categories.append(("Cash close", "/money/cash-close/",
                           "Count and review an account at a cutoff",
                           f"{summary.awaiting_review_count} awaiting review"))  # fmt: skip
    if authority.has("report.finance"):
        categories.append(("Control reconciliation", "/money/reconciliation/",
                           "Control accounts against their records", "Read only"))  # fmt: skip
    positions = []
    if authority.has("report.finance"):
        held = reports.withholding(authority)
        positions = reports.shown_positions(
            held, reports.visible_cash_accounts(authority), start, end
        )
    withheld = (
        any(p.withheld for p in positions)
        or (authority.has("expense.post") and reports.is_withheld(summary.expenses_open_due))
        or (
            authority.has("cash.close")
            and (
                reports.is_withheld(summary.awaiting_review_variance)
                or reports.is_withheld(summary.to_correct_total)
            )
        )
    )
    return render(
        request,
        "finance/money.html",
        {
            "form": form,
            "start": start,
            "end": end,
            "accounts": reports.visible_cash_accounts(authority),
            "summary": summary,
            "categories": categories,
            "positions": positions,
            "withheld_note": reports.WITHHELD_NOTE if withheld else "",
            "sees": {
                "receipts": authority.has("money.receive"),
                "closes": authority.has("cash.close"),
                "expenses": authority.has("expense.post"),
            },
            "breadcrumb": [{"label": "Money"}],
        },
    )


# --- UI-52 Expense ----------------------------------------------------------------------------


class ExpenseForm(ClinicForm):
    category = forms.ChoiceField(label="Category")
    payee = forms.CharField(
        label="Payee", max_length=120, help_text="Who is owed; a new name is added on first use."
    )
    amount = AmountField(label="Amount")
    due_date = _date_field("Due date", required=False)
    account = forms.CharField(widget=forms.HiddenInput, required=False)
    key = _key_field()


class PayOpenForm(forms.Form):
    """One open expense's Pay button: the amount shown is the amount posted, so a retry with
    the same key replays instead of meeting a smaller amount due."""

    expense = forms.UUIDField()
    account = forms.UUIDField()
    amount_minor = forms.IntegerField(min_value=1)
    key = forms.UUIDField()


@requires("expense.post")
@require_http_methods(["GET", "POST"])
@replays_posted_key
def expense(request: HttpRequest) -> HttpResponse:
    authority = _authority(request)
    accounts = reports.visible_cash_accounts(authority)
    chosen = _chosen_account(request, accounts)
    may_pay = authority.has("money.pay")
    action = request.POST.get("action", "")
    form = ExpenseForm(
        request.POST if action in {"accrue", "pay"} else None,
        initial={"key": uuid.uuid4(), "account": str(chosen.pk) if chosen else ""},
    )
    categories = ExpenseCategory.objects.select_related("expense_account").order_by("name")
    field = form.fields["category"]
    if isinstance(field, forms.ChoiceField):
        field.choices = [(str(c.pk), c.name) for c in categories]
    page_error: ClinicError | None = None
    if action == "pay_open":
        if not may_pay:
            return error_response(request, ClinicError(ErrorCode.FORBIDDEN, NOT_VISIBLE))
        pay = PayOpenForm(request.POST)
        if pay.is_valid():
            row = Expense.objects.filter(pk=pay.cleaned_data["expense"]).first()
            try:
                if row is None:
                    raise ClinicError(ErrorCode.INVALID_VALUE, "That expense was not found.")
                return _posted(
                    cash.pay_expense(
                        _ctx(request),
                        key=pay.cleaned_data["key"],
                        expense_id=row.pk,
                        cash_account_id=pay.cleaned_data["account"],
                        amount=Money(pay.cleaned_data["amount_minor"], ledger_currency()),
                    )
                )
            except ClinicError as error:
                if error.code is ErrorCode.FORBIDDEN:
                    return error_response(request, error)
                page_error = error
        else:
            page_error = ClinicError(ErrorCode.INVALID_VALUE, "Reload the page and try again.")
    elif action in {"accrue", "pay"} and form.is_valid():
        if action == "pay" and not may_pay:
            return error_response(request, ClinicError(ErrorCode.FORBIDDEN, NOT_VISIBLE))
        data = form.cleaned_data
        try:
            return _posted(
                cash.post_expense(
                    _ctx(request),
                    key=data["key"],
                    expense=cash.ExpenseInput(
                        category_id=data["category"],
                        payee=data["payee"],
                        amount=to_money(data["amount"]),
                        due_date=data["due_date"],
                    ),
                    pay_from=(data["account"] or None) if action == "pay" else None,
                )
            )
        except ClinicError as error:
            if error.code is ErrorCode.FORBIDDEN:
                return error_response(request, error)
            form.add_clinic_error(error)
    return render(
        request,
        "finance/expense.html",
        {
            "form": form,
            "scope": _scope_form(accounts, chosen),
            "chosen": chosen,
            "may_pay": may_pay and chosen is not None,
            "open_expenses": [
                (row, due, uuid.uuid4()) for row, due in reports.open_expenses(authority)[:RECENT]
            ],
            "page_error": page_error,
            "has_categories": bool(field.choices)
            if isinstance(field, forms.ChoiceField)
            else False,
            "breadcrumb": [MONEY_CRUMB, {"label": "Expense"}],
        },
    )


# --- UI-53 Cash receipt -----------------------------------------------------------------------

REFERENCE_CHOICES = [
    ("", "No reference (unclassified)"),
    ("bill_book", "Bill-book number"),
    ("external_system", "Patient-entry system reference"),
    ("slip", "Slip or note (stays unclassified)"),
]


class ReceiptForm(ClinicForm):
    amount = AmountField(label="Amount")
    received_date = _date_field("Received date", required=False)
    reference_source = forms.ChoiceField(
        label="Reference type", choices=REFERENCE_CHOICES, required=False
    )
    reference = forms.CharField(
        label="Reference",
        max_length=64,
        required=False,
        help_text="A bill reference links the cash to a bill; it is not proof of cash.",
    )
    account = forms.CharField(widget=forms.HiddenInput, required=False)
    key = _key_field()


class ClassifyForm(ClinicForm):
    reference_source = forms.ChoiceField(label="Reference type", choices=REFERENCE_CHOICES[1:3])
    reference = forms.CharField(label="Sales reference", max_length=64)
    reason = forms.CharField(label="Reason", max_length=300, widget=forms.Textarea({"rows": 2}))
    key = _key_field()


@requires("money.receive")
@require_http_methods(["GET", "POST"])
@replays_posted_key
def receipt(request: HttpRequest) -> HttpResponse:
    authority = _authority(request)
    accounts = reports.visible_cash_accounts(authority)
    unclassified = reports.unclassified_receipts(authority)
    classify_id = request.GET.get("classify", "")
    target = next((r for r in unclassified if str(r.pk) == classify_id), None)
    if classify_id and target is None:
        return error_response(
            request,
            ClinicError(
                ErrorCode.FORBIDDEN, "That receipt is not unclassified or not yours to see."
            ),
        )
    if target is not None:
        form: ClinicForm = ClassifyForm(request.POST or None, initial={"key": uuid.uuid4()})
        if request.method == "POST" and form.is_valid():
            try:
                return _posted(
                    cash.classify_receipt(
                        _ctx(request),
                        key=form.cleaned_data["key"],
                        receipt_id=target.pk,
                        reference_source=form.cleaned_data["reference_source"],
                        reference=form.cleaned_data["reference"],
                        reason=form.cleaned_data["reason"],
                    )
                )
            except ClinicError as error:
                if error.code is ErrorCode.FORBIDDEN:
                    return error_response(request, error)
                form.add_clinic_error(error)
        chosen: CashAccount | None = target.cash_account
    else:
        chosen = _chosen_account(request, accounts)
        form = ReceiptForm(
            request.POST or None,
            initial={"key": uuid.uuid4(), "account": str(chosen.pk) if chosen else ""},
        )
        if request.method == "POST" and form.is_valid():
            data = form.cleaned_data
            try:
                return _posted(
                    cash.receive_cash(
                        _ctx(request),
                        key=data["key"],
                        cash_account_id=data["account"] or "",
                        amount=to_money(data["amount"]),
                        reference_source=data["reference_source"],
                        reference=data["reference"],
                        received_date=data["received_date"],
                    )
                )
            except ClinicError as error:
                if error.code is ErrorCode.FORBIDDEN:
                    return error_response(request, error)
                form.add_clinic_error(error)
    crumb = [MONEY_CRUMB, {"label": "Cash receipt", "url": "/money/receipt/"}]
    return render(
        request,
        "finance/receipt.html",
        {
            "form": form,
            "target": target,
            "scope": _scope_form(accounts, chosen),
            "chosen": chosen,
            "unclassified": unclassified[:RECENT],
            "unclassified_total": sum(r.amount_minor for r in unclassified),
            "breadcrumb": [*crumb, {"label": "Classify"}]
            if target
            else [MONEY_CRUMB, {"label": "Cash receipt"}],
        },
    )


# --- UI-54 Internal transfer ------------------------------------------------------------------


class TransferForm(ClinicForm):
    source = forms.ChoiceField(label="From account")
    target = forms.ChoiceField(label="To account")
    amount = AmountField(label="Amount")
    transfer_date = _date_field("Transfer date", required=False)
    key = _key_field()


@requires("money.pay", "money.receive")
@require_http_methods(["GET", "POST"])
@replays_posted_key
def transfer(request: HttpRequest) -> HttpResponse:
    authority = _authority(request)
    accounts = reports.visible_cash_accounts(authority)
    form = TransferForm(request.POST or None, initial={"key": uuid.uuid4()})
    for name in ("source", "target"):
        field = form.fields[name]
        if isinstance(field, forms.ChoiceField):
            field.choices = _account_choices(accounts)
    if accounts[1:] and not form.is_bound:
        form.initial["target"] = str(accounts[1].pk)
    if request.method == "POST" and form.is_valid():
        data = form.cleaned_data
        try:
            return _posted(
                cash.transfer_cash(
                    _ctx(request),
                    key=data["key"],
                    source_id=data["source"],
                    target_id=data["target"],
                    amount=to_money(data["amount"]),
                    transfer_date=data["transfer_date"],
                )
            )
        except ClinicError as error:
            if error.code is ErrorCode.FORBIDDEN:
                return error_response(request, error)
            form.add_clinic_error(error)
    # filtered in the query, so how many rows are listed says nothing about hidden transfers
    recent = list(
        CashTransfer.objects.filter(source__in=accounts, target__in=accounts)
        .select_related("document", "source__account", "target__account")
        .order_by("-document__posted_at")[:RECENT]
    )
    return render(
        request,
        "finance/transfer.html",
        {
            "form": form,
            "accounts": accounts,
            "recent": recent,
            "breadcrumb": [MONEY_CRUMB, {"label": "Internal transfer"}],
        },
    )


# --- UI-55 Cash close -------------------------------------------------------------------------


class CloseForm(ClinicForm):
    cutoff_date = _date_field("Cutoff")
    counted = AmountField(label="Counted amount", allow_zero=True)
    evidence = forms.CharField(
        label="Evidence", max_length=120, help_text="The count sheet or photo reference."
    )
    account = forms.CharField(widget=forms.HiddenInput, required=False)
    key = _key_field()


class ReviewForm(ClinicForm):
    note = forms.CharField(
        label="Review note", max_length=300, required=False, widget=forms.Textarea({"rows": 2})
    )
    key = _key_field()


class CorrectionForm(ClinicForm):
    amount = AmountField(
        label="Correction amount",
        help_text="Moves recorded cash toward the count; never more than is still to correct.",
    )
    reason = forms.CharField(label="Reason", max_length=300, widget=forms.Textarea({"rows": 2}))
    source = forms.CharField(
        label="Source",
        max_length=120,
        help_text="Where the explanation comes from, for example a found slip.",
    )
    # The signed amount left to correct when the form was drawn: its sign is the direction the
    # button names. The service refuses if it no longer holds (G07-06).
    remaining_minor = forms.IntegerField(widget=forms.HiddenInput)
    key = _key_field()


@dataclass(frozen=True, slots=True)
class CloseRow:
    close: CashClose
    reviewed: bool
    corrected: int
    uncorrected: int
    superseded: bool
    # The recorded-cash figures as this viewer is shown them: withheld for every close of an
    # account that has ever had a line the viewer may not see (D07-26).
    figures: reports.CloseFigures

    @property
    def expected(self) -> reports.Shown:
        return self.figures.expected

    @property
    def counted(self) -> reports.Shown:
        return self.figures.counted

    @property
    def variance(self) -> reports.Shown:
        return self.figures.variance

    @property
    def left_to_correct(self) -> reports.Shown:
        return self.figures.uncorrected

    @property
    def late(self) -> reports.Shown:
        return self.figures.late

    @property
    def withheld(self) -> bool:
        return self.figures.withheld


def _close_row(held: reports.Withholding, close: CashClose) -> CloseRow:
    corrected = cash.corrected_so_far(close)
    return CloseRow(
        close=close,
        reviewed=reports.reviewed(close) is not None,
        corrected=corrected,
        uncorrected=cash.correctable(close),
        superseded=cash.superseded(close),
        figures=reports.close_figures(held, close),
    )


def _close_rows(held: reports.Withholding, closes: list[CashClose]) -> list[CloseRow]:
    """``_close_row`` of each close in a list, from a fixed number of queries whatever the
    number of closes (query follow-up of S11 N1): the same figures."""
    ids = [close.pk for close in closes]
    corrected = reports.corrected_by_close(ids)
    done = reports.reviewed_ids(ids)
    latest = reports.latest_of_accounts({close.cash_account_id for close in closes})
    late = reports.late_changes([c for c in closes if not held.mixed(c.cash_account)])
    rows = []
    for close in closes:
        left = close.variance_minor - corrected[close.pk]
        newest = latest.get(close.cash_account_id)
        rows.append(
            CloseRow(
                close=close,
                reviewed=close.pk in done,
                corrected=corrected[close.pk],
                uncorrected=left,
                superseded=newest is not None and newest != close.pk,
                figures=reports.close_figures(held, close, left=left, late=late.get(close.pk)),
            )
        )
    return rows


def _close_action(request: HttpRequest, close: CashClose, form: ClinicForm) -> HttpResponse | None:
    """Review or correct one close; None to render the page with the form's errors."""
    if not form.is_valid():
        return None
    data = form.cleaned_data
    try:
        if isinstance(form, ReviewForm):
            outcome = cash.review_cash_close(
                _ctx(request), key=data["key"], close_id=close.pk, note=data["note"]
            )
        else:
            outcome = cash.correct_cash(
                _ctx(request),
                key=data["key"],
                close_id=close.pk,
                amount=to_money(data["amount"]),
                reason=data["reason"],
                source=data["source"],
                expected_remaining=data["remaining_minor"],
            )
    except ClinicError as error:
        if error.code is ErrorCode.FORBIDDEN:
            return error_response(request, error)
        form.add_clinic_error(error)
        return None
    return _posted(outcome)


@requires("cash.close")
@require_http_methods(["GET", "POST"])
@replays_posted_key
def cash_close(request: HttpRequest) -> HttpResponse:
    authority = _authority(request)
    accounts = reports.visible_cash_accounts(authority)
    close_id = request.GET.get("close", "")
    selected: CashClose | None = None
    if close_id:
        selected = (
            CashClose.objects.select_related("cash_account__account", "document__posted_by")
            .filter(pk=close_id)
            .first()
            if _is_uuid(close_id)
            else None
        )
        if selected is None or not cash.may_see(authority, selected.cash_account):
            return error_response(request, ClinicError(ErrorCode.FORBIDDEN, NOT_VISIBLE))
    period_form, start, end = _period(request)
    held = reports.withholding(authority)
    if selected is not None:
        row = _close_row(held, selected)
        maker = authority.user is not None and selected.document.posted_by_id == authority.user.pk
        carries = authority.user is not None and authority.user.pk in cash.carried_makers(selected)
        form: ClinicForm | None = None
        if not row.reviewed and not maker and not row.superseded:
            form = ReviewForm(request.POST or None, initial={"key": uuid.uuid4()})
        elif (
            row.reviewed
            and row.uncorrected != 0
            and not row.superseded
            and not carries
            # the form carries the amount left to correct and names its direction: a viewer from
            # whom the close's amounts are withheld is not offered it (D07-26)
            and not row.withheld
        ):
            form = CorrectionForm(
                request.POST or None,
                initial={"key": uuid.uuid4(), "remaining_minor": row.uncorrected},
            )
        if request.method == "POST":
            if form is None:
                return error_response(
                    request,
                    ClinicError(ErrorCode.VERSION_CONFLICT, "Nothing to do for this close now."),
                )
            done = _close_action(request, selected, form)
            if done is not None:
                return done
        return render(
            request,
            "finance/cash_close_detail.html",
            {
                "row": row,
                "form": form,
                "maker": maker,
                "carries": carries and not maker,
                "corrections": CashCorrection.objects.filter(close=selected)
                .select_related("document")
                .order_by("document__posted_at"),
                "withheld_note": reports.WITHHELD_NOTE if row.withheld else "",
                "breadcrumb": [
                    MONEY_CRUMB,
                    {"label": "Cash close", "url": "/money/cash-close/"},
                    {"label": selected.document.number},
                ],
            },
        )
    chosen = _chosen_account(request, accounts)
    form = CloseForm(
        request.POST or None,
        initial={
            "key": uuid.uuid4(),
            "account": str(chosen.pk) if chosen else "",
            "cutoff_date": clock.local_date(),
        },
    )
    if request.method == "POST" and form.is_valid():
        data = form.cleaned_data
        try:
            return _posted(
                cash.record_cash_close(
                    _ctx(request),
                    key=data["key"],
                    cash_account_id=data["account"] or "",
                    cutoff_date=data["cutoff_date"],
                    counted=to_money(data["counted"]),
                    evidence=data["evidence"],
                )
            )
        except ClinicError as error:
            if error.code is ErrorCode.FORBIDDEN:
                return error_response(request, error)
            form.add_clinic_error(error)
    closes = []
    if chosen is not None:
        closes = _close_rows(
            held,
            list(
                CashClose.objects.filter(
                    cash_account=chosen, cutoff_date__gte=start, cutoff_date__lte=end
                )
                .select_related("document", "cash_account__account")
                .order_by("-cutoff_date")
            ),
        )
    return render(
        request,
        "finance/cash_close.html",
        {
            "form": form,
            "scope": _scope_form(accounts, chosen),
            "period_form": period_form,
            "start": start,
            "end": end,
            "chosen": chosen,
            "closes": closes,
            # the same for every period of the account, so the note marks no date
            "withheld_note": reports.WITHHELD_NOTE
            if chosen is not None and held.mixed(chosen)
            else "",
            "breadcrumb": [MONEY_CRUMB, {"label": "Cash close"}],
        },
    )


def _has_any(authority: Authority, groups: tuple[tuple[str, ...], ...]) -> bool:
    return any(authority.has(*group) for group in groups)


def _is_uuid(text: str) -> bool:
    try:
        uuid.UUID(text)
    except ValueError:
        return False
    return True


# --- PROPOSED control-account reconciliation --------------------------------------------------


class AsOfForm(ClinicForm):
    as_of = _date_field("As of", required=False)


@requires("report.finance")
@require_http_methods(["GET"])
def reconciliation(request: HttpRequest) -> HttpResponse:
    authority = _authority(request)
    form = AsOfForm(request.GET or None)
    as_of = clock.local_date()
    if form.is_bound and form.is_valid() and form.cleaned_data["as_of"]:
        as_of = form.cleaned_data["as_of"]
    rows = reports.control_reconciliation(authority, as_of)
    return render(
        request,
        "finance/reconciliation.html",
        {
            "form": form,
            "as_of": as_of,
            "rows": rows,
            "differences": sum(1 for row in rows if row.differs),
            "sees_all": reports.sees_all_cash(authority),
            "withheld_note": reports.WITHHELD_NOTE if any(r.withheld for r in rows) else "",
            # No breadcrumb leads to a page the viewer is refused (UI track rule, G07-16).
            "breadcrumb": [
                *([MONEY_CRUMB] if _has_any(authority, MONEY_CAPABILITIES) else []),
                {"label": "Control reconciliation"},
            ],
        },
    )
