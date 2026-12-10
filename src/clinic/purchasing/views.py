"""Purchasing screens (S03): UI-10, UI-21 to UI-32 and the PROPOSED Add supplier screen.

Every screen is one ``purchasing/screen.html`` page in the four-region budget, registered in
``clinic.ui.screens.SCREENS``; ``_page`` refuses to render regions other than the registered
ones. Routes are guarded by the capabilities the forest names for each glossary row (``requires``
or ``requires_any``), and the services check the same capabilities again. Nothing on these
screens posts money: a delivery check is a draft until another person verifies and posts it
through the kernel, and the result opens Operation status (UI-62).
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from decimal import Decimal
from typing import Any, Final

from django.conf import settings
from django.db import transaction
from django.db.models import Sum
from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect, render
from django.views.decorators.http import require_http_methods, require_safe

from clinic.catalogue.models import Item, UnitConversion
from clinic.catalogue.services import current_conversions
from clinic.documents import services as documents
from clinic.finance import supplier_statement
from clinic.finance.supplier_views import SETTLEMENT_LINK_NOTICE
from clinic.finance.templatetags.finance_tags import money as show_money
from clinic.identity.models import User
from clinic.identity.permissions import Authority, effective_capabilities, error_response, requires
from clinic.inventory.models import StockBalance
from clinic.operations.kernel import CommandContext
from clinic.purchasing import forms, orders, posting, receiving, returns, units
from clinic.purchasing.models import (
    DeliveryCheck,
    DeliveryCheckLine,
    PurchaseOrder,
    PurchaseOrderLine,
    Supplier,
)
from clinic.shared import clock
from clinic.shared.errors import ClinicError, ErrorCode
from clinic.ui.access import requires_any
from clinic.ui.crumbs import climbable
from clinic.ui.responses import request_id
from clinic.ui.screens import BY_KEY
from clinic.ui.wording import no_access

PURCHASES: Final = {"label": "Purchases", "url": "/purchases/"}
AWAITING: Final = {"label": "Awaiting verification", "url": "/purchases/awaiting-verification/"}
NOT_SUPPLIED: Final = {"label": "Lines not supplied", "url": "/purchases/not-supplied/"}
WINDOW_DAYS: Final = 30
NOT_VISIBLE: Final = "You cannot perform or view this."
# Human labels for the stored names (P-04): a display mapping, the model choices are unchanged.
REASON_TEXT: Final = forms.REJECTION_LABELS
CUSTODY_TEXT: Final = forms.CUSTODY_LABELS
STATUS_TEXT: Final = {
    "draft": "Draft",
    "approval_requested": "Awaiting approval",
    "approved": "Approved",
    "ordered": "Ordered",
    "cancelled": "Cancelled",
}
DISPOSITION_TEXT: Final = {
    "open": "Open",
    "not_supplied": "Not supplied",
    "carried_forward": "Carried forward",
    "cancelled": "Cancelled",
}


# --- helpers ----------------------------------------------------------------------------------


def _authority(request: HttpRequest) -> Authority:
    return request.authority  # type: ignore[attr-defined, no-any-return]


def _supplier_url(authority: Authority, supplier: Supplier) -> str:
    """The supplier page's address for a viewer who may open it, else "" (no link). The page's
    guard is ``supplier.read`` alone (``supplier_detail``)."""
    return f"/suppliers/{supplier.pk}/" if authority.has("supplier.read") else ""


def _supplier_links(authority: Authority, suppliers: Any) -> list[dict[str, str]]:
    """Related-list entries for suppliers: a link for a viewer holding ``supplier.read``, plain
    text (an entry with no url) for anyone else."""
    return [{"label": f"Supplier: {s.name}", "url": _supplier_url(authority, s)} for s in suppliers]


def _page(
    request: HttpRequest, screen: str, heading: str, crumbs: list[dict[str, str]], **context: Any
) -> HttpResponse:
    drawn = tuple(slot for slot in ("R1", "R2", "R3", "R4") if context.get(slot.lower()))
    if drawn != BY_KEY[screen].regions:
        raise RuntimeError(f"{screen} would draw {drawn}, registered {BY_KEY[screen].regions}.")
    if crumbs and "url" in crumbs[-1]:
        crumbs = [*crumbs[:-1], {"label": crumbs[-1]["label"]}]
    # Only through screens this person can open (G05-26): Lines not supplied needs
    # order.line.update, which does not open Purchases, and Reorder review needs no stock access.
    crumbs = climbable(_authority(request).capabilities, crumbs)
    return render(
        request,
        "purchasing/screen.html",
        {"heading": heading, "breadcrumb": crumbs, **context},
    )


def _cell(label: str, text: object, url: str = "") -> dict[str, str]:
    return {"label": label, "text": str(text), "url": url}


def _qty(value: Decimal | None, unit: str) -> str:
    return "not entered" if value is None else units.show(value, unit)


def _fail(request: HttpRequest, form: Any, error: ClinicError) -> HttpResponse | None:
    """FORBIDDEN answers with the error page (no hint of the record); the rest go on the form."""
    if error.code is ErrorCode.FORBIDDEN:
        return error_response(request, error)
    form.add_clinic_error(error)
    return None


def _forbidden(request: HttpRequest) -> HttpResponse:
    return error_response(request, ClinicError(ErrorCode.FORBIDDEN, NOT_VISIBLE))


def _supplier_choices() -> list[tuple[str, str]]:
    return [
        (str(s.pk), s.name) for s in Supplier.objects.filter(is_active=True).order_by("name_key")
    ]


def _item_pack_choices() -> list[tuple[str, str]]:
    today = clock.local_date()
    choices: list[tuple[str, str]] = []
    for item in Item.objects.filter(is_active=True).order_by("name_key"):
        choices.append((f"{item.pk}:", f"{item} — {item.base_unit}"))
        for pack in current_conversions(item, today):
            per = units.show(Decimal(pack.numerator) / Decimal(pack.denominator), item.base_unit)
            choices.append((f"{item.pk}:{pack.pk}", f"{item} — {pack.unit_label} of {per}"))
    return choices


def _item_pack(value: str) -> tuple[Item, UnitConversion | None]:
    item_id, _, pack_id = value.partition(":")
    item = Item.objects.filter(pk=item_id, is_active=True).first()
    if item is None:
        raise ClinicError(ErrorCode.INVALID_VALUE, "Choose an item.")
    pack = UnitConversion.objects.filter(pk=pack_id, item=item).first() if pack_id else None
    if pack_id and pack is None:
        raise ClinicError(ErrorCode.INVALID_VALUE, "Choose a pack of that item.")
    return item, pack


def _version(request: HttpRequest, current: int) -> int:
    return int(request.POST.get("version") or 0) if request.method == "POST" else current


# --- Purchases (UI-21) ------------------------------------------------------------------------


def _draft_step(check: DeliveryCheck) -> int:
    """The step a draft delivery check is at: its lines until every line is complete, then the
    invoice step (P-08)."""
    # incomplete_lines also reports a check with no lines, so one call says whether lines are done.
    return 2 if receiving.incomplete_lines(check) else 4


@requires_any(
    ("purchase.request",),
    ("receipt.create",),
    ("receipt.post",),
    ("receipt.verify",),
    ("supplier.read",),
)
@require_safe
def purchases(request: HttpRequest) -> HttpResponse:
    authority = _authority(request)
    since = clock.now() - timedelta(days=WINDOW_DAYS)
    rows: list[tuple[Any, list[dict[str, str]]]] = []
    can_request = authority.has("purchase.request")
    can_receive = authority.has("receipt.create")
    if can_request or authority.has("purchase.approve"):
        for order in PurchaseOrder.objects.filter(requested_at__gte=since).select_related(
            "supplier"
        ):
            rows.append((order.requested_at, [
                _cell("Number", order.number, f"/purchases/requests/{order.pk}/"),
                _cell("Kind", "Purchase request"),
                _cell("Supplier", order.supplier.name),
                _cell("Status", STATUS_TEXT[order.status]),
                _cell("Date", order.requested_at.date()),
            ]))  # fmt: skip
    me = authority.user
    for check in DeliveryCheck.objects.filter(created_at__gte=since).select_related(
        "supplier", "posted_document"
    ):
        status = {"posted": "Posted", "abandoned": "Abandoned"}.get(check.status) or (
            "Awaiting verification" if check.submitted_at else "Draft"
        )
        url = ""
        if check.status == "draft" and me is not None and check.created_by_id == me.pk:
            url = f"/purchases/receive/{check.pk}/{_draft_step(check)}/"
        elif check.status == "draft" and check.submitted_at and authority.has("receipt.verify"):
            url = f"/purchases/awaiting-verification/{check.pk}/"
        number = check.number + (
            f" ({check.posted_document.number})" if check.posted_document else ""
        )
        rows.append((check.created_at, [
            _cell("Number", number, url),
            _cell("Kind", "Delivery check"),
            _cell("Supplier", check.supplier.name),
            _cell("Status", status),
            _cell("Date", check.delivery_date),
        ]))  # fmt: skip
    rows.sort(key=lambda row: row[0], reverse=True)
    waiting = DeliveryCheck.objects.filter(status="draft", submitted_at__isnull=False).count()
    short = len(orders.open_lines()) if authority.has("order.line.update") else 0
    actions = [
        {"label": "Receive delivery", "url": "/purchases/receive/"}
        if can_receive
        else {
            "label": "Receive delivery",
            "reason": no_access("receiving deliveries", "receipt.create"),
        },
        {"label": "New purchase request", "url": "/purchases/request/", "secondary": True}
        if can_request
        else {
            "label": "New purchase request",
            "reason": no_access("making purchase requests", "purchase.request"),
        },
    ]
    suppliers = Supplier.objects.filter(is_active=True).order_by("name_key")[:10]
    links = _supplier_links(authority, suppliers)
    if authority.has("receipt.verify"):
        links.insert(0, AWAITING)
    if authority.has("order.line.update"):
        links.insert(0, NOT_SUPPLIED)
    if can_request:
        links.append({"label": "Add supplier", "url": "/suppliers/new/"})
    notices = [{"kind": "warn" if waiting else "info",
                "text": f"Delivery checks awaiting verification: {waiting}. Their goods are not "
                        "on-hand until posted."}]  # fmt: skip
    if authority.has("order.line.update"):
        notices.append({"kind": "info", "text": f"Ordered lines still open: {short}."})
    return _page(
        request, "purchases", "Purchases", [PURCHASES],
        r1={"label": "Scope", "facts": [["Window", f"Last {WINDOW_DAYS} days"]]},
        r2={"label": "Receive or order", "actions": actions},
        r3={"label": "Orders and receipts",
            "columns": ["Number", "Kind", "Supplier", "Status", "Date"],
            "rows": [cells for _, cells in rows], "filters": [f"last {WINDOW_DAYS} days"],
            "empty_text": "Nothing matches the applied filters."},
        r4={"label": "To check and related", "notices": notices, "links": links},
    )  # fmt: skip


# --- suppliers (UI-31, UI-32, Add supplier PROPOSED) ------------------------------------------


@requires("purchase.request")
@require_http_methods(["GET", "POST"])
def supplier_new(request: HttpRequest) -> HttpResponse:
    form = forms.SupplierForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        try:
            supplier = orders.create_supplier(
                _authority(request), name=form.cleaned_data["name"],
                contact=form.cleaned_data["contact"],
            )  # fmt: skip
        except ClinicError as error:
            if (response := _fail(request, form, error)) is not None:
                return response
        else:
            return redirect(_supplier_url(_authority(request), supplier) or "/purchases/")
    return _page(
        request, "supplier_new", "Add supplier", [PURCHASES, {"label": "Add supplier"}],
        r1={"label": "Context", "text": "A supplier the clinic buys from. Usual days and the "
            "return policy are added on the supplier's page."},
        r2={"label": "Supplier"}, form=form, submit_label="Add supplier", cancel_url="/purchases/",
        r4={"label": "Related", "notices": [{"kind": "info", "text": "Supplier names are "
            "compared without case or spacing, so the same supplier is not added twice."}]},
    )  # fmt: skip


def _supplier(supplier_id: uuid.UUID) -> Supplier | None:
    return Supplier.objects.filter(pk=supplier_id).first()


@requires("supplier.read")
@require_safe
def supplier_detail(request: HttpRequest, supplier_id: uuid.UUID) -> HttpResponse:
    authority = _authority(request)
    supplier = _supplier(supplier_id)
    if supplier is None:
        return _forbidden(request)
    statement = supplier_statement.statement(authority, supplier)
    shown = list(reversed(statement.timeline))[:50]
    rows = [[
        _cell("Date", event.on),
        _cell("Event", event.label),
        _cell("Document", event.number),
        _cell("Effect", event.effect),
        _cell("Amount", show_money(event.amount_minor) if event.amount_minor is not None else ""),
        _cell("Quantity", event.quantity),
        _cell("Reversed", "Reversed" if event.reversed else ""),
    ] for event in shown]  # fmt: skip
    totals = statement.totals
    notices: list[dict[str, str]] = [
        {
            "kind": "info",
            "text": (
                f"Gross payable {show_money(totals.gross_payable)}; advances "
                f"{show_money(totals.advances)}; credits {show_money(totals.credits)}; net "
                f"{show_money(totals.net)}. Open invoices: {len(statement.open_items)}; unapplied "
                f"advances and credits: {len(statement.unapplied)}."
            ),
        },
        {
            "kind": "info" if totals.reconciled else "warn",
            "text": (
                "Reconciled with the supplier control accounts."
                if totals.reconciled
                else "Not reconciled with the supplier control accounts: payable control "
                f"{show_money(totals.payable_control)}, advance control "
                f"{show_money(totals.advance_control)}."
            ),
        },
        {
            "kind": "info",
            "text": (
                statement.policy_label
                if statement.policy_label == returns.POLICY_UNKNOWN
                else f"Return policy: {statement.policy_label}"
            ),
        },
        {"kind": "info", "text": statement.reported_notice},
        {"kind": "info", "text": SETTLEMENT_LINK_NOTICE},
    ]
    for pending in statement.pending_returns[:10]:
        line = pending.line
        notices.append(
            {
                "kind": "info",
                "text": (
                    f"Return {line.supplier_return.reference}, line {line.line_no}: "
                    f"{_qty(pending.pending, line.receipt_line.item.base_unit)} awaiting a "
                    f"credit, refund or replacement ({pending.period_label})."
                ),
            }
        )
    if len(statement.pending_returns) > 10:
        notices.append(
            {
                "kind": "info",
                "text": (
                    f"{len(statement.pending_returns) - 10} more returned lines await settlement."
                ),
            }
        )
    notices.extend({"kind": "info", "text": note} for note in statement.notes)
    actions: list[dict[str, Any]] = [
        {"label": "Post supplier invoice", "url": f"/suppliers/{supplier.pk}/invoice/"}
        if authority.has("invoice.post")
        else {
            "label": "Post supplier invoice",
            "reason": no_access("posting supplier invoices", "invoice.post"),
        },
        {"label": "Record credit", "url": f"/suppliers/{supplier.pk}/credit/", "secondary": True}
        if authority.has("credit.post")
        else {
            "label": "Record credit",
            "reason": no_access("recording supplier credits", "credit.post"),
        },
    ]
    if authority.has("purchase.request"):
        actions.append({"label": "Edit usual days", "url": f"/suppliers/{supplier.pk}/schedule/",
                        "secondary": True})  # fmt: skip
    return _page(
        request, "supplier", supplier.name, [PURCHASES, {"label": supplier.name}],
        r1={"label": "Supplier", "facts": [
            ["Contact", supplier.contact or "not recorded"],
            ["Usual order days (information only)", supplier.usual_order_days or "not recorded"],
            ["Usual delivery days (information only)",
             supplier.usual_delivery_days or "not recorded"],
            ["How orders are placed", supplier.order_channel or "not recorded"],
        ]},
        r2={"label": "Actions", "actions": actions},
        r3={"label": "Timeline", "columns": ["Date", "Event", "Document", "Effect", "Amount",
                                             "Quantity", "Reversed"],
            "rows": rows, "filters": ["goods, invoices, credits, payments and returns",
                                      "newest first", "latest 50"],
            "empty_text": "Nothing has been recorded for this supplier yet."},
        r4={"label": "Balances and policy", "notices": notices},
    )  # fmt: skip


def _plain(value: Decimal | None) -> str:
    return "0" if value is None else f"{value.normalize():f}"


@requires("purchase.request")
@require_http_methods(["GET", "POST"])
def supplier_schedule(request: HttpRequest, supplier_id: uuid.UUID) -> HttpResponse:
    supplier = _supplier(supplier_id)
    if supplier is None:
        return _forbidden(request)
    form = forms.ScheduleForm(
        request.POST or None,
        initial={"version": supplier.version, "usual_order_days": supplier.usual_order_days,
                 "usual_delivery_days": supplier.usual_delivery_days,
                 "order_channel": supplier.order_channel},
    )  # fmt: skip
    if request.method == "POST" and form.is_valid():
        data = form.cleaned_data
        try:
            orders.update_supplier_schedule(
                _authority(request), supplier.pk, data["version"],
                usual_order_days=data["usual_order_days"],
                usual_delivery_days=data["usual_delivery_days"],
                order_channel=data["order_channel"],
            )  # fmt: skip
        except ClinicError as error:
            if (response := _fail(request, form, error)) is not None:
                return response
        else:
            return redirect(_supplier_url(_authority(request), supplier) or "/purchases/")
    # The supplier crumb and Cancel go to the supplier page only for a viewer who may open it
    # (supplier.read); otherwise the crumb is plain text and Cancel returns to Purchases.
    back = _supplier_url(_authority(request), supplier)
    crumbs = [PURCHASES, {"label": supplier.name, **({"url": back} if back else {})},
              {"label": "Usual days"}]  # fmt: skip
    return _page(
        request, "supplier_schedule", "Supplier usual days", crumbs,
        r1={"label": "Supplier", "text": supplier.name},
        r2={"label": "Usual days (information only)"}, form=form, submit_label="Save",
        cancel_url=back or "/purchases/",
        r4={"label": "Related", "notices": [{"kind": "info", "text": "No timers or alerts use "
            "these days, and no order is forced to a weekday."}]},
    )  # fmt: skip


# --- purchase requests (UI-22) ----------------------------------------------------------------


def _open_warning(item_ids: list[uuid.UUID], order: PurchaseOrder | None) -> list[dict[str, str]]:
    notices = []
    for line, quantity in orders.open_lines():
        if line.item_id in item_ids and (order is None or line.order_id != order.pk):
            notices.append({"kind": "warn", "text": (
                f"{line.item} already has "
                f"{units.show(quantity, line.item.base_unit)} open on {line.order.number} "
                f"({line.order.supplier.name}). This is a warning; you may still order."
            )})  # fmt: skip
    return notices


@requires("purchase.request")
@require_http_methods(["GET", "POST"])
def request_new(request: HttpRequest) -> HttpResponse:
    form = forms.NewRequestForm(request.POST or None)
    forms.choose(form, "supplier", _supplier_choices())
    if request.method == "POST" and form.is_valid():
        supplier = Supplier.objects.get(pk=form.cleaned_data["supplier"])
        try:
            order = orders.create_order(
                _authority(request), supplier=supplier, note=form.cleaned_data["note"]
            )
        except ClinicError as error:
            if (response := _fail(request, form, error)) is not None:
                return response
        else:
            return redirect(f"/purchases/requests/{order.pk}/")
    return _page(
        request, "purchase_request_new", "New purchase request",
        [PURCHASES, {"label": "New purchase request"}],
        r1={"label": "Supplier", "text": "Choose the supplier; lines are added next."},
        r2={"label": "Request"}, form=form, submit_label="Start request", cancel_url="/purchases/",
        r3={"label": "Lines", "columns": ["Line", "Item", "Quantity"], "rows": [],
            "empty_text": "No lines yet: they are added after the request is started."},
        r4={"label": "Related", "notices": [{"kind": "info", "text": "Approval is recorded as "
            "evidence of a verbal approval by the designated person; no order is sent from "
            "here."}]},
    )  # fmt: skip


def _order(order_id: uuid.UUID) -> PurchaseOrder | None:
    return (
        PurchaseOrder.objects.select_related(
            "supplier", "requested_by", "approved_by", "approval_recorded_by"
        )
        .filter(pk=order_id)
        .first()
    )


def _order_facts(order: PurchaseOrder) -> list[list[str]]:
    facts = [
        ["Request", order.number],
        ["Supplier", order.supplier.name],
        ["Status", STATUS_TEXT[order.status]],
        ["Requested by", order.requested_by.full_name],
    ]
    if order.approved_by is not None and order.approval_given_at is not None:
        facts.append([
            "Approval evidence",
            f"{order.approved_by.full_name}, {order.get_approval_method_display().lower()}, "
            f"{order.approval_given_at:%Y-%m-%d %H:%M}; recorded by "
            f"{order.approval_recorded_by.full_name if order.approval_recorded_by else ''}",
        ])  # fmt: skip
    if order.order_reference:
        facts.append(["Order reference", order.order_reference])
    return facts


def _order_lines(order: PurchaseOrder) -> dict[str, Any]:
    lines = list(order.lines.select_related("item").order_by("line_no"))
    received = orders.received_by_line(line.pk for line in lines)
    rows = [[
        _cell("Line", line.line_no),
        _cell("Item", line.item),
        _cell("Ordered", f"{_plain(line.entered_quantity)} {line.unit_label} = "
                         f"{units.show(line.ordered_base, line.item.base_unit)}"),
        _cell("Received", units.show(received.get(line.pk, Decimal(0)), line.item.base_unit)),
        _cell("Open", units.show(orders.open_quantity(line, received), line.item.base_unit)),
        _cell("Times requested", line.times_requested),
        _cell("Disposition", DISPOSITION_TEXT[line.disposition]),
    ] for line in lines]  # fmt: skip
    return {
        "label": "Lines",
        "columns": ["Line", "Item", "Ordered", "Received", "Open", "Times requested",
                    "Disposition"],
        "rows": rows,
        "empty_text": "No lines yet.",
    }  # fmt: skip


def _order_actions(authority: Authority, order: PurchaseOrder) -> list[dict[str, Any]]:
    base = f"/purchases/requests/{order.pk}"
    can = authority.has("purchase.request")
    actions: list[dict[str, Any]] = []
    if order.status == "draft":
        actions.append(
            {"label": "Ask for approval", "url": f"{base}/submit/"}
            if can
            else {
                "label": "Ask for approval",
                "reason": no_access("making purchase requests", "purchase.request"),
            }
        )
    if order.status == "approval_requested":
        actions.append(
            {"label": "Record verbal approval", "url": f"{base}/approval/"}
            if can
            else {
                "label": "Record verbal approval",
                "reason": "The requester records the approval the doctor gave.",
            }
        )
    if order.status == "approved":
        actions.append(
            {"label": "Mark as ordered", "url": f"{base}/ordered/"}
            if can
            else {
                "label": "Mark as ordered",
                "reason": no_access("making purchase requests", "purchase.request"),
            }
        )
    if order.status in {"draft", "approval_requested", "approved"} and can:
        actions.append({"label": "Cancel request", "url": f"{base}/cancel/", "secondary": True})
    return actions  # fmt: skip


@requires_any(("purchase.request",), ("purchase.approve",))
@require_http_methods(["GET", "POST"])
def request_detail(request: HttpRequest, order_id: uuid.UUID) -> HttpResponse:
    authority = _authority(request)
    order = _order(order_id)
    if order is None:
        return _forbidden(request)
    form = None
    warnings: list[dict[str, str]] = []
    if order.status == "draft" and authority.has("purchase.request"):
        form = forms.RequestLineForm(request.POST or None, initial={"version": order.version})
        forms.choose(form, "item_pack", _item_pack_choices())
        if request.method == "POST" and form.is_valid():
            try:
                item, pack = _item_pack(form.cleaned_data["item_pack"])
                orders.add_line(
                    authority, order.pk, form.cleaned_data["version"], item=item,
                    conversion=pack, quantity=form.cleaned_data["quantity"],
                )  # fmt: skip
            except ClinicError as error:
                if (response := _fail(request, form, error)) is not None:
                    return response
            else:
                return redirect(f"/purchases/requests/{order.pk}/")
    elif request.method == "POST":
        return _forbidden(request)
    warnings = _open_warning(list(order.lines.values_list("item_id", flat=True)), order)
    notices = warnings or [{"kind": "info", "text": "No other open order lines for these items."}]
    return _page(
        request, "purchase_request", f"Purchase request {order.number}",
        [PURCHASES, {"label": order.number}],
        r1={"label": "Request", "facts": _order_facts(order)},
        r2={"label": "Add a line" if form else "Next step",
            "actions": _order_actions(authority, order),
            "text": "" if form else "Lines can be added only while the request is a draft."},
        form=form, submit_label="Add line",
        r3=_order_lines(order),
        r4={"label": "Approval and open orders", "notices": notices},
    )  # fmt: skip


def _approvers(at: Any, *excluded: Any) -> list[tuple[str, str]]:
    """People who may be named as approver: never the recorder or anyone who acted on it."""
    return [
        (str(user.pk), user.full_name)
        for user in User.objects.filter(is_active=True).exclude(pk__in=excluded)
        .order_by("full_name")
        if "purchase.approve" in effective_capabilities(user, mfa_verified=True, at=at)
    ]  # fmt: skip


STEPS: Final = {
    "submit": ("Ask for approval", forms.Versioned),
    "approval": ("Record verbal approval", forms.ApprovalForm),
    "ordered": ("Mark as ordered", forms.OrderedForm),
    "cancel": ("Cancel request", forms.CancelForm),
}


@requires("purchase.request")
@require_http_methods(["GET", "POST"])
def request_step(request: HttpRequest, order_id: uuid.UUID, step: str) -> HttpResponse:
    authority = _authority(request)
    order = _order(order_id)
    if order is None or step not in STEPS:
        return _forbidden(request)
    title, form_class = STEPS[step]
    form = form_class(request.POST or None, initial={"version": order.version})
    if step == "approval":
        recorder = authority.user.pk if authority.user else None
        forms.choose(form, "approver", _approvers(authority.at, *orders.acted_on(order), recorder))
    if request.method == "POST" and form.is_valid():
        data, version = form.cleaned_data, form.cleaned_data["version"]
        try:
            if step == "submit":
                orders.request_approval(authority, order.pk, version)
            elif step == "approval":
                orders.record_verbal_approval(
                    authority, order.pk, version,
                    approver=User.objects.get(pk=data["approver"]), method=data["method"],
                    given_at=data["given_at"], note=data["note"],
                )  # fmt: skip
            elif step == "ordered":
                orders.mark_ordered(authority, order.pk, version, reference=data["reference"])
            else:
                orders.cancel_order(authority, order.pk, version, reason=data["reason"])
        except ClinicError as error:
            if (response := _fail(request, form, error)) is not None:
                return response
        else:
            return redirect(f"/purchases/requests/{order.pk}/")
    explain = {
        "submit": "The request goes to the designated person for approval. Nothing is ordered.",
        "approval": "Record the approval the designated person gave verbally: who, how and "
                    "when. Their name and yours are both kept.",
        "ordered": "Record that the order was placed with the supplier.",
        "cancel": "The request is closed and kept with its reason.",
    }[step]  # fmt: skip
    return _page(
        request, "purchase_request_step", title,
        [PURCHASES, {"label": order.number, "url": f"/purchases/requests/{order.pk}/"},
         {"label": title}],
        r1={"label": "Request", "facts": _order_facts(order)},
        r2={"label": title, "text": explain}, form=form, submit_label=title,
        cancel_url=f"/purchases/requests/{order.pk}/",
        r3=_order_lines(order),
        r4={"label": "Approval", "notices": [{"kind": "info", "text": "Approval in the "
            "application by the approver is not built; this records evidence of a verbal "
            "approval."}]},
    )  # fmt: skip


# --- receiving: delivery check steps (UI-23 to UI-26) -----------------------------------------


@requires("receipt.create")
@require_http_methods(["GET", "POST"])
def receive_start(request: HttpRequest) -> HttpResponse:
    authority = _authority(request)
    form = forms.DeliveryForm(request.POST or None, initial={"delivery_date": clock.local_date()})
    forms.choose(form, "supplier", _supplier_choices())
    forms.choose(
        form,
        "purchase_order",
        [("", "No order")]
        + [
            (str(o.pk), f"{o.number} ({o.supplier.name})")
            for o in PurchaseOrder.objects.filter(status="ordered").select_related("supplier")
        ],
    )
    if request.method == "POST" and form.is_valid():
        data = form.cleaned_data
        order = PurchaseOrder.objects.filter(pk=data["purchase_order"]).first() if data[
            "purchase_order"] else None  # fmt: skip
        try:
            check = receiving.start(
                authority, supplier=Supplier.objects.get(pk=data["supplier"]),
                delivery_date=data["delivery_date"],
                delivery_reference=data["delivery_reference"], purchase_order=order,
            )  # fmt: skip
        except ClinicError as error:
            if (response := _fail(request, form, error)) is not None:
                return response
        else:
            return redirect(f"/purchases/receive/{check.pk}/2/")
    return _page(
        request, "receive_delivery", "Receive a delivery", [PURCHASES, {"label": "Receive"}],
        r1={"label": "Delivery check", "text": "Step 1 of 4. Each step is saved as a draft you "
            "can resume; nothing is stock until another person verifies and posts it."},
        r2={"label": "Delivery"}, form=form, step_number=1, step_total=4, step_label="Delivery",
        submit_label="Save and continue", cancel_url="/purchases/",
        r4={"label": "Draft state", "notices": [{"kind": "info", "text": "Draft: no stock or "
            "money has changed."}]},
    )  # fmt: skip


def _own_check(request: HttpRequest, check_id: uuid.UUID) -> DeliveryCheck | None:
    me = _authority(request).user
    check = DeliveryCheck.objects.select_related("supplier").filter(pk=check_id).first()
    if check is None or me is None or check.created_by_id != me.pk or check.status != "draft":
        return None
    return check


def _check_facts(check: DeliveryCheck, step: str) -> list[list[str]]:
    return [
        ["Delivery check", check.number],
        ["Supplier", check.supplier.name],
        ["Delivered on", f"{check.delivery_date:%Y-%m-%d}"],
        ["Supplier reference", check.delivery_reference],
        ["Step", step],
    ]


def _check_lines(check: DeliveryCheck, *, links: bool) -> dict[str, Any]:
    rows = []
    for line in check.lines.select_related("item").order_by("line_no"):
        unit = line.item.base_unit
        batch = (f"{line.lot or 'no batch code'}, expiry "
                 f"{_expiry(line)}" if line.batch_entered else "not entered")  # fmt: skip
        rejected = _qty(line.rejected_base, unit)
        if line.rejected_reason:
            rejected += f" ({REASON_TEXT[line.rejected_reason].lower()})"
        base = f"/purchases/receive/{check.pk}"
        rows.append([
            _cell("Line", line.line_no, f"{base}/2/{line.pk}/" if links else ""),
            _cell("Item and pack", f"{line.item} in {line.unit_label}"),
            _cell("Offered", _qty(line.offered_base, unit)),
            _cell("Accepted", _qty(line.accepted_base, unit)),
            _cell("Rejected", rejected),
            _cell("Batch and expiry", batch, f"{base}/3/{line.pk}/" if links and line.offered
                  is not None else ""),
        ])  # fmt: skip
    return {
        "label": "Lines so far",
        "columns": ["Line", "Item and pack", "Offered", "Accepted", "Rejected",
                    "Batch and expiry"],
        "rows": rows,
        "empty_text": "No lines yet.",
    }  # fmt: skip


def _expiry(line: DeliveryCheckLine) -> str:
    if line.expiry_date is None:
        return "unknown"
    return f"{line.expiry_date:%Y-%m}" if line.expiry_precision == "month" else (
        f"{line.expiry_date:%Y-%m-%d}")  # fmt: skip


@requires("receipt.create")
@require_http_methods(["GET", "POST"])
def receive_lines(request: HttpRequest, check_id: uuid.UUID) -> HttpResponse:
    check = _own_check(request, check_id)
    if check is None:
        return _forbidden(request)
    form = forms.CheckLineForm(request.POST or None, initial={"version": check.version})
    forms.choose(form, "item_pack", _item_pack_choices())
    order_lines = (
        list(check.purchase_order.lines.select_related("item").order_by("line_no"))
        if check.purchase_order else []
    )  # fmt: skip
    forms.choose(
        form,
        "order_line",
        [("", "No order line")]
        + [(str(line.pk), f"Line {line.line_no}: {line.item}") for line in order_lines],
    )
    if request.method == "POST" and form.is_valid():
        data = form.cleaned_data
        try:
            item, pack = _item_pack(data["item_pack"])
            order_line = next((o for o in order_lines if str(o.pk) == data["order_line"]), None)
            line = receiving.add_line(
                _authority(request), check.pk, data["version"], item=item, conversion=pack,
                order_line=order_line,
            )  # fmt: skip
        except ClinicError as error:
            if (response := _fail(request, form, error)) is not None:
                return response
        else:
            return redirect(f"/purchases/receive/{check.pk}/2/{line.pk}/")
    done = check.lines.exists() and not receiving.incomplete_lines(check)
    return _page(
        request, "receive_lines", "Receive: lines", [PURCHASES, {"label": check.number}],
        r1={"label": "Delivery check", "facts": _check_facts(check, "2 of 4: quantities")},
        r2={"label": "Add a line", "actions": [
            {"label": "Continue to invoice and save", "url": f"/purchases/receive/{check.pk}/4/"}
            if done else {"label": "Continue to invoice and save",
                          "reason": "Every line needs its quantities, batch and expiry first."}]},
        form=form, step_number=2, step_total=4, step_label="Item and pack",
        submit_label="Add line",
        r3=_check_lines(check, links=True),
        r4={"label": "Draft state", "notices": [{"kind": "info", "text": "Draft: no stock or "
            "money has changed. Each line is entered in the pack it came in; no pack is "
            "forced."}]},
    )  # fmt: skip


def _own_line(check: DeliveryCheck, line_id: uuid.UUID) -> DeliveryCheckLine | None:
    return check.lines.select_related("item").filter(pk=line_id).first()


def _name_the_unit(form: forms.QuantitiesForm, line: DeliveryCheckLine) -> None:
    """The quantity labels name the unit they are entered in, as in "Delivered (strip of 10
    tablet)" (P-05)."""
    ratio = Decimal(line.ratio_numerator) / Decimal(line.ratio_denominator)
    base = line.item.base_unit
    unit = base if ratio == 1 else f"{line.unit_label} of {units.show(ratio, base)}"
    form.fields["offered"].label = f"Delivered ({unit})"
    form.fields["accepted"].label = f"Accepted ({unit})"
    form.fields["rejected"].label = f"Rejected ({unit})"


