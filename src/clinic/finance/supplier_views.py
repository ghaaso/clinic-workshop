"""S06 screens for supplier money: invoice (UI-33, UI-34), credit (UI-35) and payment (UI-50,
UI-51). The supplier page (UI-31) is S03's view with the statement filled in; the return screens
(UI-11, UI-12, UI-67) are in :mod:`clinic.finance.return_views`.

Every page is one ``finance/suppliers/screen.html`` page in the four-region budget, registered in
``clinic.ui.screens.SCREENS``; :func:`page` refuses to draw regions other than the registered
ones. A posted command opens Operation status (UI-62) under its idempotency key, and a retry of
the same key goes there too (:func:`replays_key`). Amounts are entered in major units of the one
configured currency and converted to minor units by :func:`to_money`. The invoice draft (UI-33,
UI-34) is saved work with no money effect; only the Post button on UI-34 posts.

A task of several steps (UI-35, UI-50 and UI-51, UI-12, UI-67) is one request per step: each page
holds one form of at most four visible fields, earlier steps travel in the address (a GET to the
next step) and then in hidden fields, are revalidated on every step, and only the last step posts,
under the operation key (:func:`step_piece`). Nothing is kept in the session.
"""

from __future__ import annotations

import functools
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any, Final
from urllib.parse import urlencode

from django import forms
from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect, render
from django.views.decorators.http import require_http_methods

from clinic.finance import supplier_money, suppliers
from clinic.finance.models import CREDIT_BASES, CashAccount, SupplierInvoice
from clinic.finance.templatetags.finance_tags import money as show_money
from clinic.finance.views import AmountField, to_money
from clinic.identity.permissions import Authority, error_response, requires
from clinic.operations.kernel import CommandContext, Outcome
from clinic.operations.models import OperationRecord
from clinic.operations.visibility import NOT_VISIBLE
from clinic.purchasing import units
from clinic.purchasing.forms import choose
from clinic.purchasing.models import Supplier, SupplierReturnLine
from clinic.shared.errors import ClinicError, ErrorCode
from clinic.ui.forms import ClinicForm
from clinic.ui.responses import request_id
from clinic.ui.screens import BY_KEY

SLOTS: Final = ("R1", "R2", "R3", "R4")
PURCHASES_CAPABILITIES: Final = (
    ("purchase.request",),
    ("receipt.create",),
    ("receipt.post",),
    ("receipt.verify",),
    ("supplier.read",),
)
MONEY_CRUMB: Final = {"label": "Money", "url": "/money/"}
ZERO_TOLERANCE: Final = (
    "Zero tolerance: the lines must add up to the printed total exactly. There is no rounding "
    "adjustment; a difference becomes a charge line with its reason, or the invoice waits."
)


# --- shared helpers (also used by the return screens) -----------------------------------------


def authority_of(request: HttpRequest) -> Authority:
    return request.authority  # type: ignore[attr-defined, no-any-return]


def command_context(request: HttpRequest) -> CommandContext:
    return CommandContext(authority_of(request), request_id=request_id(request))


def posted(outcome: Outcome) -> HttpResponse:
    return redirect(f"/operations/{outcome.key}/")


def forbidden(request: HttpRequest) -> HttpResponse:
    return error_response(request, ClinicError(ErrorCode.FORBIDDEN, NOT_VISIBLE))


def is_uuid(text: str) -> bool:
    try:
        uuid.UUID(text)
    except ValueError:
        return False
    return True


