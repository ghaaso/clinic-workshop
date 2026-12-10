"""S08 screens: Pay (UI-58), Pay accrual approval (UI-59) and the PROPOSED pay forms.

Every route needs ``payroll.read`` before anything is looked up, so a person without it gets the
same FORBIDDEN for every pay address, existing or not, and nothing about any record (the
refusal is recorded by ``requires``). A holder asking for an unknown record gets a 404 with the
same envelope, whatever the reason. Every change goes through the services, which check their
own capabilities again; a posted command opens Operation status (UI-62) under its key, as the
S02 screens do. Pages carry ``Cache-Control: no-store`` (the UI middleware). Amounts are entered
in major units of the one configured currency.

Each page is one ``people/pay_screen.html`` page in the four-region budget, registered in
``clinic.ui.screens``; a form draws at most four visible fields (section 4 of the UI design).
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Final

from django import forms
from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect, render
from django.views.decorators.http import require_http_methods

from clinic.finance.supplier_views import (
    authority_of,
    cell,
    command_context,
    notice,
    piece,
    posted,
    replays_key,
    show_error,
    step,
)
from clinic.finance.templatetags.finance_tags import money
from clinic.finance.views import AmountField, to_money
from clinic.identity.models import User
from clinic.identity.permissions import Authority, error_response, requires
from clinic.people import access, accruals, payments, staff
from clinic.people.models import ACCRUAL_TYPES, Employee, PayAccrual, PayPeriod
from clinic.shared.errors import ClinicError, ErrorCode
from clinic.ui.crumbs import climbable
from clinic.ui.forest import breadcrumb
from clinic.ui.forms import ClinicForm
from clinic.ui.responses import render_error
from clinic.ui.screens import BY_KEY

SLOTS: Final = ("R1", "R2", "R3", "R4")
PAY: Final = "/pay/"
RECENT: Final = 20
ACCESS_NOTICE: Final = (
    "Restricted to holders of the payroll permissions; staff records are synthetic (SYN-) until "
    "the clinic confirms its pay arrangements."
)
REAL_ACCESS_NOTICE: Final = (
    "Restricted to holders of the payroll permissions; real staff records are authorized."
)


def access_notice() -> str:
    """D08-02 as amended (D11-18): the notice follows the owner's staff-records authorization."""
    return ACCESS_NOTICE if staff.synthetic_only() else REAL_ACCESS_NOTICE


CASH_ONLY: Final = "Single payments are shown only to holders of full cash access."
# Badge kinds for the states the pay screens show (UI design section 4, rule 4).
STATE_KINDS: Final = {
    "Draft, awaiting approval": "checking",
    "Unpaid": "held",
    "Partly paid": "held",
    "Paid": "posted",
    "Nothing due": "info",
    "Reversed": "info",
    "Abandoned": "draft",
    "Standing": "posted",
    "Posted": "posted",
}
REVERSAL_NOTE: Final = (
    "Reversing is done from the document in History, by a holder of the approval permission who "
    "neither prepared nor approved it. Reversing a correction restores the version before it. "
    "Reversing the original, once every later version is reversed, frees its pay period and "
    "source for a new accrual."
)
NOT_BANK: Final = (
    "Not a bank action: approving records the amount owed as payroll expense and payroll "
    "payable. No money moves; a payment is recorded separately once it was made."
)
PAYMENT_NOTICE: Final = (
    "This records a payment that was already made from a salary account. It is not a bank "
    "instruction and sends nothing."
)
NO_DEDUCTION: Final = (
    "Pay is never reduced because of a stock difference, a missing-medicine bill or a cash "
    "variance. A correction below what was already paid is refused, never turned into a debt."
)


def _page(
    request: HttpRequest, screen: str, heading: str, crumbs: list[dict[str, str]], **context: Any
) -> HttpResponse:
    drawn = tuple(slot for slot in SLOTS if context.get(slot.lower()))
    if drawn != BY_KEY[screen].regions:
        raise RuntimeError(f"{screen} would draw {drawn}, registered {BY_KEY[screen].regions}.")
    if crumbs and "url" in crumbs[-1]:
        crumbs = [*crumbs[:-1], {"label": crumbs[-1]["label"]}]
    return render(
        request, "people/pay_screen.html", {"heading": heading, "breadcrumb": crumbs, **context}
    )


def _not_found(request: HttpRequest) -> HttpResponse:
    """The one answer for a pay record that is missing (the caller holds payroll.read)."""
    response = render_error(request, access.not_found())
    response.status_code = 404
    return response