def _split_sentence(data: dict[str, Any]) -> str:
    """The arithmetic once: "10 accepted + 1 rejected = 11, but 12 were delivered." (P-06)."""
    try:
        accepted, rejected, offered = (
            Decimal(str(data[key]).strip()) for key in ("accepted", "rejected", "offered")
        )
    except ArithmeticError:
        return "Accepted plus rejected must equal what was delivered."
    return (
        f"{_plain(accepted)} accepted + {_plain(rejected)} rejected = "
        f"{_plain(accepted + rejected)}, but {_plain(offered)} "
        f"{'was' if offered == 1 else 'were'} delivered."
    )


@requires("receipt.create")
@require_http_methods(["GET", "POST"])
def receive_quantities(
    request: HttpRequest, check_id: uuid.UUID, line_id: uuid.UUID
) -> HttpResponse:
    check = _own_check(request, check_id)
    line = _own_line(check, line_id) if check else None
    if check is None or line is None:
        return _forbidden(request)
    form = forms.QuantitiesForm(request.POST or None, initial={
        "version": check.version, "offered": _plain(line.offered) if line.offered is not None
        else "", "accepted": _plain(line.accepted) if line.accepted is not None else "",
        "rejected": _plain(line.rejected) if line.rejected is not None else "0",
        "rejected_reason": line.rejected_reason})  # fmt: skip
    _name_the_unit(form, line)
    if request.method == "POST" and form.is_valid():
        data = form.cleaned_data
        try:
            receiving.set_quantities(
                _authority(request), check.pk, data["version"], line_id=line.pk,
                offered=data["offered"], accepted=data["accepted"], rejected=data["rejected"],
                rejected_reason=data["rejected_reason"],
            )  # fmt: skip
        except ClinicError as error:
            if error.code is ErrorCode.RECEIPT_SPLIT:
                form.add_error("accepted", _split_sentence(data))  # said once (P-06)
            elif (response := _fail(request, form, error)) is not None:
                return response
        else:
            return redirect(f"/purchases/receive/{check.pk}/3/{line.pk}/")
    ratio = Decimal(line.ratio_numerator) / Decimal(line.ratio_denominator)
    return _page(
        request, "receive_quantities", f"Receive: line {line.line_no}",
        [PURCHASES, {"label": check.number, "url": f"/purchases/receive/{check.pk}/2/"},
         {"label": f"Line {line.line_no}"}],
        r1={"label": "Line", "facts": [["Delivery check", check.number], ["Item", str(line.item)],
            ["Entered in", f"{line.unit_label} of {units.show(ratio, line.item.base_unit)}"],
            ["Step", "2 of 4: quantities"]]},
        r2={"label": "Quantities"}, form=form, step_number=2, step_total=4,
        step_label="Quantities", submit_label="Save and continue",
        cancel_url=f"/purchases/receive/{check.pk}/2/",
        r3=_check_lines(check, links=False),
        r4={"label": "Checks", "notices": [{"kind": "info", "text": "Accepted plus rejected "
            "must equal what was delivered; quantities are converted exactly to "
            f"{line.item.base_unit} and never rounded."}]},
    )  # fmt: skip