def replays_key(view: Callable[..., HttpResponse]) -> Callable[..., HttpResponse]:
    """A POST whose operation key this person already posted goes to its Operation status
    (UI-62), as the S02 contract says a retry does, before the form or the page's current state
    is looked at. Like S07's decorator, but for routes that carry an id in the address."""

    @functools.wraps(view)
    def wrapped(request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        user = authority_of(request).user
        if request.method == "POST" and user is not None:
            key = request.POST.get("key", "")
            if is_uuid(key) and OperationRecord.objects.filter(pk=key, actor=user).exists():
                return redirect(f"/operations/{uuid.UUID(key)}/")
        return view(request, *args, **kwargs)

    return wrapped


def date_field(label: str, *, required: bool = True) -> forms.DateField:
    return forms.DateField(label=label, required=required, widget=forms.DateInput({"type": "date"}))


def notice(kind: str, text: str) -> dict[str, str]:
    return {"kind": kind, "text": text}


def cell(label: str, text: object, url: str = "") -> dict[str, Any]:
    return {"label": label, "text": str(text), "url": url}


def step(form: ClinicForm, number: int, total: int, label: str) -> dict[str, Any]:
    return {"form": form, "number": number, "total": total, "label": label}


def piece(
    steps: Sequence[dict[str, Any]],
    *,
    submit: str,
    hidden: Iterable[tuple[str, object]] = (),
    cancel: str = "",
    method: str = "post",
    disabled: str = "",
    action: str = "",
) -> dict[str, Any]:
    """One ``<form>`` of the R2 region: its form step, hidden pairs and button. A task of several
    steps is several requests, each drawing one piece of at most four visible fields
    (:func:`step_piece`); only the last one posts."""
    return {
        "steps": list(steps),
        "hidden": list(hidden),
        "submit": submit,
        "cancel": cancel,
        "method": method,
        "disabled": disabled,
        "action": action,
    }


# --- steps: each step is its own request; earlier values are carried, never kept in a session --


def walk_data(
    request: HttpRequest, data: Mapping[str, str], *, first: int, last: int
) -> tuple[int, list[Mapping[str, str] | None]]:
    """The step asked for (``?step=``; a POST is always the last step) and, for each step number
    from ``first`` to ``last``, the data to bind its form to: the steps before the asked one are
    bound (their carried values are revalidated on every request), the asked one only when
    posting, the later ones never."""
    posting = request.method == "POST"
    try:
        asked = int(data.get("step", first))
    except ValueError:
        asked = first
    asked = last if posting else min(max(asked, first), last)
    return asked, [
        data if number < asked or (posting and number == asked) else None
        for number in range(first, last + 1)
    ]


def step_to_draw(forms_: Sequence[ClinicForm], first: int, asked: int) -> int:
    """The first step whose bound form has errors (the person goes back to it), else the asked."""
    for number, form in enumerate(forms_, start=first):
        if form.is_bound and form.errors:
            return number
    return asked


def carried_pairs(form: ClinicForm) -> list[tuple[str, str]]:
    """The values entered in an earlier step, to carry in hidden fields of the next one."""
    return [(name, form.data[name]) for name in form.fields if name in form.data]


def step_piece(
    request: HttpRequest,
    forms_: Sequence[ClinicForm],
    shown: int,
    *,
    first: int,
    total: int,
    labels: Sequence[str],
    submit: str,
    extras: Iterable[tuple[str, object]] = (),
    key: object = "",
    cancel: str = "",
) -> dict[str, Any]:
    """The one form of step ``shown`` of ``total`` (``forms_`` are steps ``first`` onward): the
    earlier steps' values as hidden pairs, then either a GET to the next step or, on the last
    step, a POST carrying the operation key (so a retry replays)."""
    index = shown - first
    final = shown == total
    hidden: list[tuple[str, object]] = [
        pair for form in forms_[:index] for pair in carried_pairs(form)
    ]
    hidden.extend(extras)
    hidden.append(("key", key) if final else ("step", shown + 1))
    return piece(
        [step(forms_[index], shown, total, labels[index])],
        submit=submit if final else f"Next: {labels[index + 1].lower()}",
        hidden=hidden,
        method="post" if final else "get",
        cancel=cancel,
        action=request.path if final else "",
    )


def posted_key(request: HttpRequest) -> uuid.UUID | None:
    """The operation key a POST carried, if it is one."""
    text = request.POST.get("key", "") if request.method == "POST" else ""
    return uuid.UUID(text) if is_uuid(text) else None


def page(
    request: HttpRequest, screen: str, heading: str, crumbs: list[dict[str, str]], **context: Any
) -> HttpResponse:
    drawn = tuple(slot for slot in SLOTS if context.get(slot.lower()))
    if drawn != BY_KEY[screen].regions:
        raise RuntimeError(f"{screen} would draw {drawn}, registered {BY_KEY[screen].regions}.")
    if crumbs and "url" in crumbs[-1]:
        crumbs = [*crumbs[:-1], {"label": crumbs[-1]["label"]}]
    return render(
        request,
        "finance/suppliers/screen.html",
        {"heading": heading, "breadcrumb": crumbs, **context},
    )


def show_error(
    forms_: Sequence[ClinicForm], error: ClinicError, rename: Mapping[str, str] | None = None
) -> None:
    """Show a service error on the form that owns the named field, and its own sentence (with
    the suggested next step) as a form-level message of the first form unless a field message
    already says it."""
    names = rename or {}
    first = forms_[0]
    said: set[str] = set()
    for key, messages in error.field_errors.items():
        target = names.get(key, key)
        owner = next((f for f in forms_ if target in f.fields), None)
        for message in messages:
            said.add(message)
            if owner is not None:
                owner.add_error(target, message)
            else:
                first.add_error(None, message)
    if error.message not in said:
        text = error.message
        if error.suggested_next_action:
            text = f"{text} {error.suggested_next_action}"
        first.add_error(None, text)


def supplier_named(supplier_id: uuid.UUID) -> Supplier | None:
    return Supplier.objects.filter(pk=supplier_id).first()


def supplier_crumbs(authority: Authority, supplier: Supplier, last: str) -> list[dict[str, str]]:
    """Purchases, the supplier, then this screen: only the entries the viewer may open (no
    breadcrumb leads to a page the viewer is refused)."""
    crumbs: list[dict[str, str]] = []
    if any(authority.has(*names) for names in PURCHASES_CAPABILITIES):
        crumbs.append({"label": "Purchases", "url": "/purchases/"})
    if authority.has("supplier.read"):
        crumbs.append({"label": supplier.name, "url": f"/suppliers/{supplier.pk}/"})
    return [*crumbs, {"label": last}]


def when(value: date | None, blank: str = "not entered") -> str:
    return value.isoformat() if value else blank


@dataclass(frozen=True, slots=True)
class OpenRow:
    """An invoice or payable opening with something still due."""

    obligation_id: uuid.UUID
    number: str
    label: str
    due_date: date | None
    amount_minor: int
    remaining_minor: int

    @property
    def choice_label(self) -> str:
        due = f", due {self.due_date.isoformat()}" if self.due_date else ""
        return f"{self.number} {self.label}{due}: {show_money(self.remaining_minor)} still due"


def open_rows(supplier: Supplier) -> list[OpenRow]:
    rows = []
    for obligation in supplier_money.payable_obligations(supplier).select_related("document"):
        remaining = supplier_money.remaining_due(obligation)
        if remaining <= 0:
            continue
        invoice = SupplierInvoice.objects.filter(obligation=obligation).first()
        label = f"invoice {invoice.reference}" if invoice is not None else "opening payable"
        rows.append(
            OpenRow(
                obligation.pk,
                obligation.document.number,
                label,
                obligation.due_date,
                obligation.amount_minor,
                remaining,
            )
        )
    return rows


def open_table(rows: Sequence[OpenRow], label: str) -> dict[str, Any]:
    return {
        "label": label,
        "columns": ["Document", "What", "Due date", "Amount", "Still due"],
        "rows": [
            [
                cell("Document", r.number),
                cell("What", r.label[:1].upper() + r.label[1:]),
                cell("Due date", when(r.due_date, "no date")),
                cell("Amount", show_money(r.amount_minor)),
                cell("Still due", show_money(r.remaining_minor)),
            ]
            for r in rows
        ],
        "empty_text": "No invoice or opening payable is open for this supplier.",
    }


# --- UI-33 Supplier invoice, step 1 -----------------------------------------------------------


class InvoiceStartForm(ClinicForm):
    reference = forms.CharField(label="Supplier's invoice reference", max_length=64)
    invoice_date = date_field("Invoice date")
    stated_total = AmountField(
        label="Printed total", help_text="The total printed on the paper invoice."
    )
    due_date = date_field("Due date, if printed", required=False)


@requires("invoice.post")
@require_http_methods(["GET", "POST"])
def invoice_start(request: HttpRequest, supplier_id: uuid.UUID) -> HttpResponse:
    authority = authority_of(request)
    supplier = supplier_named(supplier_id)
    if supplier is None:
        return forbidden(request)
    form = InvoiceStartForm(request.POST if request.method == "POST" else None)
    if request.method == "POST" and form.is_valid():
        data = form.cleaned_data
        try:
            invoice = suppliers.start_invoice(
                authority,
                supplier=supplier,
                reference=data["reference"],
                invoice_date=data["invoice_date"],
                stated_total=to_money(data["stated_total"]),
                due_date=data["due_date"],
            )
        except ClinicError as error:
            if error.code is ErrorCode.FORBIDDEN:
                return error_response(request, error)
            show_error([form], error)
        else:
            return redirect(f"/suppliers/invoices/{invoice.pk}/")
    recent = SupplierInvoice.objects.filter(supplier=supplier, status="posted").order_by(
        "-created_at"
    )[:5]
    notes = [
        notice(
            "info",
            "A supplier's reference is owed once: another posted invoice with the same reference "
            "stops this one at posting. Comparison ignores case, spaces and punctuation.",
        )
    ]
    if recent:
        notes.append(
            notice(
                "info",
                "Recently posted from this supplier: " + ", ".join(r.reference for r in recent),
            )
        )
    return page(
        request,
        "supplier_invoice_identity",
        "Supplier invoice",
        supplier_crumbs(authority, supplier, "Supplier invoice"),
        r1={
            "label": "Supplier and step",
            "facts": [["Supplier", supplier.name], ["Step", "1 of 2: the paper invoice"]],
        },
        r2={
            "label": "Invoice identity",
            "blocks": [
                piece(
                    [step(form, 1, 2, "Invoice identity")],
                    submit="Next: add the lines",
                    cancel=f"/suppliers/{supplier.pk}/" if authority.has("supplier.read") else "",
                )
            ],
        },
        r4={"label": "Duplicate check", "notices": notes},
    )


# --- UI-34 Supplier invoice, step 2 -----------------------------------------------------------


class LineForm(ClinicForm):
    line_receipt = forms.ChoiceField(label="Receipt line")
    line_quantity = forms.CharField(
        label="Quantity billed",
        max_length=40,
        help_text="In the item's base unit, as received.",
    )
    line_amount = AmountField(label="Amount billed")
    line_version = forms.IntegerField(widget=forms.HiddenInput)


class ChargeForm(ClinicForm):
    charge_description = forms.CharField(
        label="Charge description",
        max_length=120,
        help_text="For example a delivery fee. A charge matches no receipt, so a second person "
        "reviews it.",
    )
    charge_amount = AmountField(label="Charge amount")
    charge_version = forms.IntegerField(widget=forms.HiddenInput)


class ReasonForm(ClinicForm):
    mismatch_reason = forms.CharField(
        label="Mismatch reason",
        max_length=300,
        required=False,
        widget=forms.Textarea({"rows": 2}),
        help_text="Needed when the invoice has a charge or bills more than was received.",
    )
    reason_version = forms.IntegerField(widget=forms.HiddenInput)


def _receipt_name(line: Any) -> str:
    check = line.check_document
    lot = f", lot {line.lot}" if line.lot else ""
    return f"{check.number} ({check.delivery_reference}), {line.item}{lot}"


def _receipt_label(line: Any, open_quantity: Decimal) -> str:
    return f"{_receipt_name(line)}: {units.show(open_quantity, line.item.base_unit)} not yet billed"


def _post_blocker(invoice: SupplierInvoice, found: suppliers.Variance, maker: bool) -> str:
    if not found.lines:
        return "Add the invoice's lines first."
    if found.difference:
        side = "short of" if found.difference > 0 else "over"
        return (
            f"The lines are {show_money(abs(found.difference))} {side} the printed total; they "
            "must match it exactly."
        )
    if found.needs_review:
        if maker:
            return (
                "This invoice has a variance. A second person who may post supplier invoices "
                "reviews it and posts it."
            )
        if not invoice.mismatch_reason and not found.first_price_only:
            return "The person who entered the invoice gives the mismatch reason first."
    return ""


@requires("invoice.post")
@require_http_methods(["GET", "POST"])
@replays_key
def invoice_matching(request: HttpRequest, invoice_id: uuid.UUID) -> HttpResponse:
    authority = authority_of(request)
    invoice = (
        SupplierInvoice.objects.select_related("supplier", "created_by")
        .filter(pk=invoice_id)
        .first()
    )
    if invoice is None:
        return forbidden(request)
    if invoice.status != "draft":
        # Posted or abandoned: the supplier's page (or Operation status) is where it is seen.
        return redirect(
            f"/suppliers/{invoice.supplier_id}/" if authority.has("supplier.read") else "/money/"
        )
    me = authority.user
    maker = me is not None and invoice.created_by_id == me.pk
    here = f"/suppliers/invoices/{invoice.pk}/"
    action = request.POST.get("action", "") if request.method == "POST" else ""
    initial_version = invoice.version
    line_form = LineForm(
        request.POST if action == "add_line" else None, initial={"line_version": initial_version}
    )
    charge_form = ChargeForm(
        request.POST if action == "add_charge" else None,
        initial={"charge_version": initial_version},
    )
    reason_form = ReasonForm(
        request.POST if action == "set_reason" else None,
        initial={"reason_version": initial_version, "mismatch_reason": invoice.mismatch_reason},
    )
    billable = suppliers.billable_lines(invoice.supplier)
    choose(line_form, "line_receipt", [(str(r.pk), _receipt_label(r, q)) for r, q in billable])
    page_error: ClinicError | None = None

    def refused(
        error: ClinicError, form: ClinicForm, names: Mapping[str, str]
    ) -> HttpResponse | None:
        if error.code is ErrorCode.FORBIDDEN:
            return error_response(request, error)
        show_error([form], error, names)
        return None

    if action == "add_line" and line_form.is_valid():
        data = line_form.cleaned_data
        try:
            suppliers.add_line(
                authority,
                invoice.pk,
                data["line_version"],
                amount=to_money(data["line_amount"]),
                receipt_line_id=data["line_receipt"],
                quantity=data["line_quantity"],
            )
        except ClinicError as error:
            if (
                response := refused(
                    error,
                    line_form,
                    {
                        "receipt_line": "line_receipt",
                        "quantity": "line_quantity",
                        "amount": "line_amount",
                    },
                )
            ) is not None:
                return response
        else:
            return redirect(here)
    elif action == "add_charge" and charge_form.is_valid():
        data = charge_form.cleaned_data
        try:
            suppliers.add_line(
                authority,
                invoice.pk,
                data["charge_version"],
                amount=to_money(data["charge_amount"]),
                description=data["charge_description"],
            )
        except ClinicError as error:
            if (
                response := refused(
                    error,
                    charge_form,
                    {
                        "description": "charge_description",
                        "amount": "charge_amount",
                    },
                )
            ) is not None:
                return response
        else:
            return redirect(here)
    elif action == "set_reason" and reason_form.is_valid():
        data = reason_form.cleaned_data
        try:
            suppliers.set_mismatch_reason(
                authority, invoice.pk, data["reason_version"], reason=data["mismatch_reason"]
            )
        except ClinicError as error:
            if (
                response := refused(error, reason_form, {"mismatch_reason": "mismatch_reason"})
            ) is not None:
                return response
        else:
            return redirect(here)
    elif action == "remove":
        try:
            suppliers.remove_line(
                authority,
                invoice.pk,
                int(request.POST.get("version") or 0),
                line_id=request.POST.get("line", ""),
            )
        except (ClinicError, ValueError) as error:
            if isinstance(error, ClinicError) and error.code is ErrorCode.FORBIDDEN:
                return error_response(request, error)
            page_error = (
                error
                if isinstance(error, ClinicError)
                else ClinicError(ErrorCode.INVALID_VALUE, "Reload the invoice and try again.")
            )
        else:
            return redirect(here)
    elif action == "post":
        try:
            if not is_uuid(request.POST.get("key", "")):
                raise ClinicError(ErrorCode.INVALID_VALUE, "Reload the invoice and try again.")
            return posted(
                suppliers.post_invoice(
                    command_context(request),
                    key=uuid.UUID(request.POST["key"]),
                    invoice_id=invoice.pk,
                    version=int(request.POST.get("version") or 0),
                    variance_seen=request.POST.get("variance_seen", ""),
                )
            )
        except ClinicError as error:
            page_error = error
        except ValueError:
            page_error = ClinicError(ErrorCode.INVALID_VALUE, "Reload the invoice and try again.")

    invoice = SupplierInvoice.objects.select_related("supplier", "created_by").get(pk=invoice.pk)
    found = suppliers.variance(invoice)
    blocker = _post_blocker(invoice, found, maker)
    currency = show_money
    rows: list[list[dict[str, Any]]] = []
    for check in found.lines:
        line = check.line
        if line.receipt_line is None or line.quantity is None:
            what, quantity, before, over = f"Charge: {line.description}", "", "", ""
        else:
            unit = line.receipt_line.item.base_unit
            what = _receipt_name(line.receipt_line)
            quantity = units.show(line.quantity, unit)
            before = units.show(check.unbilled_before, unit)
            over = units.show(check.over_quantity, unit) if check.over_quantity > 0 else "none"
        row = [
            cell("Line", line.line_no),
            cell("What", what),
            cell("Quantity billed", quantity),
            cell("Unbilled before", before),
            cell("Over", over),
            cell("Amount", currency(line.amount_minor)),
        ]
        if maker:
            row.append(
                {
                    "label": "Action",
                    "text": "",
                    "remove": {
                        "label": f"Remove line {line.line_no}",
                        "hidden": [
                            ("action", "remove"),
                            ("version", invoice.version),
                            ("line", line.pk),
                        ],
                    },
                }
            )
        rows.append(row)
    columns = ["Line", "What", "Quantity billed", "Unbilled before", "Over", "Amount"]
    notes = [notice("info", ZERO_TOLERANCE)]
    if found.difference == 0 and found.lines:
        notes.append(notice("ok", "The lines add up to the printed total exactly."))
    else:
        notes.append(
            notice(
                "warn",
                f"Printed total {currency(found.stated_total)}; "
                f"lines {currency(found.lines_total)}; "
                f"difference {currency(found.difference)}.",
            )
        )
    if found.needs_review:
        causes = []
        if found.charge_total:
            causes.append(f"charges without a receipt of {currency(found.charge_total)}")
        if found.over_quantity > 0:
            causes.append(
                f"{units.show(found.over_quantity, 'base units')} billed beyond the "
                "unbilled accepted quantity"
            )
        for price in found.prices:
            numbers = ", ".join(str(number) for number in price.line_nos)
            if price.reference is None:
                causes.append(
                    f"a first price on line {numbers}, with no expected cost recorded for that "
                    "delivery"
                )
            elif price.needs_review:
                causes.append(
                    f"a price on line {numbers} that differs by "
                    f"{currency(price.difference)} from the delivery's earlier price"
                )
        notes.append(
            notice(
                "warn",
                f"Needs a second person: this invoice has {' and '.join(causes)}. A second person "
                "who may post supplier invoices confirms this variance and posts it.",
            )
        )
    if invoice.mismatch_reason:
        notes.append(notice("info", f"Mismatch reason: {invoice.mismatch_reason}"))
    if warning := suppliers.duplicate_warning(invoice):
        notes.append(notice("warn", warning))
    if page_error is not None:
        text = page_error.message
        if page_error.suggested_next_action:
            text += f" {page_error.suggested_next_action}"
        text += f" Reference: {page_error.code.value}."  # the code trails the refusal (P-01)
        notes.append(notice("error", text))
    blocks: list[dict[str, Any]] = []
    if maker:
        blocks.append(
            piece(
                [step(line_form, 2, 2, "Add a line matched to a receipt")],
                submit="Add receipt line",
                hidden=[("action", "add_line")],
            )
        )
        blocks.append(
            piece(
                [step(charge_form, 2, 2, "Add a charge without a receipt")],
                submit="Add charge",
                hidden=[("action", "add_charge")],
            )
        )
        blocks.append(
            piece(
                [step(reason_form, 2, 2, "Mismatch reason")],
                submit="Save reason",
                hidden=[("action", "set_reason")],
            )
        )
    blocks.append(
        piece(
            [],
            submit="Post supplier invoice",
            disabled=blocker,
            hidden=[
                ("action", "post"),
                ("key", uuid.uuid4()),
                ("version", invoice.version),
                ("variance_seen", found.token),
            ],
        )
    )
    return page(
        request,
        "supplier_invoice_matching",
        "Supplier invoice lines",
        supplier_crumbs(authority, invoice.supplier, "Supplier invoice lines"),
        r1={
            "label": "Invoice summary",
            "facts": [
                ["Supplier", invoice.supplier.name],
                ["Reference", invoice.reference],
                ["Invoice date", invoice.invoice_date.isoformat()],
                ["Printed total", currency(invoice.stated_total_minor)],
                ["Due date", when(invoice.due_date, "not printed")],
                ["Entered by", invoice.created_by.full_name],
                ["Status", f"Draft, step 2 of 2 (version {invoice.version})"],
            ],
        },
        r2={"label": "Lines, reason and posting", "blocks": blocks},
        r3={
            "label": "Lines against receipt matches",
            "columns": [*columns, "Action"] if maker else columns,
            "rows": rows,
            "empty_text": "No lines yet.",
        },
        r4={"label": "Zero tolerance and variance", "notices": notes},
    )


# --- UI-35 Supplier credit --------------------------------------------------------------------


class CreditHeadForm(ClinicForm):
    reference = forms.CharField(label="Supplier's credit note reference", max_length=64)
    credit_date = date_field("Credit date")
    amount = AmountField(label="Credit amount")
    basis = forms.ChoiceField(label="What the credit is for", choices=CREDIT_BASES)


class CreditLinkForm(ClinicForm):
    evidence = forms.CharField(
        label="Credit evidence",
        max_length=300,
        help_text="What document or record shows this, for example the credit note or the "
        "supplier's written note.",
    )
    invoice = forms.ChoiceField(label="Apply to one invoice (optional)", required=False)
    applied_amount = AmountField(label="Amount applied to that invoice", required=False)


class CreditReturnForm(ClinicForm):
    return_line = forms.ChoiceField(
        label="Returned line this credit is for (optional)", required=False
    )
    return_quantity = forms.CharField(
        label="Quantity of that line",
        max_length=40,
        required=False,
        help_text="In the item's base unit; at most what is still pending.",
    )


def pending_return_rows(supplier: Supplier) -> list[tuple[SupplierReturnLine, Decimal]]:
    from clinic.finance import supplier_returns

    found = []
    lines = (
        SupplierReturnLine.objects.filter(supplier_return__supplier=supplier)
        .select_related("supplier_return", "receipt_line", "receipt_line__item")
        .order_by("-supplier_return__dispatch_date", "line_no")
    )
    for line in lines:
        left = supplier_returns.pending_quantity(line)
        if left > 0:
            found.append((line, left))
    return found


def return_line_label(line: SupplierReturnLine, left: Decimal) -> str:
    item = line.receipt_line.item
    return (
        f"Return {line.supplier_return.reference}, line {line.line_no}, {item}: "
        f"{units.show(left, item.base_unit)} pending"
    )


SETTLEMENT_LINK_NOTICE: Final = (
    "A return settled by a credit is linked on the credit screen (Supplier credit, from the "
    "supplier's page). Settling a return by a refund or a replacement delivery is not yet on a "
    "screen and needs the command (proposal P-06), so such returns stay listed as pending."
)
CREDIT_STEPS: Final = ("Credit note", "Evidence and invoice", "Returned goods")


@requires("credit.post")
@require_http_methods(["GET", "POST"])
@replays_key
def credit(request: HttpRequest, supplier_id: uuid.UUID) -> HttpResponse:
    """Three steps, three requests: the note, then its evidence and the invoice it is applied to,
    then the returned goods; the last one posts. Earlier values travel in the address (steps 1 to
    2) and in hidden fields (the post) and are revalidated on every step."""
    authority = authority_of(request)
    supplier = supplier_named(supplier_id)
    if supplier is None:
        return forbidden(request)
    data_in = request.POST if request.method == "POST" else request.GET
    asked, bindings = walk_data(request, data_in, first=1, last=3)
    head = CreditHeadForm(bindings[0])
    link = CreditLinkForm(bindings[1])
    related = CreditReturnForm(bindings[2])
    open_items = open_rows(supplier)
    pending = pending_return_rows(supplier)
    choose(
        link,
        "invoice",
        [
            ("", "No invoice (keep the credit unapplied)"),
            *[(str(r.obligation_id), r.choice_label) for r in open_items],
        ],
    )
    choose(
        related,
        "return_line",
        [
            ("", "No returned line"),
            *[(str(ln.pk), return_line_label(ln, left)) for ln, left in pending],
        ],
    )
    head_ok = head.is_bound and head.is_valid()
    link_ok = link.is_bound and link.is_valid()
    related_ok = related.is_bound and related.is_valid()
    if head_ok and link_ok:
        amount = head.cleaned_data["amount"]
        invoice_id, applied = link.cleaned_data["invoice"], link.cleaned_data["applied_amount"]
        if bool(invoice_id) != (applied is not None):
            link.add_error(
                "applied_amount" if invoice_id else "invoice",
                "Choose the invoice and the amount applied to it together.",
            )
        elif applied is not None and applied > amount:
            link.add_error("applied_amount", "This is more than the credit.")
    if related_ok:
        line_id, quantity = (
            related.cleaned_data["return_line"],
            related.cleaned_data["return_quantity"],
        )
        if bool(line_id) != bool(quantity):
            related.add_error(
                "return_quantity" if line_id else "return_line",
                "Choose the returned line and its quantity together.",
            )
    key = posted_key(request)
    if request.method == "POST":
        if key is None:
            related.add_error(None, "Reload the credit screen and try again.")
        elif head_ok and link_ok and related_ok and not (link.errors or related.errors):
            invoice_id, applied = link.cleaned_data["invoice"], link.cleaned_data["applied_amount"]
            line_id = related.cleaned_data["return_line"]
            try:
                return posted(
                    supplier_money.post_credit(
                        command_context(request),
                        key=key,
                        supplier_id=supplier.pk,
                        reference=head.cleaned_data["reference"],
                        credit_date=head.cleaned_data["credit_date"],
                        amount=to_money(head.cleaned_data["amount"]),
                        basis=head.cleaned_data["basis"],
                        evidence=link.cleaned_data["evidence"],
                        allocations=[(uuid.UUID(invoice_id), to_money(applied))]
                        if invoice_id
                        else [],
                        return_links=[(uuid.UUID(line_id), related.cleaned_data["return_quantity"])]
                        if line_id
                        else [],
                    )
                )
            except ClinicError as error:
                if error.code is ErrorCode.FORBIDDEN:
                    return error_response(request, error)
                show_error(
                    [related, link, head],
                    error,
                    {
                        "allocations": "invoice",
                        "return_links": "return_line",
                        "quantity": "return_quantity",
                    },
                )
    shown = step_to_draw([head, link, related], 1, asked)
    notes = [
        notice(
            "warn",
            "Dispatch is not credit: a return stays pending until a credit, refund or "
            "replacement is linked. Linking records which returned goods this credit is for; "
            "it moves no stock.",
        ),
        notice("info", SETTLEMENT_LINK_NOTICE),
        notice(
            "info",
            "A credit reduces what is owed at once. The part not applied to an invoice stays "
            "an unapplied credit.",
        ),
    ]
    due = sum(row.remaining_minor for row in open_items)
    return page(
        request,
        "supplier_credit",
        "Supplier credit",
        supplier_crumbs(authority, supplier, "Supplier credit"),
        r1={
            "label": "Supplier",
            "facts": [
                ["Supplier", supplier.name],
                ["Open invoices", f"{len(open_items)} ({show_money(due)} still due)"],
                ["Returns awaiting settlement", len(pending)],
            ],
        },
        r2={
            "label": "Credit note",
            "blocks": [
                step_piece(
                    request,
                    [head, link, related],
                    shown,
                    first=1,
                    total=3,
                    labels=CREDIT_STEPS,
                    submit="Record credit",
                    key=key or uuid.uuid4(),
                    cancel=f"/suppliers/{supplier.pk}/" if authority.has("supplier.read") else "",
                )
            ],
        },
        r4={"label": "Dispatch versus credit", "notices": notes},
    )


# --- UI-50 and UI-51 Pay a supplier -----------------------------------------------------------


class PayStartForm(ClinicForm):
    supplier = forms.ChoiceField(label="Supplier")
    cash_account = forms.ChoiceField(label="Pay from")
    amount = AmountField(label="Amount paid")
    paid_date = date_field("Date paid", required=False)


def _cash_choices() -> list[tuple[str, str]]:
    accounts = (
        CashAccount.objects.select_related("account")
        .filter(account__is_active=True, pays_salaries=False)
        .order_by("account__name")
    )
    return [(str(a.pk), f"{a.account.name} ({a.get_kind_display()})") for a in accounts]


def _supplier_choices() -> list[tuple[str, str]]:
    return [(str(s.pk), s.name) for s in Supplier.objects.filter(is_active=True)]


def _start_form(data: Mapping[str, str] | None) -> PayStartForm:
    form = PayStartForm(data)
    choose(form, "supplier", _supplier_choices())
    choose(form, "cash_account", _cash_choices())
    return form


@requires("money.pay")
@require_http_methods(["GET"])
def pay_start(request: HttpRequest) -> HttpResponse:
    carried = any(name in request.GET for name in ("cash_account", "amount", "paid_date"))
    form = _start_form(request.GET if carried else None)
    if not carried and request.GET.get("supplier"):
        form.initial["supplier"] = request.GET["supplier"]
    if carried and form.is_valid():
        data = form.cleaned_data
        query = urlencode(
            {
                "supplier": data["supplier"],
                "cash_account": data["cash_account"],
                "amount": f"{data['amount']:f}",
                "paid_date": when(data["paid_date"], ""),
            }
        )
        return redirect(f"/money/pay/allocate/?{query}")
    accounts = _cash_choices()
    return page(
        request,
        "pay_supplier",
        "Pay a supplier",
        [MONEY_CRUMB, {"label": "Pay a supplier"}],
        r1={
            "label": "Step",
            "facts": [
                ["Step", "1 of 3: who, from where, how much"],
                ["Next", "Steps 2 and 3 allocate the amount to open invoices"],
            ],
        },
        r2={
            "label": "Payment",
            "blocks": [
                piece(
                    [step(form, 1, 3, "Payment")],
                    submit="Next: allocate",
                    method="get",
                    cancel="/money/",
                )
            ],
            "text": "" if accounts else "No cash account can be used for supplier payments.",
        },
        r4={
            "label": "Actual cash event",
            "notices": [
                notice(
                    "warn",
                    "This records an actual cash event: money leaves the chosen account "
                    "on the date paid. It is not an invoice approval or a promise to pay.",
                ),
                notice("info", "Accounts that pay salaries are not offered here."),
            ],
        },
    )


class AllocationFirstForm(ClinicForm):
    alloc1_invoice = forms.ChoiceField(label="First invoice", required=False)
    alloc1_amount = AmountField(label="Amount for the first invoice", required=False)
    alloc2_invoice = forms.ChoiceField(label="Second invoice", required=False)
    alloc2_amount = AmountField(label="Amount for the second invoice", required=False)


class AllocationLastForm(ClinicForm):
    alloc3_invoice = forms.ChoiceField(label="Third invoice", required=False)
    alloc3_amount = AmountField(label="Amount for the third invoice", required=False)
    advance = forms.BooleanField(
        label="Record the remainder as an advance",
        required=False,
        help_text="Only what is not allocated above; it stays an unapplied advance.",
    )


ALLOCATION_STEPS: Final = ("First two allocations", "Third allocation and remainder")


@requires("money.pay")
@require_http_methods(["GET", "POST"])
@replays_key
def pay_allocate(request: HttpRequest) -> HttpResponse:
    """Steps 2 and 3 of 3 of paying a supplier (step 1 is UI-50): the first two allocations, then
    the third and the advance box; the last posts. The payment's own values (step 1) and the
    first allocations travel in hidden fields and are revalidated on every request."""
    data_in = request.POST if request.method == "POST" else request.GET
    start = _start_form(data_in)
    if not start.is_valid():
        query = urlencode([(n, data_in[n]) for n in PayStartForm.base_fields if n in data_in])
        return redirect(f"/money/pay/?{query}")
    paid = start.cleaned_data
    supplier = supplier_named(uuid.UUID(paid["supplier"]))
    cash_account = (
        CashAccount.objects.select_related("account").filter(pk=paid["cash_account"]).first()
    )
    if supplier is None or cash_account is None:
        return forbidden(request)
    amount = to_money(paid["amount"])
    open_items = open_rows(supplier)
    asked, bindings = walk_data(request, data_in, first=2, last=3)
    first = AllocationFirstForm(bindings[0])
    last = AllocationLastForm(bindings[1])
    choices = [("", "No invoice"), *[(str(r.obligation_id), r.choice_label) for r in open_items]]
    for form, names in ((first, ("alloc1_invoice", "alloc2_invoice")), (last, ("alloc3_invoice",))):
        for name in names:
            choose(form, name, choices)
    allocations: list[tuple[uuid.UUID, Decimal]] = []
    rows_by_field: dict[str, str] = {}
    page_error: ClinicError | None = None
    first_ok = first.is_bound and first.is_valid()
    last_ok = last.is_bound and last.is_valid()
    for number, form, ok in ((1, first, first_ok), (2, first, first_ok), (3, last, last_ok)):
        if not ok:
            continue
        invoice_id = form.cleaned_data[f"alloc{number}_invoice"]
        part = form.cleaned_data[f"alloc{number}_amount"]
        if bool(invoice_id) != (part is not None):
            form.add_error(
                f"alloc{number}_amount" if invoice_id else f"alloc{number}_invoice",
                "Choose the invoice and the amount together.",
            )
        elif invoice_id:
            if any(str(invoice_id) == str(known) for known, _ in allocations):
                form.add_error(f"alloc{number}_invoice", "Choose each invoice once.")
            else:
                allocations.append((uuid.UUID(invoice_id), part))
                rows_by_field[invoice_id] = f"alloc{number}_amount"
    key = posted_key(request)
    if request.method == "POST":
        if key is None:
            last.add_error(None, "Reload the payment screen and try again.")
        elif first_ok and last_ok and not (first.errors or last.errors):
            try:
                return posted(
                    supplier_money.pay_supplier(
                        command_context(request),
                        key=key,
                        supplier_id=supplier.pk,
                        cash_account_id=cash_account.pk,
                        amount=amount,
                        allocations=[(inv, to_money(part)) for inv, part in allocations],
                        advance=last.cleaned_data["advance"],
                        paid_date=paid["paid_date"],
                    )
                )
            except ClinicError as error:
                if error.code is ErrorCode.FORBIDDEN:
                    return error_response(request, error)
                page_error = error
                for name, messages in error.field_errors.items():
                    field = rows_by_field.get(name)
                    owner = first if field in first.fields else last
                    if field is not None and field in owner.fields:
                        for message in messages:
                            owner.add_error(field, message)
                if "advance" in error.field_errors:
                    for message in error.field_errors["advance"]:
                        last.add_error("advance", message)
    shown = step_to_draw([first, last], 2, asked)
    entered = sum((to_money(part).minor for _, part in allocations), 0)
    remainder = amount.minor - entered
    notes = []
    if page_error is not None:
        text = page_error.message
        if page_error.suggested_next_action:
            text += f" {page_error.suggested_next_action}"
        text += f" Reference: {page_error.code.value}."  # the code trails the refusal (P-01)
        notes.append(notice("error", text))
    if remainder >= 0:
        notes.append(
            notice(
                "info" if remainder == 0 else "warn",
                f"Unallocated remainder: {show_money(remainder)}. "
                + (
                    "Nothing is left to record as an advance."
                    if remainder == 0
                    else "It is recorded only if you tick 'record the remainder as an advance' (an "
                    "advance stays unapplied until you apply it to an invoice); otherwise the "
                    "payment is refused."
                ),
            )
        )
    else:
        notes.append(notice("error", "The allocations add up to more than the payment."))
    notes.append(
        notice(
            "info",
            "An allocation never exceeds what is still due on that invoice.",
        )
    )
    unapplied = supplier_money.unapplied_settlements(supplier)
    if unapplied:
        notes.append(
            notice(
                "info",
                f"This supplier has {len(unapplied)} unapplied advance or credit "
                f"({show_money(sum(free for _, _, free in unapplied))} in all). Applying them to "
                "invoices is not done on this screen.",
            )
        )
    return page(
        request,
        "pay_allocations",
        "Allocate the payment",
        [MONEY_CRUMB, {"label": "Pay a supplier", "url": "/money/pay/"}, {"label": "Allocate"}],
        r1={
            "label": "Payment summary",
            "facts": [
                ["Supplier", supplier.name],
                ["Pay from", cash_account.account.name],
                ["Amount", show_money(amount.minor)],
                ["Date paid", when(paid["paid_date"], "today")],
                ["Step", f"{shown} of 3: " + ALLOCATION_STEPS[shown - 2].lower()],
            ],
        },
        r2={
            "label": "Allocation per invoice",
            "blocks": [
                step_piece(
                    request,
                    [first, last],
                    shown,
                    first=2,
                    total=3,
                    labels=ALLOCATION_STEPS,
                    submit="Post payment",
                    extras=carried_pairs(start),
                    key=key or uuid.uuid4(),
                    cancel="/money/pay/",
                )
            ],
        },
        r3=open_table(open_items, "Open invoices with remaining due"),
        r4={"label": "Allocation and remainder", "notices": notes},
    )
