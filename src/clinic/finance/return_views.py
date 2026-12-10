"""S06 screens for returns to suppliers: Returns and expiry (UI-11), Return dispatch (UI-12) and
the Return policy setting (UI-67).

Same page contract as :mod:`clinic.finance.supplier_views`; UI-12 and UI-67 are two steps of one
request each, the last posting. A dispatch moves stock out and posts no money; what the supplier
gives for it is recognized and linked later (UI-35, for a credit). The REPORTED period (expired
items within three months after delivery, counted from delivery; coverage unknown) is a notice,
never a default: a supplier's period is known only from a confirmed policy (UI-67).
"""

from __future__ import annotations

import uuid
from datetime import date
from typing import Any

from django import forms
from django.db import transaction
from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect
from django.views.decorators.http import require_http_methods

from clinic.catalogue.views import EXPIRY_HORIZON_DAYS
from clinic.finance import supplier_returns
from clinic.finance.supplier_statement import policy_label
from clinic.finance.supplier_views import (
    SETTLEMENT_LINK_NOTICE,
    authority_of,
    cell,
    command_context,
    date_field,
    forbidden,
    is_uuid,
    notice,
    page,
    posted,
    posted_key,
    replays_key,
    show_error,
    step_piece,
    step_to_draw,
    supplier_named,
    walk_data,
)
from clinic.identity.permissions import error_response, requires
from clinic.inventory.models import StockLayer
from clinic.operations.models import PostedDocument
from clinic.purchasing import orders, returns, units
from clinic.purchasing.forms import choose
from clinic.purchasing.models import RETURN_REASONS, Supplier, SupplierReturnLine
from clinic.shared import clock
from clinic.shared.errors import ClinicError, ErrorCode
from clinic.ui.forest import breadcrumb
from clinic.ui.forms import ClinicForm
from clinic.ui.wording import no_access

SHOWN = 100


def _suppliers() -> list[Supplier]:
    return list(Supplier.objects.filter(is_active=True))


class SupplierScopeForm(ClinicForm):
    supplier = forms.ChoiceField(label="Supplier", required=False)


def _scope(request: HttpRequest, *, blank: str) -> tuple[SupplierScopeForm, Supplier | None]:
    """The supplier named in the address (``?supplier=``), if it is one of the active ones."""
    form = SupplierScopeForm(
        {"supplier": request.GET.get("supplier", "")} if request.GET else None,
        auto_id="scope_%s",
    )
    choose(form, "supplier", [("", blank), *[(str(s.pk), s.name) for s in _suppliers()]])
    chosen = None
    wanted = request.GET.get("supplier", "")
    if wanted:
        chosen = next((s for s in _suppliers() if str(s.pk) == wanted), None)
    return form, chosen


def _expiry(layer: StockLayer) -> str:
    batch = layer.batch
    if batch.expiry_date is None:
        return "no expiry printed"
    if batch.expiry_precision == "month":
        return f"expires {batch.expiry_date:%b %Y}"
    return f"expires {batch.expiry_date.isoformat()}"


def _standing(document_id: uuid.UUID | None) -> bool:
    return not PostedDocument.objects.filter(reversal_of_id=document_id).exists()


def layers_by_supplier(
    wanted: Supplier | None = None,
) -> dict[uuid.UUID, list[returns.ReturnableLayer]]:
    """Layers with stock that came from a standing receipt, grouped by the receiving supplier
    (one pass over the layers; :func:`clinic.purchasing.returns.returnable_layers` for one)."""
    found: dict[uuid.UUID, list[returns.ReturnableLayer]] = {}
    layers = (
        StockLayer.objects.filter(remaining__gt=0)
        .select_related("batch", "batch__item", "location", "created_by")
        .order_by("batch__item__display_name", "origin_date", "origin_sequence")
    )
    for layer in layers:
        line = returns.receipt_line_of(layer)
        if line is None:
            continue
        supplier_id = line.check_document.supplier_id
        if wanted is not None and supplier_id != wanted.pk:
            continue
        if not _standing(line.check_document.posted_document_id):
            continue
        found.setdefault(supplier_id, []).append(
            returns.ReturnableLayer(layer, line, returns.return_period(line))
        )
    return found