@requires("receipt.create")
@require_http_methods(["GET", "POST"])
def receive_batch(request: HttpRequest, check_id: uuid.UUID, line_id: uuid.UUID) -> HttpResponse:
    check = _own_check(request, check_id)
    line = _own_line(check, line_id) if check else None
    if check is None or line is None:
        return _forbidden(request)
    form = forms.BatchForm(request.POST or None, initial={
        "version": check.version, "lot": line.lot, "expiry_date": line.expiry_date,
        "expiry_precision": line.expiry_precision or "day",
        "rejected_custody": line.rejected_custody})  # fmt: skip
    if request.method == "POST" and form.is_valid():
        data = form.cleaned_data
        try:
            receiving.set_batch(
                _authority(request), check.pk, data["version"], line_id=line.pk,
                lot=data["lot"], expiry_date=data["expiry_date"],
                expiry_precision=data["expiry_precision"],
                rejected_custody=data["rejected_custody"],
            )  # fmt: skip
        except ClinicError as error:
            if (response := _fail(request, form, error)) is not None:
                return response
        else:
            return redirect(f"/purchases/receive/{check.pk}/2/")
    notices = [{"kind": "info", "text": "Enter the expiry exactly as printed. A missing batch "
                "code or expiry is allowed: that stock is then held until verified."}]  # fmt: skip
    if not line.lot and line.batch_entered:
        notices.insert(0, {"kind": "warn", "text": "No batch code: this stock will be held."})
    return _page(
        request, "receive_batch", f"Receive: line {line.line_no} batch",
        [PURCHASES, {"label": check.number, "url": f"/purchases/receive/{check.pk}/2/"},
         {"label": f"Line {line.line_no} batch"}],
        r1={"label": "Line", "facts": [["Delivery check", check.number], ["Item", str(line.item)],
            ["Accepted", _qty(line.accepted_base, line.item.base_unit)],
            ["Step", "3 of 4: batch and expiry"]]},
        r2={"label": "Batch and expiry"}, form=form, step_number=3, step_total=4,
        step_label="Batch and expiry", submit_label="Save line",
        cancel_url=f"/purchases/receive/{check.pk}/2/",
        r4={"label": "Batch", "notices": notices},
    )  # fmt: skip


