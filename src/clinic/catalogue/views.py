"""Stock and Item screens (UI-06 to UI-09) and the batch export.

Reads need ``catalogue.read`` and ``stock.read``; every change needs ``catalogue.edit``;
the export needs ``data.export`` as well. Nothing here posts stock: quantities arrive with S02,
so on-hand and available are shown as "not yet tracked" rather than as zero.
"""

from __future__ import annotations

import base64
import csv
import hashlib
import io
from datetime import timedelta
from decimal import Decimal
from typing import Any, Final
from uuid import UUID

from django.db.models import Q
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_http_methods

from clinic.catalogue import services
from clinic.catalogue.forms import (
    BatchForm,
    ItemDetailsForm,
    ItemIdentityForm,
    ItemUnitsEditForm,
    ItemUnitsForm,
    PackForm,
    SearchForm,
    freeze,
)
from clinic.catalogue.models import Item
from clinic.identity import services as identity
from clinic.identity.permissions import Authority, requires
from clinic.inventory import services as inventory
from clinic.inventory.models import Batch
from clinic.shared import clock
from clinic.shared.errors import ClinicError, ErrorCode
from clinic.shared.text import normalize_text
from clinic.ui.crumbs import climbable

PAGE_DEFAULT: Final = 25
PAGE_MAX: Final = 100
DRAFT_KEY: Final = "clinic_item_draft"
EXPIRY_HORIZON_DAYS: Final = 90

STOCK: Final = {"label": "Stock", "url": "/stock/"}


def _authority(request: HttpRequest) -> Authority:
    return request.authority  # type: ignore[attr-defined, no-any-return]


def _version(request: HttpRequest) -> int:
    """The edit version the form was loaded at; anything unreadable counts as stale."""
    try:
        return int(request.POST.get("version", 0))
    except ValueError:
        return 0


def _loaded_version(request: HttpRequest, item: Item) -> int:
    """The version for the form's hidden token: after a failed submit, the one the person
    originally loaded (so a second click is still checked against it, never the fresh row)."""
    return _version(request) if request.method == "POST" else item.version


def _form_page(request: HttpRequest, form: Any, **context: Any) -> HttpResponse:
    # The trail climbs only through screens this person can open (G05-26): Add an item needs
    # catalogue.edit, not stock.read, so its Stock crumb is shown to those who can open Stock.
    if "breadcrumb" in context:
        context["breadcrumb"] = climbable(_authority(request).capabilities, context["breadcrumb"])
    return render(request, "clinic/form_page.html", {"form": form, **context})


def _crumbs(item: Item | None = None, *tail: str) -> list[dict[str, str]]:
    crumbs = [STOCK]
    if item is not None:
        crumbs.append({"label": item.display_name, "url": f"/stock/items/{item.pk}/"})
    crumbs.extend({"label": label} for label in tail)
    if crumbs and "url" in crumbs[-1]:
        crumbs[-1] = {"label": crumbs[-1]["label"]}
    return crumbs


# --- list (UI-06) -----------------------------------------------------------------------------


def _encode_cursor(item: Item) -> str:
    raw = f"{item.name_key}\x1f{item.pk}".encode()
    return base64.urlsafe_b64encode(raw).decode()


def _decode_cursor(text: str) -> tuple[str, str] | None:
    try:
        name_key, _, ident = base64.urlsafe_b64decode(text.encode()).decode().partition("\x1f")
        return name_key, str(UUID(ident))
    except ValueError:
        return None


def _item_query(q: str) -> Q:
    query = Q(is_active=True)
    for term in q.split():
        key = normalize_text(term)
        query &= (
            Q(sku_key__contains=key)
            | Q(name_key__contains=key)
            | Q(strength_key__contains=key)
            | Q(form_key__contains=key)
        )
    return query