def _has_confirmed_policy(supplier: Supplier, today: date) -> bool:
    policy = orders.current_policy(supplier, today)
    return policy is not None and policy.status == "confirmed"


def _sort_key(row: returns.ReturnableLayer) -> tuple[int, date, str]:
    deadline = row.period.deadline
    return (0 if deadline else 1, deadline or row.period.delivery_date, str(row.layer.pk))


# --- UI-11 Returns and expiry -----------------------------------------------------------------


@requires("stock.read")
@require_http_methods(["GET"])
def returns_list(request: HttpRequest) -> HttpResponse:
    authority = authority_of(request)
    today = clock.local_date()
    scope, chosen = _scope(request, blank="All suppliers")
    grouped = layers_by_supplier(chosen)
    names = {s.pk: s.name for s in _suppliers()}
    rows = sorted(
        (row for supplier_id, group in grouped.items() if supplier_id in names for row in group),
        key=_sort_key,
    )
    horizon = today.toordinal() + EXPIRY_HORIZON_DAYS
    soon = sum(
        1
        for row in rows
        if row.layer.batch.expiry_date is not None
        and today <= row.layer.batch.expiry_date
        and row.layer.batch.expiry_date.toordinal() <= horizon
    )
    shown_suppliers = [chosen] if chosen is not None else _suppliers()
    facts = [
        ["Near-expiry horizon", f"{EXPIRY_HORIZON_DAYS} days"],
        ["Layers with stock expiring within it", soon],
        *[[f"Return policy, {s.name}", policy_label(s, today)] for s in shown_suppliers],
    ]
    table_rows = [
        [
            cell("Supplier", names[row.receipt_line.check_document.supplier_id]),
            cell("Item", row.layer.batch.item),
            cell("Batch", f"{row.layer.batch.lot or 'no lot'}, {_expiry(row.layer)}"),
            cell("Delivered", row.period.delivery_date.isoformat()),
            cell(
                "Remaining",
                units.show(row.layer.remaining, row.layer.batch.item.base_unit),
            ),
            cell("Return by", row.period.label),
        ]
        for row in rows[:SHOWN]
    ]
    pending, pending_total = _pending_rows(chosen)
    if authority.has("stock.adjust"):
        dispatch = {
            "label": "Record return dispatch",
            "url": "/stock/returns/dispatch/" + (f"?supplier={chosen.pk}" if chosen else ""),
        }
    else:
        dispatch = {
            "label": "Record return dispatch",
            "reason": no_access("stock adjustments", "stock.adjust"),
        }
    # S05 built UI-13 at /stock/adjust/ (root link at the S05 merge, gate G05-07).
    if authority.has("stock.adjust"):
        adjust = {"label": "Adjust expiry or damage", "url": "/stock/adjust/"}
    else:
        adjust = {
            "label": "Adjust expiry or damage",
            "reason": no_access("stock adjustments", "stock.adjust"),
        }
    notes = [
        notice(
            "warn",
            "Settlement pending: a dispatched return stays pending until a "
            "credit, refund or replacement is linked to it.",
        ),
        notice("info", SETTLEMENT_LINK_NOTICE),
        notice("info", returns.REPORTED_PERIOD),
    ]
    if pending_total > len(pending):
        notes.append(
            notice(
                "info",
                f"Showing the first {len(pending)} of {pending_total} returned lines awaiting "
                "settlement, newest dispatch first. Choose a supplier to narrow the list.",
            )
        )
    return page(
        request,
        "returns",
        "Returns and expiry",
        breadcrumb("UI-11", capabilities=authority.capabilities),
        r1={
            "label": "Horizon and return policies",
            "facts": facts,
            "scope": {"form": scope, "submit": "Show"},
        },
        r2={
            "label": "Actions",
            "actions": [
                dispatch,
                adjust,
            ],
        },
        r3={
            "label": "Stock that can be returned",
            "columns": ["Supplier", "Item", "Batch", "Delivered", "Remaining", "Return by"],
            "rows": table_rows,
            "filters": [
                f"supplier {chosen.name}" if chosen else "all suppliers",
                f"first {SHOWN}" if len(rows) > SHOWN else "all layers",
            ],
            "empty_text": "No stock from a standing receipt is available to return.",
        },
        r4={
            "label": "Returns awaiting credit",
            "notices": notes,
            "table": {
                "label": "Returns awaiting credit",
                "columns": ["Return", "Supplier", "Item", "Pending", "Return period"],
                "rows": pending,
                "empty_text": "No dispatched return waits for a credit, refund or replacement.",
            },
        },
    )