def _refused(request: HttpRequest, error: ClinicError) -> HttpResponse:
    if error.code is ErrorCode.FORBIDDEN:
        return error_response(request, error)
    return render_error(request, error)


def _date(label: str, *, required: bool = True) -> forms.DateField:
    return forms.DateField(label=label, required=required, widget=forms.DateInput({"type": "date"}))


def _crumbs(authority: Authority, screen: str = "UI-58", record: str = "") -> list[dict[str, str]]:
    """The person's own path to the screen from the forest (G08-12, G08-26), through
    ``climbable`` (the polish follow-up's rule): no entry leads to a page they cannot open.

    ``record`` labels the accrual record (UI-71). In the menu it is a later step of preparing an
    accrual (UI-70), which a reader may not open, so its trail climbs from Pay instead and ends
    with the record's own label."""
    capabilities = authority.capabilities
    if record:
        path = breadcrumb("UI-58", capabilities=capabilities)
        path[-1] = {"label": path[-1]["label"], "url": PAY}
        path.append({"label": record})
    else:
        path = breadcrumb(screen, capabilities=capabilities)
    return climbable(capabilities, path)


def _num(label: str, minor: int | None) -> dict[str, Any]:
    return {**cell(label, money(minor)), "num": True}


def _badge(label: str, text: str) -> dict[str, Any]:
    return {**cell(label, text), "status": STATE_KINDS.get(text, "draft")}


def _latest_standing_document(original: PayAccrual) -> Any:
    standing = accruals.standing_versions(original)
    return standing[-1].posted_document if standing else None


def _period_name(period: PayPeriod) -> str:
    return f"{period.employee.staff_code}, {period}"


def _state(original: PayAccrual) -> str:
    if original.status == "draft":
        return "Draft, awaiting approval"
    if original.status == "abandoned":
        return "Abandoned"
    return accruals.figures(original).state.capitalize()


def _record_url(accrual: PayAccrual) -> str:
    return f"/pay/accruals/{accrual.pk}/"


def _uuid(text: str | None) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(text))
    except ValueError:
        return None


def _whole(value: str | None) -> int:
    """A posted version or line number; anything malformed reads as 0, which the services refuse
    as a stale version or an unknown line (review round 1, finding 7)."""
    text = (value or "").strip()
    return int(text) if text.isdigit() and len(text) < 10 else 0


# --- UI-58 Pay ---------------------------------------------------------------------------------