@requires("catalogue.read", "stock.read")
def stock_list(request: HttpRequest) -> HttpResponse:
    authority = _authority(request)
    form = SearchForm(request.GET)
    data = form.cleaned_data if form.is_valid() else {}
    q = str(data.get("q", "")).strip()
    try:
        requested = int(data.get("page_size") or PAGE_DEFAULT)
    except ValueError:
        requested = PAGE_DEFAULT
    page_size = max(1, min(requested, PAGE_MAX))
    items = Item.objects.filter(_item_query(q))
    cursor = _decode_cursor(str(data.get("cursor", ""))) if data.get("cursor") else None
    if cursor is not None:
        items = items.filter(Q(name_key__gt=cursor[0]) | Q(name_key=cursor[0], id__gt=cursor[1]))
    page = list(items.order_by("name_key", "id")[: page_size + 1])
    more = len(page) > page_size
    page = page[:page_size]
    today = clock.local_date()
    horizon = today + timedelta(days=EXPIRY_HORIZON_DAYS)
    batches = Batch.objects.select_related("item").filter(item__is_active=True)
    notices = {
        "expired": sum(1 for b in batches if not inventory.batch_eligibility(b, today).usable
                       and b.provenance_status == "verified"),
        "held": batches.exclude(provenance_status="verified").count(),
        "soon": batches.filter(
            provenance_status="verified", expiry_date__gte=today, expiry_date__lte=horizon
        ).count(),
    }  # fmt: skip
    pharmacy = inventory.pharmacy_location()
    return render(
        request,
        "catalogue/stock_list.html",
        {
            "items": page,
            "next_cursor": _encode_cursor(page[-1]) if more and page else "",
            "applied": {"q": q, "page_size": page_size},
            "can_edit": authority.has("catalogue.edit"),
            "can_export": authority.has("data.export"),
            "notices": notices,
            "horizon": EXPIRY_HORIZON_DAYS,
            "location": pharmacy.name if pharmacy else "No pharmacy location configured yet",
            "as_of": clock.now(),
            "breadcrumb": [{"label": "Stock"}],
        },
    )


# --- item (UI-07) -----------------------------------------------------------------------------


@requires("catalogue.read", "stock.read")
def item_detail(request: HttpRequest, item_id: UUID) -> HttpResponse:
    authority = _authority(request)
    item = get_object_or_404(Item, pk=item_id)
    today = clock.local_date()
    rows = [
        {
            "batch": batch,
            "expiry": inventory.expiry_text(batch),
            "eligibility": inventory.batch_eligibility(batch, today),
        }
        for batch in item.batches.all()
    ]
    return render(
        request,
        "catalogue/item_detail.html",
        {
            "item": item,
            "rows": rows,
            "packs": services.current_conversions(item, today),
            "can_edit": authority.has("catalogue.edit"),
            "frozen": item.units_frozen_at is not None,
            "similar": services.find_similar(item.display_name, exclude=item),
            "breadcrumb": _crumbs(None, item.display_name),
        },
    )


# --- item forms (UI-08, UI-09) ----------------------------------------------------------------


@requires("catalogue.read", "catalogue.edit")
@require_http_methods(["GET", "POST"])
def item_new_identity(request: HttpRequest) -> HttpResponse:
    form = ItemIdentityForm(request.POST or request.session.get(DRAFT_KEY))
    similar: list[Item] = []
    if request.method == "POST" and form.is_valid():
        request.session[DRAFT_KEY] = dict(form.cleaned_data)
        return redirect("/stock/items/new/units/")
    if form.is_bound and form.data.get("display_name"):
        similar = services.find_similar(str(form.data.get("display_name")))
    return _form_page(
        request,
        form,
        heading="Add an item",
        context_text="Step 1 of 2: who the product is, as written on the pack.",
        submit_label="Next: units",
        cancel_url="/stock/",
        step_number=1, step_total=2, step_label="Identity",
        breadcrumb=_crumbs(None, "Add an item"),
        notices=_ambiguity_notices(similar),
    )  # fmt: skip


def _ambiguity_notices(similar: list[Item]) -> list[str]:
    if not similar:
        return []
    listed = "; ".join(
        f"{i.sku}: {i.display_name} {i.strength_text} {i.dosage_form}" for i in similar
    )
    return [
        "Items with the same name already exist, so check this one is really different "
        f"(strength or form). Nothing is merged automatically. {listed}"
    ]


def _is_one(text: str) -> bool:
    try:
        return Decimal(text.strip()) == 1
    except ArithmeticError:
        return False


def _pack_error(form: Any, error: ClinicError, *, whole: bool) -> None:
    """A pack size that would split a stock unit says what a pack must hold, rather than a
    ratio rule or an example the form would then refuse (P-09)."""
    if whole and error.code is ErrorCode.UNIT_PRECISION and "units_per_pack" in error.field_errors:
        form.add_error(
            "units_per_pack", "A pack must hold a whole number of stock units (at least 1)."
        )
    else:
        form.add_clinic_error(error)