def _pending_rows(chosen: Supplier | None) -> tuple[list[list[dict[str, Any]]], int]:
    """The first ``SHOWN`` returned lines with a quantity still pending, newest dispatch first
    (the filter comes before the limit, so an old pending line is not cut off by settled ones),
    and how many such lines there are in all."""
    lines = SupplierReturnLine.objects.select_related(
        "supplier_return", "supplier_return__supplier", "receipt_line", "receipt_line__item"
    ).order_by("-supplier_return__dispatch_date", "line_no")
    if chosen is not None:
        lines = lines.filter(supplier_return__supplier=chosen)
    rows: list[list[dict[str, Any]]] = []
    total = 0
    for line in lines:
        left = supplier_returns.pending_quantity(line)
        if left <= 0:
            continue
        total += 1
        if len(rows) == SHOWN:
            continue
        item = line.receipt_line.item
        period = (
            returns.POLICY_UNKNOWN if line.deadline is None else f"By {line.deadline.isoformat()}"
        )
        rows.append(
            [
                cell("Return", f"{line.supplier_return.reference}, line {line.line_no}"),
                cell("Supplier", line.supplier_return.supplier.name),
                cell("Item", item),
                cell("Pending", units.show(left, item.base_unit)),
                cell("Return period", period),
            ]
        )
    return rows, total


# --- UI-12 Return dispatch --------------------------------------------------------------------


class DispatchHeadForm(ClinicForm):
    reference = forms.CharField(
        label="Dispatch reference", max_length=64, help_text="The return note or slip number."
    )
    reason = forms.ChoiceField(label="Why the goods go back", choices=RETURN_REASONS)
    dispatch_date = date_field("Dispatch date")


class DispatchLayerForm(ClinicForm):
    layer = forms.ChoiceField(label="Stock to send back")
    quantity = forms.CharField(
        label="Quantity sent back", max_length=40, help_text="In the item's base unit."
    )
    evidence = forms.CharField(
        label="Evidence the supplier takes it back",
        max_length=300,
        required=False,
        help_text="Needed outside a confirmed return period or when the policy is unknown.",
    )


DISPATCH_STEPS = ("Dispatch note", "Stock sent back")