@requires(access.READ)
@require_http_methods(["GET"])
def pay_home(request: HttpRequest) -> HttpResponse:
    authority = authority_of(request)
    rows = []
    for original in (
        accruals.originals()
        .select_related("employee", "period")
        .order_by("-period__start", "employee__staff_code")
    ):
        if original.status == "abandoned":
            continue
        figures = accruals.figures(original)
        rows.append(
            [
                cell("Staff record", original.employee.staff_code, _record_url(original)),
                cell("Period", original.period),
                _num("Approved", figures.approved)
                if original.status == "posted"
                else cell("Approved", "Not approved"),
                _num("Paid", figures.paid),
                _num("Outstanding", figures.due),
                _badge("State", _state(original)),
            ]
        )
    actions = []
    if authority.has(access.WRITE):
        actions += [
            {"label": "Prepare an accrual", "url": "/pay/accruals/new/"},
            {"label": "Staff records and periods", "url": "/pay/staff/"},
        ]
    if authority.has(access.APPROVE):
        actions.append({"label": "Approve accruals", "url": "/pay/approvals/"})
    if authority.has(access.PAY, "cash.full"):
        actions.append({"label": "Record a payment", "url": "/pay/payments/new/"})
    if not actions:
        actions.append({"label": "Prepare an accrual", "reason": "You may read pay records only."})
    events: list[tuple[Any, list[dict[str, Any]]]] = []
    # Single payments are movements of the salary account: their numbers, dates and amounts need
    # cash.full as well (D08-14, review round 1, finding 4). Paid totals per accrual stay.
    with_cash = authority.has("cash.full")
    for line in payments.recent_lines(authority) if with_cash else []:
        paid = line.pay_payment
        events.append(
            (
                paid.document.posted_at,
                [
                    cell("What", "Payment"),
                    cell("Document", paid.document.number),
                    cell("Staff record", paid.employee.staff_code),
                    _num("Amount", line.amount_minor),
                    cell("Note", "Reversed" if payments.is_reversed_line(line) else "Paid"),
                ],
            )
        )
    # Payments of opening balances (D08-26), under the same cash.full rule as single payments.
    for opening_line in payments.recent_opening_lines(authority) if with_cash else []:
        paid = opening_line.pay_payment
        events.append(
            (
                paid.document.posted_at,
                [
                    cell("What", "Payment of an opening balance"),
                    cell("Document", paid.document.number),
                    cell("Staff record", paid.employee.staff_code),
                    _num("Amount", opening_line.amount_minor),
                    cell("Note", "Reversed" if payments.is_reversed_line(opening_line) else "Paid"),
                ],
            )
        )
    for version in accruals.recent_corrections(authority):
        document = version.posted_document
        events.append(
            (
                document.posted_at if document else None,
                [
                    cell("What", f"Correction v{version.version_no}"),
                    cell("Document", document.number if document else "", _record_url(version)),
                    cell("Staff record", version.employee.staff_code),
                    _num("Amount", version.delta_minor),
                    cell("Note", version.reason),
                ],
            )
        )
    events.sort(key=lambda event: event[0], reverse=True)
    return _page(
        request,
        "pay",
        "Pay",
        _crumbs(authority),
        r1={
            "label": "Access and periods",
            "facts": [
                ["Access", "Payroll permission holders only"],
                [
                    "Staff records",
                    f"{Employee.objects.count()}, synthetic (SYN-) only"
                    if staff.synthetic_only()
                    else f"{Employee.objects.count()}, real records authorized",
                ],
                ["Pay periods", "Set per staff record; the clinic has not fixed a length"],
                ["Policy", accruals.POLICY_LABEL],
            ],
        },
        r2={"label": "What you can do", "actions": actions},
        r3={
            "label": "Accruals",
            "columns": ["Staff record", "Period", "Approved", "Paid", "Outstanding", "State"],
            "num": ["Approved", "Paid", "Outstanding"],
            "rows": rows,
            "empty_text": "No pay accrual yet.",
        },
        # Without cash.full the single payments are left out, so the region says so instead of
        # showing an empty list under a payments caption (G08-04).
        r4={
            "label": "Corrections and payment history" if with_cash else "Corrections",
            "notices": [notice("info", NO_DEDUCTION)],
            "text": "" if with_cash else CASH_ONLY,
            "table": {
                "label": "Corrections and payments" if with_cash else "Corrections",
                "caption": f"Latest {RECENT}, newest first",
                "columns": ["What", "Document", "Staff record", "Amount", "Note"],
                "num": ["Amount"],
                "rows": [row for _, row in events[:RECENT]],
                "empty_text": "No correction or payment yet."
                if with_cash
                else "No correction yet.",
            },
        },
    )


# --- UI-59 Pay accrual approval -----------------------------------------------------------------


class ApproveForm(ClinicForm):
    confirm = forms.BooleanField(
        label="I checked the staff record, period, amounts and reasons shown here"
    )