@requires("catalogue.read", "catalogue.edit")
@require_http_methods(["GET", "POST"])
def item_new_units(request: HttpRequest) -> HttpResponse:
    draft = request.session.get(DRAFT_KEY)
    if not draft:
        return redirect("/stock/items/new/")
    form = ItemUnitsForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        try:
            item = services.create_item(
                _authority(request),
                sku=draft["sku"],
                display_name=draft["display_name"],
                strength_text=draft["strength_text"],
                dosage_form=draft["dosage_form"],
                base_unit=form.cleaned_data["base_unit"],
                quantum=form.cleaned_data["quantum"],
                pack_label=form.cleaned_data["pack_label"],
                units_per_pack=form.cleaned_data["units_per_pack"],
            )
        except ClinicError as error:
            if set(error.field_errors) & {"sku", "display_name"}:
                form.add_error(None, error.message + " Go back to step 1 to change it.")
            else:
                _pack_error(form, error, whole=_is_one(form.cleaned_data["quantum"]))
        else:
            request.session.pop(DRAFT_KEY, None)
            return redirect(f"/stock/items/{item.pk}/")
    return _form_page(
        request,
        form,
        heading="Add an item",
        context_text=f"Step 2 of 2: units for {draft['display_name']} {draft['strength_text']}.",
        submit_label="Create item",
        cancel_url="/stock/items/new/",
        step_number=2, step_total=2, step_label="Units and conversions",
        breadcrumb=_crumbs(None, "Add an item"),
        notices=[
            "A pack size is stored as an exact ratio. A size that would split a tablet, or "
            "that cannot be written exactly, is refused rather than rounded."
        ],
    )  # fmt: skip


@requires("catalogue.read", "catalogue.edit")
@require_http_methods(["GET", "POST"])
def item_edit_identity(request: HttpRequest, item_id: UUID) -> HttpResponse:
    item = get_object_or_404(Item, pk=item_id)
    initial = {
        "sku": item.sku,
        "display_name": item.display_name,
        "strength_text": item.strength_text,
        "dosage_form": item.dosage_form,
    }
    form = ItemIdentityForm(request.POST or initial)
    if item.units_frozen_at:
        freeze(form, ("sku", "strength_text", "dosage_form"))  # P-10
    if request.method == "POST" and form.is_valid():
        try:
            services.update_item_identity(
                _authority(request), item, expected_version=_version(request),
                **form.cleaned_data,
            )  # fmt: skip
        except ClinicError as error:
            form.add_clinic_error(error)
        else:
            return redirect(f"/stock/items/{item.pk}/edit/units/")
    return _form_page(
        request,
        form,
        heading=f"Edit {item.display_name}",
        context_text="Step 1 of 2: identity."
        + (" Code, strength and form are fixed (item in use)." if item.units_frozen_at else ""),
        submit_label="Next: units",
        cancel_url=f"/stock/items/{item.pk}/",
        step_number=1, step_total=2, step_label="Identity",
        hidden_version=_loaded_version(request, item),
        breadcrumb=_crumbs(item, "Edit"),
        notices=_ambiguity_notices(services.find_similar(item.display_name, exclude=item)),
    )  # fmt: skip


@requires("catalogue.read", "catalogue.edit")
@require_http_methods(["GET", "POST"])
def item_edit_units(request: HttpRequest, item_id: UUID) -> HttpResponse:
    item = get_object_or_404(Item, pk=item_id)
    form = ItemUnitsEditForm(
        request.POST or {"base_unit": item.base_unit, "quantum": f"{item.quantum.normalize():f}"}
    )
    if item.units_frozen_at:
        freeze(form, ("base_unit", "quantum"))  # P-10
    if request.method == "POST" and form.is_valid():
        try:
            services.update_item_units(
                _authority(request), item, expected_version=_version(request),
                **form.cleaned_data,
            )  # fmt: skip
        except ClinicError as error:
            form.add_clinic_error(error)
        else:
            return redirect(f"/stock/items/{item.pk}/")
    return _form_page(
        request,
        form,
        heading=f"Edit {item.display_name}",
        context_text="Step 2 of 2: stock unit. Pack sizes are added as new versions.",
        submit_label="Save item",
        cancel_url=f"/stock/items/{item.pk}/",
        step_number=2, step_total=2, step_label="Units and conversions",
        hidden_version=_loaded_version(request, item),
        breadcrumb=_crumbs(item, "Edit units"),
        notices=["The stock unit and smallest step are fixed once the item is in use."]
        if item.units_frozen_at else [],
        links=[{"url": f"/stock/items/{item.pk}/packs/new/", "label": "Add a pack size"}],
    )  # fmt: skip


@requires("catalogue.read", "catalogue.edit")
@require_http_methods(["GET", "POST"])
def item_details(request: HttpRequest, item_id: UUID) -> HttpResponse:
    item = get_object_or_404(Item, pk=item_id)
    form = ItemDetailsForm(
        request.POST
        or {
            "generic_name": item.generic_name,
            "manufacturer": item.manufacturer,
            "category": item.category,
        }
    )
    if request.method == "POST" and form.is_valid():
        try:
            services.update_item_details(
                _authority(request), item, expected_version=_version(request),
                **form.cleaned_data,
            )  # fmt: skip
        except ClinicError as error:
            form.add_clinic_error(error)
        else:
            return redirect(f"/stock/items/{item.pk}/")
    return _form_page(
        request,
        form,
        heading=f"Details for {item.display_name}",
        context_text="Optional descriptive details.",
        submit_label="Save details",
        cancel_url=f"/stock/items/{item.pk}/",
        step_number=1, step_total=1, step_label="Details",
        hidden_version=_loaded_version(request, item),
        breadcrumb=_crumbs(item, "Details"),
    )  # fmt: skip