@requires("receipt.create")
@require_http_methods(["GET", "POST"])
def receive_finish(request: HttpRequest, check_id: uuid.UUID) -> HttpResponse:
    check = _own_check(request, check_id)
    if check is None:
        return _forbidden(request)
    noted = "" if check.payment_noted_minor is None else _money_text(check.payment_noted_minor)
    form = forms.FinishForm(
        request.POST or None, request.FILES or None,
        initial={"version": check.version, "invoice_reference": check.invoice_reference,
                 "payment_noted": noted, "payment_note": check.payment_note},
    )  # fmt: skip
    if request.method == "POST" and form.is_valid():
        data = form.cleaned_data
        upload = data.get("invoice_file")
        try:
            # One transaction: a refused submit keeps nothing of this step (a file written
            # before the refusal is left without a row and removed by the cleanup job).
            with transaction.atomic():
                saved = receiving.set_invoice_and_payment(
                _authority(request), check.pk, data["version"],
                    invoice_reference=data["invoice_reference"],
                    upload=upload.file if upload else None,
                    upload_name=upload.name if upload else "",
                    payment_noted=data["payment_noted"], payment_note=data["payment_note"],
                )  # fmt: skip
                receiving.submit(_authority(request), check.pk, saved.version)
        except ClinicError as error:
            if (response := _fail(request, form, error)) is not None:
                return response
        else:
            return redirect("/purchases/")
    return _page(
        request, "receive_finish", "Receive: invoice and save",
        [PURCHASES, {"label": check.number, "url": f"/purchases/receive/{check.pk}/2/"},
         {"label": "Invoice and save"}],
        r1={"label": "Delivery check", "facts": _check_facts(check, "4 of 4: invoice and save")},
        r2={"label": "Invoice and payment noted"}, form=form, multipart=True, step_number=4,
        step_total=4, step_label="Invoice and payment noted", submit_label="Send for verification",
        cancel_url=f"/purchases/receive/{check.pk}/2/",
        r3=_check_lines(check, links=False),
        r4={"label": "Draft only", "notices": [{"kind": "warn", "text": "Sending the check "
            "for verification keeps it a draft: the goods are not on-hand, and no payable, cost "
            "or cash exists, until another person verifies and posts it."}]},
    )  # fmt: skip