@requires(access.READ, access.APPROVE)
@require_http_methods(["GET", "POST"])
@replays_key
def approval(request: HttpRequest) -> HttpResponse:
    authority = authority_of(request)
    data = request.POST if request.method == "POST" else request.GET
    chosen = _uuid(data.get("accrual")) if data.get("accrual") else None
    waiting = accruals.awaiting_approval(authority)
    crumbs = _crumbs(authority, screen="UI-59")
    r1 = {
        "label": "Policy",
        "facts": [
            ["Policy", accruals.POLICY_LABEL],
            ["Rule", "The person who prepared an accrual does not approve it."],
        ],
    }
    r4 = {"label": "Not a bank action", "notices": [notice("warn", NOT_BANK)]}
    if chosen is None:
        if data.get("accrual"):
            return _not_found(request)
        return _page(
            request,
            "pay_approval",
            "Pay accrual approval",
            crumbs,
            r1=r1,
            r2={
                "label": "Awaiting approval",
                "table": {
                    "label": "Drafts awaiting approval",
                    "columns": ["Staff record", "Period", "Prepared by"],
                    "rows": [
                        [
                            cell(
                                "Staff record",
                                f"{d.employee.staff_code} v{d.version_no}",
                                f"/pay/approvals/?accrual={d.pk}",
                            ),
                            cell("Period", d.period),
                            cell("Prepared by", d.created_by.username),
                        ]
                        for d in waiting
                    ],
                    "empty_text": "Nothing is awaiting approval.",
                },
            },
            r4=r4,
        )
    draft = next((d for d in waiting if d.pk == chosen), None)
    if draft is None:
        return _not_found(request)
    form = ApproveForm(request.POST if request.method == "POST" else None)
    if request.method == "POST" and form.is_valid():
        try:
            outcome = accruals.approve(
                command_context(request),
                key=request.POST.get("key") or uuid.uuid4(),
                accrual_id=draft.pk,
                version=_whole(request.POST.get("version")),
            )
        except ClinicError as error:
            if error.code is ErrorCode.FORBIDDEN:
                return error_response(request, error)
            show_error([form], error)
        else:
            return posted(outcome)
    components = list(draft.components.order_by("line_no"))
    current = None
    if draft.previous_id is not None and draft.corrects is not None:
        current = accruals.figures(draft.corrects).approved
    facts = [
        ["Staff record", f"{draft.employee.staff_code} ({draft.employee.label})"],
        ["Period", str(draft.period)],
        [
            "Version",
            f"v{draft.version_no}" + (f", correcting: {draft.reason}" if draft.reason else ""),
        ],
        ["Base amount", money(draft.base_minor)],
        ["Net to approve", money(accruals.net_of(draft))],
        [
            "Source",
            draft.source_reference or (draft.corrects.source_reference if draft.corrects else ""),
        ],
    ]
    if current is not None:
        facts.insert(5, ["Currently approved", money(current)])
    return _page(
        request,
        "pay_approval",
        "Pay accrual approval",
        crumbs,
        r1=r1,
        r2={
            "label": "Employee, period, components and reasons",
            "facts": facts,
            "table": {
                "label": "Components",
                "columns": ["Line", "Kind", "Label", "Amount", "Reason"],
                "num": ["Amount"],
                "rows": [
                    [
                        cell("Line", c.line_no),
                        cell("Kind", c.kind),
                        cell("Label", c.label),
                        _num("Amount", c.amount_minor),
                        cell("Reason", c.reason),
                    ]
                    for c in components
                ],
                "empty_text": "No component lines: the net is the base amount.",
            },
            "blocks": [
                piece(
                    [step(form, 1, 1, "Approve")],
                    submit="Approve and post",
                    hidden=[
                        ("key", request.POST.get("key") or uuid.uuid4()),
                        ("version", draft.version),
                        ("accrual", draft.pk),
                    ],
                    cancel="/pay/approvals/",
                    disabled=(
                        "You prepared this accrual; another approver approves it."
                        if draft.created_by_id == authority.user.pk  # type: ignore[union-attr]
                        else ""
                    ),
                )
            ],
        },
        r4=r4,
    )


# --- PROPOSED: staff records and periods ----------------------------------------------------------


class StaffForm(ClinicForm):
    staff_code = forms.CharField(label="Staff code (SYN-...)", max_length=32)
    label = forms.CharField(label="Label (SYN ...)", max_length=120)
    person = forms.ChoiceField(label="Linked sign-in account (optional)", required=False)

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        if not staff.synthetic_only():  # D11-18: the owner authorized real staff records
            self.fields["staff_code"].label = "Staff code"
            self.fields["label"].label = "Label"


class PeriodForm(ClinicForm):
    employee = forms.ChoiceField(label="Staff record")
    start = _date("First day")
    end = _date("Last day")


def _staff_forms(request: HttpRequest) -> tuple[StaffForm, PeriodForm]:
    which = request.POST.get("form") if request.method == "POST" else None
    staff_form = StaffForm(request.POST if which == "staff" else None, prefix="staff")
    period_form = PeriodForm(request.POST if which == "period" else None, prefix="period")
    person_field = staff_form.fields["person"]
    if isinstance(person_field, forms.ChoiceField):
        person_field.choices = [("", "None")] + [
            (str(u.pk), u.username)
            for u in User.objects.filter(is_active=True).order_by("username")
        ]
    employee_field = period_form.fields["employee"]
    if isinstance(employee_field, forms.ChoiceField):
        employee_field.choices = [
            (str(e.pk), e.staff_code) for e in Employee.objects.order_by("staff_code")
        ]
    return staff_form, period_form