@requires("stock.adjust")
@require_http_methods(["GET", "POST"])
@replays_key
def dispatch(request: HttpRequest) -> HttpResponse:
    """Two steps, two requests: the note (reference, reason, date), then the stock sent back; the
    second posts. The chosen supplier and the note travel in hidden fields."""
    authority = authority_of(request)
    today = clock.local_date()
    scope, chosen = _scope(request, blank="Choose a supplier")
    if request.method == "POST" and chosen is None:
        posted_supplier = request.POST.get("supplier", "")
        chosen = (
            supplier_named(uuid.UUID(posted_supplier))
            if posted_supplier and is_uuid(posted_supplier)
            else None
        )
        if chosen is None:
            return forbidden(request)
        scope.initial["supplier"] = str(chosen.pk)
    crumbs = breadcrumb("UI-12", capabilities=authority.capabilities)
    notes = [
        notice(
            "warn",
            "Settlement pending: sending goods back moves stock out and records no money. A "
            "credit, refund or replacement is linked to this return later (Supplier credit).",
        ),
        notice("info", returns.REPORTED_PERIOD),
    ]
    if chosen is None:
        return page(
            request,
            "return_dispatch",
            "Return dispatch",
            crumbs,
            r1={
                "label": "Supplier and layers",
                "scope": {"form": scope, "submit": "Show stock"},
                "text": "Choose the supplier the goods go back to.",
            },
            r2={"label": "Dispatch", "text": "Choose a supplier first; its stock is listed here."},
            r4={"label": "Settlement and policy", "notices": notes},
        )
    layers = returns.returnable_layers(chosen)
    data_in = request.POST if request.method == "POST" else request.GET
    asked, bindings = walk_data(request, data_in, first=1, last=2)
    head = DispatchHeadForm(bindings[0], initial={"dispatch_date": today})
    body = DispatchLayerForm(bindings[1])
    choose(
        body,
        "layer",
        [
            (
                str(row.layer.pk),
                f"{row.layer.batch.item}, lot {row.layer.batch.lot or 'none'}, delivered "
                f"{row.period.delivery_date.isoformat()}: "
                f"{units.show(row.layer.remaining, row.layer.batch.item.base_unit)} left; "
                f"{row.period.label}",
            )
            for row in layers
        ],
    )
    head_ok = head.is_bound and head.is_valid()
    body_ok = body.is_bound and body.is_valid()
    key = posted_key(request)
    if request.method == "POST":
        if key is None:
            body.add_error(None, "Reload the dispatch screen and try again.")
        elif head_ok and body_ok:
            try:
                return posted(
                    returns.dispatch_return(
                        command_context(request),
                        key=key,
                        supplier_id=chosen.pk,
                        dispatch_date=head.cleaned_data["dispatch_date"],
                        reference=head.cleaned_data["reference"],
                        reason=head.cleaned_data["reason"],
                        lines=[
                            returns.ReturnLineInput(
                                body.cleaned_data["layer"],
                                body.cleaned_data["quantity"],
                                body.cleaned_data["evidence"],
                            )
                        ],
                    )
                )
            except ClinicError as error:
                if error.code is ErrorCode.FORBIDDEN:
                    return error_response(request, error)
                show_error([body, head], error)
    shown = step_to_draw([head, body], 1, asked)
    unknown = sum(1 for row in layers if not row.period.known)
    if unknown:
        notes.insert(
            1,
            notice(
                "warn",
                f"Return policy unknown for {unknown} of these layers: there is no deadline, and "
                "a line is sent back only with evidence that the supplier takes it. Record the "
                "policy under Settings, Return policy.",
            ),
        )
    return page(
        request,
        "return_dispatch",
        "Return dispatch",
        crumbs,
        r1={
            "label": "Supplier and layers",
            "facts": [
                ["Supplier", chosen.name],
                ["Layers with stock", len(layers)],
                ["Return policy", policy_label(chosen, today)],
            ],
            "scope": {"form": scope, "submit": "Show stock"},
        },
        r2={
            "label": "Dispatch",
            "blocks": [
                step_piece(
                    request,
                    [head, body],
                    shown,
                    first=1,
                    total=2,
                    labels=DISPATCH_STEPS,
                    submit="Record dispatch",
                    extras=[("supplier", chosen.pk)],
                    key=key or uuid.uuid4(),
                    cancel="/stock/returns/",
                )
            ],
        },
        r4={"label": "Settlement and policy", "notices": notes},
    )


# --- UI-67 Return policy ----------------------------------------------------------------------

POLICY_STATUS = [
    ("unknown", "Unknown (no period is assumed)"),
    ("confirmed", "Confirmed"),
]
POLICY_STEPS = ("Policy status and start", "Terms and evidence")


class PolicyHeadForm(ClinicForm):
    status = forms.ChoiceField(label="Policy status", choices=POLICY_STATUS)
    effective_from = date_field("In force from")


class PolicyEvidenceForm(ClinicForm):
    duration_days = forms.IntegerField(
        label="Days allowed after delivery",
        required=False,
        min_value=1,
        max_value=3650,
        help_text="Counted from the delivery date, not from expiry. Confirmed policies only.",
    )
    evidence = forms.CharField(
        label="Evidence",
        max_length=300,
        required=False,
        help_text="What shows the supplier's terms. Needed for a confirmed policy.",
    )
    eligible_items = forms.CharField(
        label="Items covered, if limited", max_length=300, required=False
    )


def _latest_version(supplier: Supplier) -> int:
    found = supplier.policies.order_by("-version").values_list("version", flat=True).first()
    return int(found or 0)