def _money_text(minor: int) -> str:
    exponent = settings.CLINIC_CURRENCY.exponent
    return f"{Decimal(minor).scaleb(-exponent):.{exponent}f}"


# --- verification (UI-27, UI-28) --------------------------------------------------------------


@requires("receipt.verify")
@require_safe
def awaiting(request: HttpRequest) -> HttpResponse:
    now = clock.now()
    checks = receiving.awaiting_verification()
    rows = [[
        _cell("Delivery check", check.number, f"/purchases/awaiting-verification/{check.pk}/"),
        _cell("Supplier", check.supplier.name),
        _cell("Delivered on", f"{check.delivery_date:%Y-%m-%d}"),
        _cell("Receiver", check.created_by.full_name),
        _cell("Waiting", _age(now - check.submitted_at) if check.submitted_at else ""),
    ] for check in checks]  # fmt: skip
    oldest = _age(now - checks[0].submitted_at) if checks and checks[0].submitted_at else "none"
    return _page(
        request, "awaiting_verification", "Awaiting verification", [PURCHASES, AWAITING],
        r1={"label": "Age", "facts": [["Delivery checks waiting", str(len(checks))],
                                      ["Oldest waiting", oldest]]},
        r3={"label": "Delivery checks", "columns": ["Delivery check", "Supplier", "Delivered on",
                                                    "Receiver", "Waiting"],
            "rows": rows, "filters": ["saved and not posted"],
            "empty_text": "Nothing matches: no delivery check is waiting."},
        r4={"label": "Not on-hand", "notices": [{"kind": "info", "text": "These goods are not "
            "on-hand until a verifier other than the receiver posts the check."}]},
    )  # fmt: skip