@requires(access.READ, access.WRITE)
@require_http_methods(["GET", "POST"])
def staff_records(request: HttpRequest) -> HttpResponse:
    authority = authority_of(request)
    staff_form, period_form = _staff_forms(request)
    try:
        if staff_form.is_bound and staff_form.is_valid():
            data = staff_form.cleaned_data
            staff.create_employee(
                authority,
                staff_code=data["staff_code"],
                label=data["label"],
                person_id=data["person"] or None,
            )
            return redirect("/pay/staff/")
        if period_form.is_bound and period_form.is_valid():
            data = period_form.cleaned_data
            staff.add_period(
                authority, employee_id=data["employee"], start=data["start"], end=data["end"]
            )
            return redirect("/pay/staff/")
    except ClinicError as error:
        if error.code is ErrorCode.FORBIDDEN:
            return error_response(request, error)
        show_error([staff_form if staff_form.is_bound else period_form], error)
    rows = []
    for employee in staff.employees(authority):
        periods = ", ".join(str(p) for p in employee.periods.order_by("start"))
        rows.append(
            [
                cell("Staff code", employee.staff_code),
                cell("Label", employee.label),
                cell("Linked account", "Yes" if employee.person_id else "No"),
                cell("Periods", periods or "None"),
            ]
        )
    return _page(
        request,
        "pay_staff",
        "Staff records and periods",
        _crumbs(authority, "UI-69"),
        r1={"label": "Access", "text": access_notice()},
        r2={
            "label": "Add",
            "blocks": [
                piece(
                    [step(staff_form, 1, 1, "Staff record")],
                    submit="Add staff record",
                    hidden=[("form", "staff")],
                ),
                piece(
                    [step(period_form, 1, 1, "Pay period")],
                    submit="Add pay period",
                    hidden=[("form", "period")],
                ),
            ],
        },
        r3={
            "label": "Staff records",
            "columns": ["Staff code", "Label", "Linked account", "Periods"],
            "rows": rows,
            "empty_text": "No staff record yet.",
        },
        r4={
            "label": "Not recorded here",
            "notices": [
                notice(
                    "info",
                    "A staff record states no role, contract, headcount or benefit; periods of "
                    "one record never overlap.",
                )
            ],
        },
    )


# --- PROPOSED: prepare an accrual -----------------------------------------------------------------


class AccrualForm(ClinicForm):
    period = forms.ChoiceField(label="Staff record and pay period")
    base = AmountField(label="Agreed base amount", allow_zero=True)
    source_reference = forms.CharField(label="Source reference (pay sheet line)", max_length=64)
    due_date = _date("Due date", required=False)


@requires(access.READ, access.WRITE)
@require_http_methods(["GET", "POST"])
def accrual_new(request: HttpRequest) -> HttpResponse:
    authority = authority_of(request)
    form = AccrualForm(request.POST if request.method == "POST" else None)
    field = form.fields["period"]
    if isinstance(field, forms.ChoiceField):
        field.choices = [
            (str(p.pk), _period_name(p))
            for p in PayPeriod.objects.select_related("employee").order_by(
                "employee__staff_code", "start"
            )
        ]
    if form.is_bound and form.is_valid():
        data = form.cleaned_data
        try:
            draft = accruals.start_accrual(
                authority,
                period_id=data["period"],
                base=to_money(data["base"]),
                source_reference=data["source_reference"],
                due_date=data["due_date"],
                accrual_type=ACCRUAL_TYPES[0][0],
            )
        except ClinicError as error:
            if error.code is ErrorCode.FORBIDDEN:
                return error_response(request, error)
            show_error([form], error, {"source": "source_reference"})
        else:
            return redirect(_record_url(draft))
    return _page(
        request,
        "pay_accrual_new",
        "Prepare a pay accrual",
        _crumbs(authority, "UI-70"),
        r1={"label": "Access", "text": access_notice()},
        r2={
            "label": "Accrual",
            "blocks": [piece([step(form, 1, 1, "Accrual")], submit="Save draft", cancel=PAY)],
        },
        r4={
            "label": "What happens next",
            "notices": [
                notice(
                    "info",
                    "A draft has no effect. Add any agreed additions or reductions with their "
                    "reasons, then another holder of the approval permission approves it.",
                )
            ],
        },
    )


# --- PROPOSED: the accrual record (draft lines, versions, corrections, payments) ---------------


class ComponentForm(ClinicForm):
    kind = forms.ChoiceField(
        label="Line", choices=[("addition", "Addition"), ("reduction", "Reduction")]
    )
    label = forms.CharField(label="Label", max_length=80)
    amount = AmountField(label="Amount")
    reason = forms.CharField(label="Reason", max_length=300)


class AbandonForm(ClinicForm):
    reason = forms.CharField(label="Reason for abandoning", max_length=300)


class CorrectionForm(ClinicForm):
    base = AmountField(label="Corrected base amount", allow_zero=True)
    reason = forms.CharField(label="Reason for the correction", max_length=300)