@requires("catalogue.read", "catalogue.edit")
@require_http_methods(["GET", "POST"])
def pack_new(request: HttpRequest, item_id: UUID) -> HttpResponse:
    item = get_object_or_404(Item, pk=item_id)
    # Unbound on GET, with the date as an initial value: the form must not open showing errors
    # before anything is typed (P-11).
    form = PackForm(
        request.POST or None, initial={"effective_from": clock.local_date().isoformat()}
    )
    if item.quantum != 1:  # the help must not say "whole number" when a part of a unit is valid
        smallest = item.quantum.normalize()
        field = form.fields["units_per_pack"]
        field.help_text = f"A multiple of the smallest step ({smallest:f}), for example 10."
    if request.method == "POST" and form.is_valid():
        try:
            services.add_pack_version(_authority(request), item, **form.cleaned_data)
        except ClinicError as error:
            _pack_error(form, error, whole=item.quantum == 1)
        else:
            return redirect(f"/stock/items/{item.pk}/")
    return _form_page(
        request,
        form,
        heading=f"Pack size for {item.display_name}",
        context_text=(
            f"Stock unit: {item.base_unit}. A change makes a new version; "
            "used versions never change."
        ),
        submit_label="Save pack size",
        cancel_url=f"/stock/items/{item.pk}/",
        step_number=1, step_total=1, step_label="Pack",
        breadcrumb=_crumbs(item, "Pack size"),
    )  # fmt: skip


@requires("catalogue.read", "catalogue.edit")
@require_http_methods(["GET", "POST"])
def batch_new(request: HttpRequest, item_id: UUID) -> HttpResponse:
    item = get_object_or_404(Item, pk=item_id)
    form = BatchForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        precision, expiry = form.cleaned_data["expiry"]
        try:
            inventory.register_batch(
                _authority(request), item, lot=form.cleaned_data["lot"],
                expiry_date=expiry, expiry_precision=precision,
            )  # fmt: skip
        except ClinicError as error:
            form.add_clinic_error(error)
        else:
            return redirect(f"/stock/items/{item.pk}/")
    return _form_page(
        request,
        form,
        heading=f"Add a batch of {item.display_name}",
        context_text="A batch with no lot or no expiry is held until verified.",
        submit_label="Add batch",
        cancel_url=f"/stock/items/{item.pk}/",
        step_number=1, step_total=1, step_label="Batch",
        breadcrumb=_crumbs(item, "Add batch"),
        notices=["Only a month printed? Enter YYYY-MM. No day is guessed."],
    )  # fmt: skip


# --- export -----------------------------------------------------------------------------------

_FORMULA_STARTS: Final = ("=", "+", "-", "@", "\t", "\r")


def neutralize_cell(value: object) -> str:
    """Spreadsheet formulas are not exported: a cell that would start one is made literal."""
    text = str(value)
    return "'" + text if text.startswith(_FORMULA_STARTS) else text


@requires("catalogue.read", "stock.read", "data.export")
def batch_export(request: HttpRequest) -> HttpResponse:
    authority = _authority(request)
    today = clock.local_date()
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(
        ["item_code", "item", "strength", "form", "stock_unit", "lot", "expiry", "expiry_precision",
         "provenance", "usable_today", "reason"]
    )  # fmt: skip
    rows = 0
    for batch in Batch.objects.select_related("item").order_by("item__name_key", "item_id", "id"):
        eligibility = inventory.batch_eligibility(batch, today)
        writer.writerow(
            neutralize_cell(cell)
            for cell in (
                batch.item.sku, batch.item.display_name, batch.item.strength_text,
                batch.item.dosage_form, batch.item.base_unit, batch.lot,
                inventory.expiry_text(batch), batch.expiry_precision, batch.provenance_status,
                "yes" if eligibility.usable else "no", eligibility.reason,
            )
        )  # fmt: skip
        rows += 1
    body = out.getvalue()
    identity.record_event(
        "export.batches",
        actor=authority.user,
        detail={
            "rows": rows,
            "cutoff": authority.at.isoformat(),
            "filters": {},
            "sha256": hashlib.sha256(body.encode()).hexdigest(),
        },
        at=authority.at,
    )
    response = HttpResponse(body, content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="batches-{today.isoformat()}.csv"'
    return response