@requires("clinic.configure")
@require_http_methods(["GET", "POST"])
def return_policy(request: HttpRequest) -> HttpResponse:
    """Two steps, two requests: the status and the date it is in force from, then the terms and
    evidence; the second records the version. The chosen supplier, step 1 and the latest
    version when the page was drawn travel in hidden fields: recording refuses a page drawn
    before a newer version, so a resubmitted page does not record the version twice (root gate
    G06-13; S03's ``record_return_policy`` takes no operation key). The version is compared
    under the supplier row lock that ``record_return_policy`` takes, so two submissions of one
    page cannot both pass (gate round 2, Z3)."""
    authority = authority_of(request)
    today = clock.local_date()
    scope, chosen = _scope(request, blank="Choose a supplier")
    if request.method == "POST":
        wanted = request.POST.get("supplier", "")
        chosen = supplier_named(uuid.UUID(wanted)) if wanted and is_uuid(wanted) else None
        if chosen is None:
            return forbidden(request)
        scope.initial["supplier"] = str(chosen.pk)
    data_in = request.POST if request.method == "POST" else request.GET
    asked, bindings = walk_data(request, data_in, first=1, last=2)
    head = PolicyHeadForm(bindings[0], initial={"effective_from": today})
    body = PolicyEvidenceForm(bindings[1])
    if request.method == "POST" and chosen is not None:
        if head.is_valid() and body.is_valid():
            data = {**head.cleaned_data, **body.cleaned_data}
            try:
                with transaction.atomic():
                    Supplier.objects.select_for_update().get(pk=chosen.pk)
                    if request.POST.get("seen_version", "") != str(_latest_version(chosen)):
                        raise ClinicError(
                            ErrorCode.VERSION_CONFLICT,
                            "This supplier's return policy changed since this page was opened; "
                            "nothing was recorded.",
                            suggested_next_action=(
                                "Open the policy again and check the latest version."
                            ),
                        )
                    version = orders.record_return_policy(
                        authority,
                        chosen,
                        status=data["status"],
                        effective_from=data["effective_from"],
                        duration_days=data["duration_days"],
                        eligible_items=data["eligible_items"],
                        evidence=data["evidence"],
                    )
            except ClinicError as error:
                if error.code is ErrorCode.FORBIDDEN:
                    return error_response(request, error)
                show_error([body, head], error)
            else:
                return redirect(
                    f"/settings/return-policy/?supplier={chosen.pk}&recorded={version.version}"
                )
    shown = step_to_draw([head, body], 1, asked)
    unknown = [s for s in _suppliers() if not _has_confirmed_policy(s, today)]
    notes = [notice("info", returns.REPORTED_PERIOD)]
    recorded = request.GET.get("recorded", "")
    if recorded.isdigit():
        notes.insert(0, notice("ok", f"Return policy version {recorded} recorded."))
    if not unknown:
        notes.append(notice("info", "Every active supplier has a confirmed return policy."))
    facts: list[list[Any]] = []
    if chosen is not None:
        current = orders.current_policy(chosen, today)
        facts = [["Supplier", chosen.name], ["Current policy", policy_label(chosen, today)]]
        if current is not None and current.status == "confirmed":
            facts.append(["Evidence", current.evidence])
    return page(
        request,
        "return_policy",
        "Return policy",
        breadcrumb("UI-67", capabilities=authority.capabilities),
        r1={
            "label": "Supplier",
            "facts": facts,
            "scope": {"form": scope, "submit": "Show policy"},
            **({} if facts else {"text": "Choose the supplier whose policy you are recording."}),
        },
        r2={
            "label": "Policy",
            **(
                {
                    "blocks": [
                        step_piece(
                            request,
                            [head, body],
                            shown,
                            first=1,
                            total=2,
                            labels=POLICY_STEPS,
                            submit="Record policy version",
                            extras=[
                                ("supplier", chosen.pk),
                                ("seen_version", _latest_version(chosen)),
                            ],
                            cancel="/settings/",
                        )
                    ]
                }
                if chosen is not None
                else {"text": "Choose a supplier first."}
            ),
        },
        r4={
            "label": "Suppliers with an unknown policy",
            "notices": notes,
            "table": {
                "label": "Return policy unknown",
                "columns": ["Supplier", "Policy"],
                "rows": [
                    [
                        cell("Supplier", s.name, f"/settings/return-policy/?supplier={s.pk}"),
                        cell("Policy", returns.POLICY_UNKNOWN),
                    ]
                    for s in unknown
                ],
                "empty_text": "No active supplier has an unknown policy.",
            },
        },
    )