def _record_forms(request: HttpRequest) -> tuple[str, ComponentForm, AbandonForm, CorrectionForm]:
    which = request.POST.get("form", "") if request.method == "POST" else ""
    return (
        which,
        ComponentForm(request.POST if which == "component" else None, prefix="line"),
        AbandonForm(request.POST if which == "abandon" else None, prefix="abandon"),
        CorrectionForm(request.POST if which == "correct" else None, prefix="correct"),
    )


def _apply(
    request: HttpRequest, authority: Authority, accrual: PayAccrual, forms_: Sequence[Any]
) -> HttpResponse | None:
    """Run the change the POST names; None when the page is drawn again with its errors."""
    which, line, abandon, correction = forms_
    version = _whole(request.POST.get("version"))
    try:
        if which == "component" and line.is_valid():
            accruals.add_component(
                authority,
                accrual.pk,
                version,
                kind=line.cleaned_data["kind"],
                amount=to_money(line.cleaned_data["amount"]),
                label=line.cleaned_data["label"],
                reason=line.cleaned_data["reason"],
            )
            return redirect(_record_url(accrual))
        if which == "remove":
            accruals.remove_component(
                authority, accrual.pk, version, line_no=_whole(request.POST.get("line_no"))
            )
            return redirect(_record_url(accrual))
        if which == "abandon" and abandon.is_valid():
            accruals.abandon(authority, accrual.pk, version, reason=abandon.cleaned_data["reason"])
            return redirect(PAY)
        if which == "correct" and correction.is_valid():
            draft = accruals.start_correction(
                authority,
                accrual_id=accrual.pk,
                base=to_money(correction.cleaned_data["base"]),
                reason=correction.cleaned_data["reason"],
            )
            return redirect(_record_url(draft))
    except ClinicError as error:
        if error.code is ErrorCode.FORBIDDEN:
            return error_response(request, error)
        target = {"component": line, "abandon": abandon, "correct": correction}.get(which, line)
        if not target.is_bound:  # "remove" has no form of its own; its refusal shows on the lines
            target.full_clean()
            target.cleaned_data = {}
        show_error([target], error)
    return None