def _age(delta: timedelta) -> str:
    hours = int(delta.total_seconds() // 3600)
    return f"{hours // 24} d {hours % 24} h" if hours >= 24 else f"{hours} h"


@requires("receipt.verify")
@require_http_methods(["GET", "POST"])
def verify(request: HttpRequest, check_id: uuid.UUID) -> HttpResponse:
    authority = _authority(request)
    check = (
        DeliveryCheck.objects.select_related("supplier", "created_by", "invoice_attachment")
        .filter(pk=check_id, status="draft", submitted_at__isnull=False)
        .first()
    )
    if check is None:
        return _forbidden(request)
    own = authority.user is not None and check.created_by_id == authority.user.pk
    form = forms.VerifyForm(request.POST or None, initial={"version": check.version,
                                                          "key": uuid.uuid4()})  # fmt: skip
    if request.method == "POST":
        if own:
            return _forbidden(request)
        if form.is_valid():
            data = form.cleaned_data
            if check.payment_noted_minor is not None and not data["payment_draft_seen"]:
                form.add_error("payment_draft_seen", "Confirm the payment noted stays a draft.")
            else:
                try:
                    posting.verify_and_post(
                        CommandContext(authority, request_id=request_id(request)),
                        key=data["key"], check_id=check.pk, version=data["version"],
                    )  # fmt: skip
                except ClinicError as error:
                    if (response := _fail(request, form, error)) is not None:
                        return response
                else:
                    return redirect(f"/operations/{data['key']}/")
    if check.payment_noted_minor is None:
        del form.fields["payment_draft_seen"]
    invoice = "pending"
    if check.invoice_attachment is not None:
        invoice = f"file {check.invoice_attachment.source_name}"
    facts = [
        ["Delivery check", check.number],
        ["Status", "Awaiting verification"],
        ["Receiver", check.created_by.full_name],
        ["Supplier and reference", f"{check.supplier.name}, {check.delivery_reference}"],
        ["Invoice", f"{check.invoice_reference or 'reference pending'}; {invoice}"],
    ]
    if check.payment_noted_minor is not None:
        facts.append(
            [
                "Payment noted (draft only)",
                f"{check.payment_currency} {_money_text(check.payment_noted_minor)}",
            ]
        )
    r2: dict[str, Any] = {
        "label": "Verify and post",
        "text": f"Verifier: {authority.user.full_name if authority.user else ''}",
    }
    links = []
    if check.invoice_attachment is not None:
        links.append(
            {
                "label": f"Open invoice file {check.invoice_attachment.source_name}",
                "url": f"/purchases/attachments/{check.invoice_attachment.pk}/",
            }
        )
    if own:
        r2["actions"] = [
            {
                "label": "Verify and post",
                "reason": "You received this delivery; another person verifies it.",
            }
        ]
    return _page(
        request, "verify_receipt", f"Verify {check.number}", [PURCHASES, AWAITING,
                                                              {"label": check.number}],
        r1={"label": "Receipt", "facts": facts},
        r2=r2, form=None if own else form, submit_label="Verify and post",
        cancel_url="/purchases/awaiting-verification/",
        r3=_check_lines(check, links=False),
        r4={"label": "Before posting", "notices": [
            {"kind": "info", "text": "Only accepted quantity becomes owned stock; rejected "
             "goods are recorded and never stock. Posting creates no payable, cost or cash."},
            {"kind": "info", "text": "Goods are on-hand from the moment of "
             "posting, not from the delivery date."}], "links": links},
    )  # fmt: skip


@requires_any(("receipt.create",), ("receipt.verify",))
@require_safe
def attachment(request: HttpRequest, attachment_id: uuid.UUID) -> HttpResponse:
    check = (
        DeliveryCheck.objects.select_related("invoice_attachment")
        .filter(invoice_attachment_id=attachment_id)
        .first()
    )
    if check is None or check.invoice_attachment is None:
        return _forbidden(request)
    # The receiver reads the file of their own draft; a verifier reads it while the check
    # awaits their verification. Posted invoices are read through S06, not here.
    me = _authority(request).user
    maker = me is not None and check.created_by_id == me.pk
    awaiting = check.submitted_at is not None and _authority(request).has("receipt.verify")
    if check.status != "draft" or not (maker or awaiting):
        return _forbidden(request)
    try:
        content = documents.read(check.invoice_attachment)
    except ClinicError as error:
        return error_response(request, error)
    response = HttpResponse(content.data, content_type=check.invoice_attachment.media_type)
    response["Content-Disposition"] = "attachment"
    response["X-Content-Type-Options"] = "nosniff"
    return response


# --- order lines not supplied (UI-29, UI-30) --------------------------------------------------


@requires("order.line.update")
@require_safe
def not_supplied(request: HttpRequest) -> HttpResponse:
    filter_form = forms.SupplierFilterForm(request.GET or None)
    forms.choose(filter_form, "supplier", [("", "All suppliers"), *_supplier_choices()])
    supplier = None
    if filter_form.is_valid() and filter_form.cleaned_data["supplier"]:
        supplier = Supplier.objects.filter(pk=filter_form.cleaned_data["supplier"]).first()
    found = [(line, q) for line, q in orders.open_lines(supplier=supplier)
             if line.order.status == "ordered"]  # fmt: skip
    received = orders.received_by_line(line.pk for line, _ in found)
    rows = [[
        _cell("Order line", f"{line.order.number} line {line.line_no}",
              f"/purchases/not-supplied/{line.pk}/"),
        _cell("Item", line.item),
        _cell("Ordered", units.show(line.ordered_base, line.item.base_unit)),
        _cell("Received", units.show(received.get(line.pk, Decimal(0)), line.item.base_unit)),
        _cell("Open", units.show(quantity, line.item.base_unit)),
        _cell("Times requested", line.times_requested),
        _cell("Disposition", DISPOSITION_TEXT[line.disposition]),
    ] for line, quantity in found]  # fmt: skip
    repeated = sorted({str(line.item) for line, _ in found if line.times_requested > 1})
    notices = [{"kind": "info", "text": "A line stays open until it is received, carried "
                "forward or cancelled; nothing is reordered automatically."}]  # fmt: skip
    if repeated:
        notices.insert(0, {"kind": "warn", "text": "Requested more than once: "
                           + ", ".join(repeated) + "."})  # fmt: skip
    scope = supplier.name if supplier else "All suppliers"
    return _page(
        request, "lines_not_supplied", "Lines not supplied", [PURCHASES, NOT_SUPPLIED],
        r1={"label": "Supplier scope", "text": f"Showing: {scope}."},
        r2={"label": "Update line", "text": "Choose a line to record what the supplier did."},
        r3={"label": "Open ordered lines", "columns": ["Order line", "Item", "Ordered",
            "Received", "Open", "Times requested", "Disposition"], "rows": rows,
            "filters": [scope, "ordered requests", "open quantity above zero"],
            "empty_text": "Nothing matches: no ordered line is open."},
        r4={"label": "Warnings and suppliers", "notices": notices,
            "links": _supplier_links(
                _authority(request), {line.order.supplier for line, _ in found}
            )},
    )  # fmt: skip


@requires("order.line.update")
@require_http_methods(["GET", "POST"])
def line_disposition(request: HttpRequest, line_id: uuid.UUID) -> HttpResponse:
    authority = _authority(request)
    line = (
        PurchaseOrderLine.objects.select_related("order", "order__supplier", "item")
        .filter(pk=line_id, order__status="ordered")
        .first()
    )
    if line is None:
        return _forbidden(request)
    drafts = PurchaseOrder.objects.filter(supplier=line.order.supplier, status="draft")
    form = forms.DispositionForm(request.POST or None, initial={"version": line.version})
    forms.choose(
        form,
        "target",
        [("", "Not carrying forward")] + [(str(o.pk), o.number) for o in drafts.order_by("number")],
    )
    if request.method == "POST" and form.is_valid():
        data = form.cleaned_data
        target = drafts.filter(pk=data["target"]).first() if data["target"] else None
        try:
            orders.set_disposition(
                authority, line.pk, data["version"], disposition=data["disposition"],
                note=data["note"], target_order=target,
            )  # fmt: skip
        except ClinicError as error:
            if (response := _fail(request, form, error)) is not None:
                return response
        else:
            return redirect("/purchases/not-supplied/")
    received = orders.received_by_line([line.pk])
    others = [o for o, _ in orders.open_lines(item=line.item) if o.pk != line.pk]
    notices = [{"kind": "warn", "text": f"{line.item} is also open on "
                + ", ".join(o.order.number for o in others) + ". Carrying forward may order it "
                "twice."}] if others else [{"kind": "info", "text": "No other open line for "
                "this item."}]  # fmt: skip
    return _page(
        request, "line_disposition", f"{line.order.number} line {line.line_no}",
        [PURCHASES, NOT_SUPPLIED, {"label": f"{line.order.number} line {line.line_no}"}],
        r1={"label": "Line", "facts": [["Item", str(line.item)],
            ["Supplier", line.order.supplier.name],
            ["Open", units.show(orders.open_quantity(line, received), line.item.base_unit)],
            ["Times requested", str(line.times_requested)]]},
        r2={"label": "Disposition", "text": "To carry forward, start a draft request for this "
            "supplier first." if not drafts.exists() else ""},
        form=form, submit_label="Save disposition", cancel_url="/purchases/not-supplied/",
        r4={"label": "Duplicate orders", "notices": notices},
    )  # fmt: skip


# --- reorder review (UI-10) -------------------------------------------------------------------


@requires("stock.read", "purchase.request")
@require_safe
def reorder(request: HttpRequest) -> HttpResponse:
    items = list(Item.objects.filter(is_active=True).order_by("name_key")[:200])
    on_hand = dict(
        StockBalance.objects.filter(batch__item__in=items)
        .values_list("batch__item")
        .annotate(total=Sum("quantity"))
    )
    open_by_item: dict[Any, Decimal] = {}
    for line, quantity in orders.open_lines():
        open_by_item[line.item_id] = open_by_item.get(line.item_id, Decimal(0)) + quantity
    rows = [[
        _cell("Item", item, f"/stock/items/{item.pk}/"),
        _cell("On-hand (all locations)", units.show(on_hand.get(item.pk) or Decimal(0),
                                                     item.base_unit)),
        _cell("Open order quantity", units.show(open_by_item.get(item.pk, Decimal(0)),
                                                item.base_unit)),
        _cell("Review level", "not set"),
    ] for item in items]  # fmt: skip
    warned = [item for item in items if item.pk in open_by_item]
    notices = [{"kind": "info", "text": "Nothing is ordered automatically; a person decides."}]
    if warned:
        notices.insert(0, {"kind": "warn", "text": "Already on order: "
                           + ", ".join(str(item) for item in warned) + "."})  # fmt: skip
    return _page(
        request, "reorder", "Reorder review", [{"label": "Stock", "url": "/stock/"},
                                                {"label": "Reorder review"}],
        r1={"label": "Scope", "text": "Active items. Review levels are blank by default and the "
            "catalogue has no field for them yet, so every item is listed."},
        r2={"label": "Start an order", "actions": [{"label": "Start order",
                                                    "url": "/purchases/request/"}]},
        r3={"label": "Items", "columns": ["Item", "On-hand (all locations)",
                                          "Open order quantity", "Review level"],
            "rows": rows, "filters": ["active items", "first 200 by name"],
            "empty_text": "Nothing matches: no active items."},
        r4={"label": "Warnings", "notices": notices},
    )  # fmt: skip