@requires(access.READ)
@require_http_methods(["GET", "POST"])
def accrual_record(request: HttpRequest, accrual_id: uuid.UUID) -> HttpResponse:
    authority = authority_of(request)
    try:
        accrual = accruals.accrual(authority, accrual_id)
    except ClinicError:
        return _not_found(request)
    forms_ = _record_forms(request)
    if request.method == "POST":
        if not authority.has(access.WRITE):
            return error_response(request, access.not_found())
        done = _apply(request, authority, accrual, forms_)
        if done is not None:
            return done
    _, line_form, abandon_form, correction_form = forms_
    original = accrual.corrects or accrual
    own_draft = accrual.status == "draft" and accrual.created_by_id == authority.user.pk  # type: ignore[union-attr]
    blocks = []
    if own_draft:
        blocks = [
            piece(
                [step(line_form, 1, 1, "Addition or reduction")],
                submit="Add line",
                hidden=[("form", "component"), ("version", accrual.version)],
            ),
            piece(
                [step(abandon_form, 1, 1, "Abandon")],
                submit="Abandon draft",
                hidden=[("form", "abandon"), ("version", accrual.version)],
            ),
        ]
    elif accrual.status == "posted" and accrual.pk == original.pk and authority.has(access.WRITE):
        blocks = [
            piece(
                [step(correction_form, 1, 1, "Correction")],
                submit="Prepare correction",
                hidden=[("form", "correct")],
            )
        ]
    actions = []
    figures = accruals.figures(original)
    with_cash = authority.has("cash.full")
    # Not on one's own pay record, which the payment page neither lists nor opens (D08-26).
    if (
        original.status == "posted"
        and figures.due > 0
        and authority.has(access.PAY, "cash.full")
        and original.employee_id not in _own_records(authority)
    ):
        actions.append(
            {"label": "Record a payment", "url": f"/pay/payments/new/?accrual={original.pk}"}
        )
    if accrual.status == "draft" and authority.has(access.APPROVE) and not own_draft:
        actions.append(
            {"label": "Review for approval", "url": f"/pay/approvals/?accrual={accrual.pk}"}
        )
    lines = [
        [
            cell("Line", c.line_no),
            cell("Kind", c.kind),
            cell("Label", c.label),
            _num("Amount", c.amount_minor),
            cell("Reason", c.reason),
        ]
        + (
            [
                {
                    "label": "Remove",
                    "text": "",
                    "remove": {
                        "label": "Remove",
                        "hidden": [
                            ("form", "remove"),
                            ("version", accrual.version),
                            ("line_no", c.line_no),
                        ],
                    },
                }
            ]
            if own_draft
            else []
        )
        for c in accrual.components.order_by("line_no")
    ]
    # One combined table, newest first (G08-11): every posted version, and for cash.full holders
    # every payment, so neither a payer nor a reader loses the correction chain.
    events: list[tuple[Any, list[dict[str, Any]]]] = []
    for v in accruals.versions(original):
        document = v.posted_document
        events.append(
            (
                (document.posted_at, document.number) if document else (None, ""),
                [
                    cell("What", f"Version {v.version_no}, net {money(v.net_minor)}"),
                    cell("Document", document.number if document else ""),
                    _num("Amount", v.delta_minor),
                    cell("Date", f"{document.posting_date:%Y-%m-%d}" if document else ""),
                    _badge(
                        "State",
                        "Reversed" if accruals.is_reversed(v.posted_document_id) else "Standing",
                    ),
                ],
            )
        )
    for line in payments.payment_history(authority, original) if with_cash else []:
        paid = line.pay_payment.document
        events.append(
            (
                (paid.posted_at, paid.number),
                [
                    cell("What", "Payment"),
                    cell("Document", paid.number),
                    _num("Amount", line.amount_minor),
                    cell("Date", f"{line.pay_payment.payment.paid_date:%Y-%m-%d}"),
                    _badge("State", "Reversed" if payments.is_reversed_line(line) else "Posted"),
                ],
            )
        )
    events.sort(key=lambda event: event[0], reverse=True)
    latest = _latest_standing_document(original)
    return _page(
        request,
        "pay_accrual",
        f"Pay accrual {accrual.employee.staff_code} v{accrual.version_no}",
        _crumbs(authority, record=f"{accrual.employee.staff_code} v{accrual.version_no}"),
        r1={
            "label": "Accrual",
            "facts": [
                ["Staff record", accrual.employee.staff_code],
                ["Period", str(accrual.period)],
                ["State", _state(original) if accrual.pk == original.pk else accrual.status],
                ["Base amount", money(accrual.base_minor)],
                ["Approved", money(figures.approved)],
                ["Paid", money(figures.paid)],
                ["Outstanding", money(figures.due)],
            ],
        },
        r2={
            "label": "Change",
            "text": "" if blocks or actions else "Nothing to change here with your permissions.",
            "blocks": blocks,
            "actions": actions,
        },
        r3={
            "label": "Lines of this version",
            "columns": ["Line", "Kind", "Label", "Amount", "Reason"]
            + (["Remove"] if own_draft else []),
            "num": ["Amount"],
            "rows": lines,
            "empty_text": "No component lines: the net is the base amount.",
        },
        r4={
            "label": "Versions and payments" if with_cash else "Versions",
            "notices": [notice("info", NO_DEDUCTION), notice("info", REVERSAL_NOTE)],
            "text": "" if with_cash else CASH_ONLY,
            "table": {
                "label": "Versions and payments" if with_cash else "Versions",
                "caption": "Newest first",
                "columns": ["What", "Document", "Amount", "Date", "State"],
                "num": ["Amount"],
                "rows": [row for _, row in events],
                "empty_text": "Not approved yet.",
            },
            # History needs audit.read: no link leads where the person cannot go (G08-27).
            "links": [{"label": "Pay", "url": PAY}]
            + (
                [{"label": f"Open {latest.number} in History", "url": f"/history/{latest.pk}/"}]
                if latest is not None and authority.has("audit.read")
                else []
            ),
        },
    )


# --- PROPOSED: record a payment --------------------------------------------------------------


class PaymentForm(ClinicForm):
    cash_account = forms.ChoiceField(label="Paid from (salary account)")
    amount = AmountField(label="Amount paid")
    paid_date = _date("Date paid", required=False)
    reference = forms.CharField(label="Reference (optional)", max_length=64, required=False)


@dataclass(frozen=True, slots=True)
class _Payable:
    """One thing the payment page offers: an approved accrual or a standing opening balance
    (S10's opening unpaid pay, D08-25) that still has something due."""

    kind: str  # the query parameter that names it: "accrual" or "opening"
    ident: uuid.UUID
    employee: Employee
    owed_for: str
    due: int
    back: str


def _own_records(authority: Authority) -> set[uuid.UUID]:
    """The staff records linked to the signed-in person: never offered for payment (D08-08)."""
    if authority.user is None:
        return set()
    return set(Employee.objects.filter(person_id=authority.user.pk).values_list("pk", flat=True))


def _opening_label(document: Any) -> str:
    return f"Opening balance, unpaid at the end of {document.posting_date:%Y-%m-%d}"


def _payables(authority: Authority) -> list[_Payable]:
    """What this person may pay (D08-26): the page already needs payroll.read, payroll.pay and
    cash.full; one's own pay record is left out, as the service refuses it, so neither its
    accruals nor its opening balance is listed or reachable by address."""
    own = _own_records(authority)
    found: list[_Payable] = []
    for original in (
        accruals.originals()
        .filter(status="posted")
        .select_related("employee", "period")
        .order_by("period__start", "employee__staff_code")
    ):
        if original.employee_id in own:
            continue
        due = accruals.figures(original).due
        if due > 0:
            found.append(
                _Payable(
                    "accrual", original.pk, original.employee, str(original.period), due,
                    _record_url(original),
                )
            )  # fmt: skip
    openings = [
        o
        for o in payments.outstanding_openings(authority)
        if o.obligation.counterparty_id not in own
    ]
    employees = Employee.objects.in_bulk({o.obligation.counterparty_id for o in openings})
    for opening in openings:
        found.append(
            _Payable(
                "opening", opening.obligation.pk, employees[opening.obligation.counterparty_id],
                _opening_label(opening.document), opening.due, "/pay/payments/new/",
            )
        )  # fmt: skip
    return found


@requires(access.READ, access.PAY, "cash.full")
@require_http_methods(["GET", "POST"])
@replays_key
def payment_new(request: HttpRequest) -> HttpResponse:
    authority = authority_of(request)
    data = request.POST if request.method == "POST" else request.GET
    kind = "opening" if data.get("opening") else "accrual" if data.get("accrual") else None
    payables = _payables(authority)
    if kind is None:
        return _page(
            request,
            "pay_payment_new",
            "Record a payment",
            _crumbs(authority, "UI-72"),
            r1={
                "label": "Choose what is paid",
                "text": "Choose the accrual or opening balance this payment settles.",
            },
            r2={
                "label": "Accruals and opening balances with an amount outstanding",
                "table": {
                    "label": "Outstanding",
                    "columns": ["Staff record", "Owed for", "Outstanding"],
                    "num": ["Outstanding"],
                    "rows": [
                        [
                            cell("Staff record", p.employee.staff_code, f"?{p.kind}={p.ident}"),
                            cell("Owed for", p.owed_for),
                            _num("Outstanding", p.due),
                        ]
                        for p in payables
                    ],
                    "empty_text": "Nothing is outstanding.",
                },
            },
            r4={"label": "Not a bank instruction", "notices": [notice("warn", PAYMENT_NOTICE)]},
        )
    chosen = _uuid(data.get(kind))
    target = next((p for p in payables if p.kind == kind and p.ident == chosen), None)
    if target is None:
        return _not_found(request)
    form = PaymentForm(request.POST if request.method == "POST" else None)
    field = form.fields["cash_account"]
    if isinstance(field, forms.ChoiceField):
        field.choices = [(str(c.pk), c.account.name) for c in payments.salary_accounts()]
    if form.is_bound and form.is_valid():
        values = form.cleaned_data
        paid = [(target.ident, to_money(values["amount"]))]
        try:
            outcome = payments.record_payment(
                command_context(request),
                key=request.POST.get("key") or uuid.uuid4(),
                employee_id=target.employee.pk,
                cash_account_id=values["cash_account"],
                allocations=paid if kind == "accrual" else [],
                openings=paid if kind == "opening" else [],
                paid_date=values["paid_date"],
                reference=values["reference"],
            )
        except ClinicError as error:
            if error.code is ErrorCode.FORBIDDEN:
                return error_response(request, error)
            show_error([form], error, {"cash_account": "cash_account"})
        else:
            return posted(outcome)
    return _page(
        request,
        "pay_payment_new",
        "Record a payment",
        _crumbs(authority, "UI-72"),
        r1={
            "label": "Accrual" if kind == "accrual" else "Opening balance",
            "facts": [
                ["Staff record", target.employee.staff_code],
                ["Period" if kind == "accrual" else "Owed for", target.owed_for],
                ["Outstanding", money(target.due)],
            ],
        },
        r2={
            "label": "Payment",
            "blocks": [
                piece(
                    [step(form, 1, 1, "Payment")],
                    submit="Record payment",
                    hidden=[
                        ("key", request.POST.get("key") or uuid.uuid4()),
                        (kind, target.ident),
                    ],
                    cancel=target.back,
                )
            ],
        },
        r4={"label": "Not a bank instruction", "notices": [notice("warn", PAYMENT_NOTICE)]},
    )
