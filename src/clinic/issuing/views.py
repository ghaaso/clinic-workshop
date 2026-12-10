"""Issuing screens (S04): UI-14 to UI-20 and the PROPOSED issue result, acknowledgment, history
and abandon screens.

Every screen is one ``issuing/screen.html`` page in the four-region budget, registered in
``clinic.ui.screens.SCREENS``; ``_page`` refuses to render regions other than the registered
ones. Routes are guarded by the capabilities the forest names for each glossary row, and the
services check the same capabilities again. Nothing here posts money.

Recovery: each issue draft carries one posting key for its whole life, so a resubmitted step 2
(the network dropped, the person pressed again) replays the first outcome instead of issuing
twice, and step 2 always links Operation status (UI-62) for that key. The acknowledgment is a
read of the posted issue, rendered after the commit; printing it, failing to print it, or
opening it again never posts anything.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any, Final

from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.http import require_http_methods, require_safe

from clinic.catalogue.models import Item, UnitConversion
from clinic.catalogue.services import current_conversions
from clinic.identity.models import Delegation, User
from clinic.identity.permissions import Authority, error_response, requires
from clinic.inventory.models import Batch, StockBalance, StockMovement
from clinic.inventory.services import batch_eligibility, pharmacy_location
from clinic.issuing import forms, issues, pending, references
from clinic.issuing.models import (
    BILL_SOURCES,
    BILL_TYPES,
    MODES,
    PURPOSES,
    BillEntryDraft,
    IssueDraft,
)
from clinic.operations.kernel import CommandContext
from clinic.operations.models import PostedDocument
from clinic.operations.visibility import can_view, visible_classifications
from clinic.shared import clock
from clinic.shared.errors import ClinicError, ErrorCode
from clinic.ui import forest
from clinic.ui.access import requires_any
from clinic.ui.responses import request_id
from clinic.ui.screens import BY_KEY
from clinic.ui.wording import no_access

ISSUE: Final = {"label": "Issue", "url": "/issue/"}
BILLS: Final = {"label": "Bills", "url": "/bills/"}
PENDING: Final = {"label": "Pending references", "url": "/issue/pending/"}
HISTORY: Final = {"label": "Issue history", "url": "/issue/history/"}
NOT_VISIBLE: Final = "You cannot perform or view this."
MODE_TEXT: Final = dict(MODES)
PURPOSE_TEXT: Final = dict(PURPOSES)
SOURCE_TEXT: Final = dict(BILL_SOURCES)
TYPE_TEXT: Final = dict(BILL_TYPES)
HISTORY_DAYS: Final = 30
BILL_DAYS: Final = 7
COVER_SOON: Final = timedelta(days=3)  # as on "Your cover" (clinic.ui.views.SOON)
ISSUE_CAPABILITIES: Final = ("issue.create", "issue.post")
COVER_TEXT: Final = {"issue.create": "starting issues", "issue.post": "posting issues"}
NO_MONEY: Final = (
    "An issue moves stock only: it records no sale, no cash and no amount a patient owes."
)
NOT_PROOF: Final = (
    "A bill reference is a link to a bill, not proof of stock entry or of cash received."
)
MISSING_MEDICINE: Final = (
    "A missing-medicine bill is a reference for a discrepancy case. It does not show where the "
    "stock went, who pays, or that cash was received, and it is never linked to an issue."
)


# --- helpers ----------------------------------------------------------------------------------


def _authority(request: HttpRequest) -> Authority:
    return request.authority  # type: ignore[attr-defined, no-any-return]


def _ctx(request: HttpRequest) -> CommandContext:
    return CommandContext(_authority(request), request_id=request_id(request))


# Built addresses of glossary screens, and the S04 addresses outside the glossary with the
# capability alternatives that open them.
_ROUTE_NODES: Final = {url: node for node, url in forest.BUILT_ROUTES.items()}
_ROUTE_NEEDS: Final[dict[str, tuple[tuple[str, ...], ...]]] = {
    "/issue/history/": (("issue.create",), ("audit.read",)),
}


def _opens(authority: Authority, url: str) -> bool:
    """Whether the viewer may open ``url``: a glossary screen must be in their own tree."""
    path = url.split("?", 1)[0]
    if path in _ROUTE_NODES:
        return _ROUTE_NODES[path] in forest.visible_for(authority.capabilities)
    needs = _ROUTE_NEEDS.get(path)
    return needs is None or any(authority.has(*alternative) for alternative in needs)


def _climbable(authority: Authority, crumbs: list[dict[str, str]]) -> list[dict[str, str]]:
    """Breadcrumbs climb only through screens the viewer may open (UI track rule; S04 gate,
    G04-05): from the current page up, the first crumb they cannot open ends the trail."""
    kept = crumbs[-1:]
    for crumb in reversed(crumbs[:-1]):
        if "url" in crumb and not _opens(authority, crumb["url"]):
            break
        kept.insert(0, crumb)
    return kept


def _page(
    request: HttpRequest, screen: str, heading: str, crumbs: list[dict[str, str]], **context: Any
) -> HttpResponse:
    drawn = tuple(slot for slot in ("R1", "R2", "R3", "R4") if context.get(slot.lower()))
    if drawn != BY_KEY[screen].regions:
        raise RuntimeError(f"{screen} would draw {drawn}, registered {BY_KEY[screen].regions}.")
    authority = _authority(request)
    crumbs = _climbable(authority, crumbs)
    # Whether the form already has the one filled button, so a small form beside it is outlined.
    buttons = context.get("buttons") or []
    context["form_primary"] = bool(context.get("form")) and (
        not buttons or any(not b.get("secondary") and not b.get("reason") for b in buttons)
    )
    if crumbs and "url" in crumbs[-1]:
        crumbs = [*crumbs[:-1], {"label": crumbs[-1]["label"]}]
    for slot, key in (("r4", "links"), ("r2", "actions")):
        region = context.get(slot)
        if isinstance(region, dict) and key in region:
            # A link or action only to a screen the viewer may open (G04-05).
            region[key] = [
                entry for entry in region[key] if "url" not in entry
                or _opens(authority, entry["url"])
            ]  # fmt: skip
    table = context.get("r3")
    if isinstance(table, dict):
        # A table cell links only to a screen the viewer may open; the text stays (round 2, Y1).
        # Links to one record are decided per row by the view (``_may_open_issue``).
        for row in table.get("rows", []):
            for cell in row:
                if cell.get("url") and not _opens(authority, cell["url"]):
                    cell["url"] = ""
    return render(
        request, "issuing/screen.html", {"heading": heading, "breadcrumb": crumbs, **context}
    )


def _cell(label: str, text: object, url: str = "") -> dict[str, str]:
    return {"label": label, "text": str(text), "url": url}


def show(quantity: Decimal, unit: str) -> str:
    """A quantity as people read it: no trailing zeros, the unit after it."""
    text = f"{quantity:f}"
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return f"{text} {unit}"


def _when(moment: datetime | None) -> str:
    return "" if moment is None else f"{timezone.localtime(moment):%Y-%m-%d %H:%M}"


def _forbidden(request: HttpRequest) -> HttpResponse:
    return error_response(request, ClinicError(ErrorCode.FORBIDDEN, NOT_VISIBLE))


def _fail(request: HttpRequest, form: Any, error: ClinicError) -> HttpResponse | None:
    """FORBIDDEN answers with the error page (no hint of the record); the rest go on the form."""
    if error.code is ErrorCode.FORBIDDEN:
        return error_response(request, error)
    form.add_clinic_error(error)
    return None


def _entered(row: Any) -> str:
    """A draft or line quantity in the unit it was entered in."""
    return show(
        row.entered_quantity, row.conversion.unit_label if row.conversion else row.item.base_unit
    )


def _posted(draft: IssueDraft) -> PostedDocument:
    if draft.posted_document is None:
        raise ClinicError(ErrorCode.FORBIDDEN, NOT_VISIBLE)
    return draft.posted_document


def _me(request: HttpRequest) -> User | None:
    return _authority(request).user


def _item_pack_choices() -> list[tuple[str, str]]:
    today = clock.local_date()
    choices: list[tuple[str, str]] = []
    for item in Item.objects.filter(is_active=True).order_by("name_key"):
        choices.append((f"{item.pk}:", f"{item} — {item.base_unit}"))
        for pack in current_conversions(item, today):
            per = show(Decimal(pack.numerator) / Decimal(pack.denominator), item.base_unit)
            choices.append((f"{item.pk}:{pack.pk}", f"{item} — {pack.unit_label} of {per}"))
    return choices


def _item_pack(value: str) -> tuple[Item, UnitConversion | None]:
    item_id, _, pack_id = value.partition(":")
    item = Item.objects.filter(pk=item_id, is_active=True).first()
    if item is None:
        raise ClinicError(ErrorCode.INVALID_VALUE, "Choose an item.")
    pack = UnitConversion.objects.filter(pk=pack_id, item=item).first() if pack_id else None
    if pack_id and pack is None:
        raise ClinicError(ErrorCode.INVALID_VALUE, "Choose a unit of that item.")
    return item, pack


def _batch_choices(item: Item | None) -> list[tuple[str, str]]:
    """The suggestion first, then every batch with stock at the pharmacy (an unusable one is
    shown with its reason, and refused if chosen)."""
    choices = [("", "The suggestion (FEFO)")]
    location = pharmacy_location()
    if location is None:
        return choices
    rows = StockBalance.objects.filter(location=location, quantity__gt=0).select_related(
        "batch", "batch__item"
    )
    if item is not None:
        rows = rows.filter(batch__item=item)
    today = clock.local_date()
    entries = []
    for row in rows:
        batch = row.batch
        eligibility = batch_eligibility(batch, on=today)
        state = "usable" if eligibility.usable else f"not usable: {eligibility.reason}"
        expiry = batch.expiry_date.isoformat() if batch.expiry_date else "no expiry"
        held = show(row.quantity, batch.item.base_unit)
        label = f"{batch.lot or '(no lot)'}, expires {expiry}, {held} ({state})"
        if item is None:
            label = f"{batch.item}: {label}"
        entries.append((issues.fefo_key(batch), str(batch.pk), label))
    entries.sort()
    return choices + [(value, label) for _, value, label in entries]


def _batch(value: str, item: Item) -> Batch | None:
    if not value:
        return None
    batch = Batch.objects.filter(pk=value, item=item).first()
    if batch is None:
        raise ClinicError(
            ErrorCode.INVALID_VALUE,
            "That batch belongs to another item.",
            field_errors={"batch": ["Choose a batch of this item."]},
        )
    return batch


def _mode_fact(item: Item | None) -> list[str]:
    """The bill mode an issue of the medicine posts under: its current period's, else its own,
    else the clinic default (G05-23, D04-32)."""
    if item is None:
        return ["Bill mode (clinic default)", MODE_TEXT[issues.current_mode()]]
    label, mode = issues.posting_mode_label(item)
    return [label, MODE_TEXT[mode]]


def _stock_facts(item: Item | None) -> list[list[str]]:
    location = pharmacy_location()
    facts = [
        ["Location", location.name if location else "No pharmacy location configured"],
        _mode_fact(item),
    ]
    if item is None or location is None:
        return facts
    stock = issues.item_stock(item, location, clock.local_date())
    suggestion = issues.fefo_suggestion(stock)
    facts += [
        ["Item", f"{item} ({item.sku})"],
        ["On-hand, all holdings", show(issues.on_hand(item), item.base_unit)],
        ["Available to issue", show(issues.available(stock), item.base_unit)],
        ["Suggested batch (FEFO)", (suggestion.lot or "(no lot)") if suggestion else "none usable"],
        ["Available evaluated at", _when(clock.now())],
    ]
    return facts


def _own_draft(request: HttpRequest, draft_id: uuid.UUID) -> IssueDraft | None:
    """The person's own issue draft; anyone else's answers like a missing one."""
    me = _me(request)
    draft = (
        IssueDraft.objects.select_related("item", "conversion", "batch", "posted_document")
        .filter(pk=draft_id)
        .first()
    )
    if draft is None or me is None or draft.created_by_id != me.pk:
        return None
    return draft


def _expiring_covers(request: HttpRequest) -> list[dict[str, str]]:
    """The glossary's expiring-cover state: a warning when the cover someone lent this person
    for issuing ends soon (the cover itself is managed on "Your cover")."""
    me, now = _me(request), clock.now()
    if me is None:
        return []
    covers = Delegation.objects.filter(
        delegate=me, capability_id__in=ISSUE_CAPABILITIES, revoked_at__isnull=True,
        starts_at__lte=now, ends_at__gt=now, ends_at__lte=now + COVER_SOON,
    ).select_related("delegator").order_by("ends_at")  # fmt: skip
    return [
        {"kind": "warn", "text": f"Your cover for {COVER_TEXT[cover.capability_id]} "
         f"({cover.capability_id}) from "
         f"{cover.delegator.full_name} ends {_when(cover.ends_at)}."}
        for cover in covers
    ]  # fmt: skip


def _status_link(key: uuid.UUID) -> dict[str, str]:
    return {"label": "Operation status for this posting", "url": f"/operations/{key}/"}


def _version(request: HttpRequest, current: int) -> int:
    return int(request.POST.get("version") or 0) if request.method == "POST" else current


# --- Issue, step 1 (UI-14, the counter landing) -----------------------------------------------


def _open_drafts(request: HttpRequest) -> list[dict[str, str]]:
    me = _me(request)
    if me is None:
        return []
    rows = IssueDraft.objects.filter(status="draft", created_by=me).select_related("item")
    return [
        {
            "label": f"Continue the draft issue of {_entered(row)} {row.item}",
            "url": f"/issue/{row.pk}/reference/",
        }
        for row in rows.order_by("-updated_at")[:5]
    ]


def _step1(request: HttpRequest, draft: IssueDraft | None) -> HttpResponse:
    authority = _authority(request)
    item = draft.item if draft is not None else None
    if item is None and (wanted := request.GET.get("item")):
        item = Item.objects.filter(pk=wanted, is_active=True).first() if _is_uuid(wanted) else None
    if request.method == "POST":
        chosen = request.POST.get("item_pack", "").partition(":")[0]
        if _is_uuid(chosen):
            item = Item.objects.filter(pk=chosen, is_active=True).first() or item
    initial: dict[str, Any] = {}
    if draft is not None:
        initial = {
            "version": draft.version,
            "item_pack": f"{draft.item_id}:{draft.conversion_id or ''}",
            "quantity": show(draft.entered_quantity, "").strip(),
            "batch": str(draft.batch_id or ""),
            "override_reason": draft.override_reason,
        }
    elif item is not None:
        initial = {"item_pack": f"{item.pk}:"}
    form = forms.IssueItemForm(request.POST or None, initial=initial)
    forms.choose(form, "item_pack", _item_pack_choices())
    forms.choose(form, "batch", _batch_choices(item))
    if request.method == "POST" and form.is_valid():
        data = form.cleaned_data
        try:
            chosen_item, pack = _item_pack(data["item_pack"])
            batch = _batch(data["batch"], chosen_item)
            if draft is None:
                draft = issues.start(
                    authority, item=chosen_item, conversion=pack, quantity=data["quantity"],
                    batch=batch, override_reason=data["override_reason"],
                )  # fmt: skip
            else:
                draft = issues.edit_step1(
                    authority, draft.pk, _version(request, draft.version), item=chosen_item,
                    conversion=pack, quantity=data["quantity"], batch=batch,
                    override_reason=data["override_reason"],
                )  # fmt: skip
        except ClinicError as error:
            if (response := _fail(request, form, error)) is not None:
                return response
        else:
            return redirect(f"/issue/{draft.pk}/reference/")
    links = [PENDING, BILLS, HISTORY, {"label": "Stock", "url": "/stock/"}]
    if draft is None:
        links = [*_open_drafts(request), *links]
    return _page(
        request,
        "issue" if draft is None else "issue_edit",
        "Issue" if draft is None else "Issue: change item and quantity",
        [ISSUE] if draft is None else [ISSUE, {"label": "Change step 1"}],
        r1={"label": "Item and stock", "facts": _stock_facts(item)},
        r2={"label": "Issue, step 1 of 2: item and quantity"},
        form=form, step_number=1, step_total=2, step_label="Item and quantity",
        submit_label="Next",
        cancel_url=f"/issue/{draft.pk}/reference/" if draft is not None else "",
        cancel_label="Back to step 2",
        r4={"label": "To check and related", "notices": [*_expiring_covers(request),
            {"kind": "info", "text": "Available counts only usable batches at the pharmacy: "
             "expired, held, unverified and quarantined stock is never issued. On-hand counts "
             "every recorded holding."},
            {"kind": "info", "text": "The suggestion takes the batch that expires first; a "
             "month-only expiry ends the day before that month starts. Another batch needs a "
             "reason and must hold the whole quantity."},
            {"kind": "info", "text": NO_MONEY}], "links": links},
    )  # fmt: skip


def _is_uuid(value: str) -> bool:
    try:
        uuid.UUID(value)
    except ValueError:
        return False
    return True


@requires("issue.create")
@require_http_methods(["GET", "HEAD", "POST"])
def issue_new(request: HttpRequest) -> HttpResponse:
    return _step1(request, None)


@requires("issue.create")
@require_http_methods(["GET", "HEAD", "POST"])
def issue_edit(request: HttpRequest, draft_id: uuid.UUID) -> HttpResponse:
    draft = _own_draft(request, draft_id)
    if draft is None or draft.status == "abandoned":
        return _forbidden(request)
    if draft.status == "posted":
        return redirect(f"/issue/{draft.pk}/posted/")
    return _step1(request, draft)


# --- Issue, step 2: reference (UI-15) ---------------------------------------------------------


@requires("issue.create")
@require_http_methods(["GET", "HEAD", "POST"])
def issue_reference(request: HttpRequest, draft_id: uuid.UUID) -> HttpResponse:
    authority = _authority(request)
    draft = _own_draft(request, draft_id)
    if draft is None or draft.status == "abandoned":
        return _forbidden(request)
    resubmitted = request.method == "POST" and request.POST.get("action") == "post"
    if draft.status == "posted" and not resubmitted:
        return redirect(f"/issue/{draft.pk}/posted/")
    # A Post sent again after the commit still goes to the command under the draft's key: the
    # same details replay the first outcome, other details are IDEMPOTENCY_CONFLICT and are
    # reported as not recorded (below); nothing is ever posted twice.
    full_capture = issues.posting_mode(draft.item) == "full_capture"
    reference = f"{draft.bill_book} / {draft.bill_number}" if draft.bill_number else ""
    form = forms.IssueReferenceForm(
        request.POST or None,
        full_capture=full_capture,
        initial={
            "version": draft.version,
            "kind": forms.kind_of(draft.purpose, draft.pending_reason, draft.bill_number),
            "bill_reference": reference,
            "use_note": draft.purpose_note,
            "occurred_at": _when(draft.occurred_at or clock.now()),
        },
    )
    can_post = authority.has("issue.post")
    if draft.status == "posted" and not (can_post and form.is_valid()):
        # A Post resent after the commit that cannot go to the command (the form no longer
        # validates, or the person no longer holds issue.post) shows the posted issue, never an
        # editable step 2 or a refusal; nothing just sent was recorded (round 2, Y4).
        flag = "?not_recorded=1" if can_post else ""
        return redirect(f"/issue/{draft.pk}/posted/{flag}")
    if request.method == "POST" and form.is_valid():
        data = form.cleaned_data
        purpose, reason = forms.KINDS[data["kind"]]
        fields = {
            "purpose": purpose,
            "purpose_note": data["use_note"] if reason == "non_sale" else "",
            "bill_book": data["bill_book"],
            "bill_number": data["bill_number"],
            "pending_reason": reason,
            "occurred_at": data["occurred_at"],
        }
        action = request.POST.get("action", "save")
        try:
            if action == "post" and can_post:
                issues.post(
                    _ctx(request), key=draft.post_key, draft_id=draft.pk,
                    version=data["version"], **fields,
                )  # fmt: skip
            elif action == "post":
                return _forbidden(request)
            else:
                issues.save_reference(authority, draft.pk, data["version"], **fields)
        except ClinicError as error:
            draft.refresh_from_db(fields=["status"])
            if action == "post" and draft.status == "posted":
                # Posted meanwhile (another tab, a stale version, or other details under the same
                # key): the posted issue, saying that what was just sent was not recorded (an
                # identical resubmission replays without an error; S04 gate, G04-10).
                return redirect(f"/issue/{draft.pk}/posted/?not_recorded=1")
            if (response := _fail(request, form, error)) is not None:
                return response
        else:
            if action == "post":
                return redirect(f"/issue/{draft.pk}/posted/")
            return redirect(f"/issue/{draft.pk}/reference/")
    facts = [
        ["Item", f"{draft.item} ({draft.item.sku})"],
        ["Quantity", f"{_entered(draft)} = {show(draft.quantity_base, draft.item.base_unit)}"],
        ["Batch", (draft.batch.lot or "(no lot)") if draft.batch else "The suggestion at posting"],
        _mode_fact(draft.item),
        ["Draft saved", f"version {draft.version}, {_when(draft.updated_at)}"],
    ]  # fmt: skip
    if draft.override_reason:
        facts.insert(3, ["Reason for that batch", draft.override_reason])
    buttons = [
        {"label": "Post issue", "value": "post"}
        if can_post
        else {
            "label": "Post issue",
            "reason": no_access("posting issues", "issue.post")
            + " Only you can post your draft: save it and ask someone who holds it for cover.",
        },
        {"label": "Save draft", "value": "save", "secondary": can_post},
    ]
    notices = [
        *_expiring_covers(request),
        {"kind": "info", "text": "If the connection drops after you press Post, open Operation "
         "status below or press Post again: the issue is posted once."},
        {"kind": "info", "text": NOT_PROOF},
        {"kind": "info", "text": NO_MONEY},
    ]  # fmt: skip
    if not full_capture:
        later = "Count-derived mode: bills are entered from the bill book later, so choose why "
        notices.insert(1, {"kind": "info", "text": later + "the reference is pending."})
    return _page(
        request, "issue_reference", "Issue: reference",
        [ISSUE, {"label": "Step 2: reference"}],
        r1={"label": "Step 1 summary", "facts": facts},
        r2={"label": "Issue, step 2 of 2: reference"},
        form=form, step_number=2, step_total=2, step_label="Reference", buttons=buttons,
        cancel_url=f"/issue/{draft.pk}/", cancel_label="Back to step 1",
        r4={"label": "To check and related", "notices": notices, "links": [
            _status_link(draft.post_key), PENDING, BILLS,
            {"label": "Abandon this draft", "url": f"/issue/{draft.pk}/abandon/"}]},
    )  # fmt: skip


@requires("issue.create")
@require_http_methods(["GET", "HEAD", "POST"])
def issue_abandon(request: HttpRequest, draft_id: uuid.UUID) -> HttpResponse:
    draft = _own_draft(request, draft_id)
    if draft is None or draft.status != "draft":
        return _forbidden(request)
    form = forms.AbandonForm(request.POST or None, initial={"version": draft.version})
    if request.method == "POST" and form.is_valid():
        try:
            issues.abandon(
                _authority(request), draft.pk, form.cleaned_data["version"],
                reason=form.cleaned_data["reason"],
            )  # fmt: skip
        except ClinicError as error:
            if (response := _fail(request, form, error)) is not None:
                return response
        else:
            return redirect("/issue/")
    return _page(
        request, "issue_abandon", "Abandon issue draft", [ISSUE, {"label": "Abandon"}],
        r1={"label": "Draft", "facts": [["Item", str(draft.item)], ["Quantity", _entered(draft)]]},
        r2={"label": "Abandon", "text": "Nothing was issued; the draft is kept, marked abandoned."},
        form=form, submit_label="Abandon draft", cancel_url=f"/issue/{draft.pk}/reference/",
    )  # fmt: skip


# --- the posted issue: result, acknowledgment, history (PROPOSED) -----------------------------


def _own(authority: Authority, draft: IssueDraft) -> bool:
    return authority.user is not None and draft.created_by_id == authority.user.pk


def _may_see_issue(authority: Authority, draft: IssueDraft) -> bool:
    """A posted issue: its creator (the only person who can post it) always sees it; anyone
    else as S02's visibility rule says for its document (``audit.read`` for stock documents;
    S04 gate, G04-06, superseding D04-17's ``stock.read``)."""
    document = draft.posted_document
    return _own(authority, draft) or (document is not None and can_view(authority, document))


def _may_open_issue(authority: Authority, draft: IssueDraft) -> bool:
    """Whether the viewer's link to the posted issue's page would open (its route guard and
    ``_may_see_issue``; S04 gate round 2, Y1)."""
    route = authority.has("issue.create") or authority.has("audit.read")
    return route and _may_see_issue(authority, draft)


def _posted_view(request: HttpRequest, draft_id: uuid.UUID) -> IssueDraft | None:
    draft = (
        IssueDraft.objects.select_related("item", "posted_document", "created_by")
        .filter(pk=draft_id, status="posted")
        .first()
    )
    return draft if draft is not None and _may_see_issue(_authority(request), draft) else None


def _issue_lines(document: PostedDocument) -> list[StockMovement]:
    return list(
        StockMovement.objects.filter(document=document)
        .select_related("batch", "item")
        .order_by("line_no")
    )


def _reference_state(draft: IssueDraft) -> str:
    linked = references.alive_links().filter(issue=draft).select_related("bill_line__bill")
    bills = sorted({f"{k.bill_line.bill.book} {k.bill_line.bill.number}" for k in linked})
    if bills:
        return "Linked to bill " + ", ".join(bills)
    if draft.purpose in ("clinic_use", "other_approved"):
        return f"Non-sale use: {draft.purpose_note}"
    return f"Pending: {draft.get_pending_reason_display()}"


def _issue_facts(draft: IssueDraft) -> list[list[str]]:
    document = _posted(draft)
    reversal = PostedDocument.objects.filter(reversal_of=document).first()
    return [
        ["Issue", document.number],
        ["Status", f"Reversed by {reversal.number}" if reversal else "Posted"],
        ["Item", f"{draft.item} ({draft.item.sku})"],
        ["Quantity issued", show(draft.quantity_base, draft.item.base_unit)],
        ["Purpose", PURPOSE_TEXT.get(draft.purpose, draft.purpose)],
        ["Reference", _reference_state(draft)],
        ["Happened", _when(document.occurred_at)],
        ["Posted", f"{_when(document.posted_at)} by {draft.created_by.full_name}"],
        ["Money effect", "None (stock only)"],
    ]


def _movement_table(document: PostedDocument, unit: str) -> dict[str, Any]:
    rows = [
        [
            _cell("Line", line.line_no),
            _cell("Batch", line.batch.lot or "(no lot)"),
            _cell("Expiry", line.batch.expiry_date or "none"),
            _cell("Quantity", show(-line.delta, unit)),
            _cell("Chosen by", "Override" if line.reason == "override" else "FEFO"),
        ]
        for line in _issue_lines(document)
    ]
    return {
        "label": "Batches issued",
        "columns": ["Line", "Batch", "Expiry", "Quantity", "Chosen by"],
        "rows": rows,
        "empty_text": "No stock lines.",
    }


@requires_any(("issue.create",), ("audit.read",))
@require_safe
def issue_posted(request: HttpRequest, draft_id: uuid.UUID) -> HttpResponse:
    draft = _posted_view(request, draft_id)
    if draft is None or draft.posted_document is None:
        return _forbidden(request)
    document = draft.posted_document
    authority = _authority(request)
    # Operation status answers only for the key's own actor (UI-62), so only the poster gets
    # the link (round 2, Y5).
    links = [*([_status_link(draft.post_key)] if _own(authority, draft) else []), HISTORY, PENDING]
    if can_view(authority, document):
        links.insert(
            0,
            {"label": f"Document {document.number} in History", "url": f"/history/{document.pk}/"},
        )
    return _page(
        request, "issue_result", f"Issue {document.number} posted",
        [ISSUE, {"label": document.number}],
        r1={"label": "Posting result", "facts": _issue_facts(draft)},
        r2={"label": "Next", "actions": [
            {"label": "Print acknowledgment", "url": f"/issue/{draft.pk}/acknowledgment/"},
            {"label": "New issue", "url": "/issue/", "secondary": True}]},
        r4={"label": "To check and related", "notices": [
            *([{"kind": "warn", "text": f"{document.number} was already posted with the "
                "details shown here. What you just sent was not recorded; if the bill or reason "
                "differs, reverse this issue from History and post it again."}]
              if request.GET.get("not_recorded") else []),
            {"kind": "ok", "text": f"{document.number} is posted. Pressing Post again, reloading "
             "or printing does not post it again."},
            {"kind": "info", "text": NO_MONEY}], "links": links},
    )  # fmt: skip


@requires_any(("issue.create",), ("audit.read",))
@require_safe
def issue_acknowledgment(request: HttpRequest, draft_id: uuid.UUID) -> HttpResponse:
    """A printable read of a posted issue. It exists only after the commit and writes nothing,
    so a printer failure, a cancelled print or a second print leaves the issue as it is."""
    draft = _posted_view(request, draft_id)
    if draft is None or draft.posted_document is None:
        return _forbidden(request)
    document = draft.posted_document
    return _page(
        request, "issue_acknowledgment", f"Acknowledgment for {document.number}",
        [ISSUE, {"label": document.number, "url": f"/issue/{draft.pk}/posted/"},
         {"label": "Acknowledgment"}],
        r1={"label": "Issue acknowledgment", "facts": _issue_facts(draft)},
        r3=_movement_table(document, draft.item.base_unit),
        r4={"label": "About this page", "notices": [
            {"kind": "info", "text": "Use the browser's print command. This page is a copy of a "
             "posted issue; printing it, or failing to print it, changes nothing."},
            {"kind": "info", "text": "An issue has no patient field; a non-sale use note is "
             "printed as it was written."}]},
    )  # fmt: skip


@requires_any(("issue.create",), ("audit.read",))
@require_safe
def issue_history(request: HttpRequest) -> HttpResponse:
    """The issues posted in the window: everyone's for a viewer S02 lets see stock documents
    (``audit.read``), otherwise only the viewer's own (S04 gate, G04-06; D02-19)."""
    authority = _authority(request)
    since = clock.now() - timedelta(days=HISTORY_DAYS)
    everyone = "stock" in visible_classifications(authority)
    posted = IssueDraft.objects.filter(status="posted", posted_document__posted_at__gte=since)
    if not everyone:
        posted = posted.filter(created_by_id=authority.user.pk if authority.user else None)
    posted = posted.select_related("item", "posted_document").order_by(
        "-posted_document__posted_at"
    )[:200]
    rows = []
    for draft in posted:
        document = _posted(draft)
        reversal = PostedDocument.objects.filter(reversal_of=document).first()
        status = _cell("Status", "Posted")
        if reversal is not None:
            url = f"/history/{reversal.pk}/" if can_view(authority, reversal) else ""
            status = _cell("Status", f"Reversed by {reversal.number}", url)
        rows.append([
            _cell("Issue", document.number,
                  f"/issue/{draft.pk}/posted/" if _may_open_issue(authority, draft) else ""),
            _cell("Posted", _when(document.posted_at)),
            _cell("Item", draft.item),
            _cell("Quantity", show(draft.quantity_base, draft.item.base_unit)),
            _cell("Reference", _reference_state(draft)),
            status,
        ])  # fmt: skip
    return _page(
        request, "issue_history", "Issue history", [ISSUE, {"label": "Issue history"}],
        r1={"label": "Window", "facts": [["Issues posted since", _when(since)],
                                         ["Whose", "Everyone's" if everyone else "Your own"],
                                         ["Shown", str(len(rows))]]},
        r3={"label": "Issues", "columns": ["Issue", "Posted", "Item", "Quantity", "Reference",
                                           "Status"],
            "rows": rows, "filters": [f"last {HISTORY_DAYS} days"],
            "empty_text": "No issue was posted in this window."},
        r4={"label": "Related", "notices": [
            {"kind": "info", "text": "A reversal is a new document that puts the stock back; the "
             "original issue stays in the list with its reversal beside it. Reversing is done "
             "from History by someone whose access includes reversing stock documents "
             "(stock.reverse)."},
            {"kind": "info", "text": NO_MONEY}], "links": [ISSUE, PENDING]},
    )  # fmt: skip


# --- Pending references, end of day (UI-16) ---------------------------------------------------


def _age(since: datetime) -> str:
    seconds = max(0, int((clock.now() - since).total_seconds()))
    if seconds >= 86400:
        days = seconds // 86400
        return f"{days} day{'s' if days != 1 else ''}"
    return f"{seconds // 3600} h"


def _day(request: HttpRequest) -> date:
    wanted = request.GET.get("day", "")
    today = clock.local_date()
    try:
        day = date.fromisoformat(wanted) if wanted else today
    except ValueError:
        return today
    return min(day, today)  # no list for a day that has not come (S04 gate, G04-13)


@requires_any(("issue.create",), ("reference.record",))
@require_http_methods(["GET", "HEAD", "POST"])
def pending_view(request: HttpRequest) -> HttpResponse:
    authority = _authority(request)
    day = _day(request)
    view = pending.day_view(day)
    me = authority.user
    if authority.has("reference.record"):
        people = pending.eligible_owners(authority.at)
    else:
        people = [me] if me is not None else []
    form = forms.OwnerForm(
        request.POST or None,
        initial={"version": view.owner.version if view.owner else 0,
                 "owner": str(view.owner.owner_id if view.owner else (me.pk if me else ""))},
    )  # fmt: skip
    forms.choose(form, "owner", [(str(p.pk), p.full_name or p.username) for p in people])
    if request.method == "POST" and form.is_valid():
        owner = User.objects.filter(pk=form.cleaned_data["owner"]).first()
        try:
            if owner is None:
                raise ClinicError(ErrorCode.INVALID_VALUE, "Choose a person.")
            pending.assign_owner(
                authority, day, owner, expected_version=form.cleaned_data["version"]
            )
        except ClinicError as error:
            if (response := _fail(request, form, error)) is not None:
                return response
        else:
            return redirect(f"/issue/pending/?day={day.isoformat()}")
    can_bill = authority.has("reference.record")
    rows = []
    for row in view.rows:
        document = _posted(row)
        # The list is shared by everyone who works it (D04-30): number, item, quantity, reason
        # and age for every pending issue; the use note and the link to the issue only for a
        # viewer who may open that issue (round 2, Y1).
        opens = _may_open_issue(authority, row)
        reason = pending.REASON_TEXT.get(row.pending_reason, row.pending_reason)
        if row.pending_reason == "non_sale" and opens:
            reason = f"{reason}: {row.purpose_note}"
        action = _cell("Next", "No bill expected" if row.pending_reason == "non_sale" else
                       "Bill entered from the bill book later")  # fmt: skip
        # The issue's own posted mode decides whether a bill is entered for it, and a
        # count-derived issue before the medicine's first count takes one too (G05-23, PQ-02).
        if can_bill and row.pending_reason != "non_sale" and references.bill_expected_for(row):
            # The link names the issue that gets the reference (P-16).
            action = _cell(
                "Next", f"Enter the bill for {document.number}", f"/bills/new/?for_issue={row.pk}"
            )
        rows.append([
            _cell("Issue", document.number, f"/issue/{row.pk}/posted/" if opens else ""),
            _cell("Item", row.item),
            _cell("Quantity", show(row.quantity_base, row.item.base_unit)),
            _cell("Pending reason", reason),
            _cell("Age", _age(document.posted_at)),
            action,
        ])  # fmt: skip
    owner_text = view.owner.owner.full_name if view.owner else "No one has taken this list"
    facts = [[label, f"{count} issue{'s' if count != 1 else ''}"] for label, count in view.counts]
    if view.oldest is not None and view.oldest.posted_document is not None:
        facts.append(["Oldest pending", _age(view.oldest.posted_document.posted_at)])
    return _page(
        request, "pending_references", "Pending references",
        [ISSUE, {"label": "Pending references"}],
        r1={"label": "Date and owner", "facts": [["Business date", day.isoformat()],
                                                 ["Owner", owner_text],
                                                 ["Bill mode (clinic default)",
                                                  MODE_TEXT[issues.current_mode()]]]},
        r2={"label": "Owner of this list", "text": "One named person sees the list is worked "
            "through; taking or handing it over is recorded."},
        form=form, submit_label="Save owner",
        r3={"label": "Issues with a pending reason", "columns": ["Issue", "Item", "Quantity",
                                                              "Pending reason", "Age", "Next"],
            "rows": rows, "filters": [f"posted up to the end of {day.isoformat()}"],
            "empty_text": "No issue is pending a reference."},
        r4={"label": "Reason counts and age", "notices": [
            {"kind": "info", "text": "An issue leaves this list only when a bill is linked to it. "
             "An unknown reference stays here with its reason; nothing is guessed."},
            {"kind": "info", "text": NOT_PROOF}], "facts": facts,
            "links": [BILLS, ISSUE] if can_bill else [ISSUE]},
    )  # fmt: skip


# --- Bills (UI-17) ----------------------------------------------------------------------------


def _bill_window(request: HttpRequest) -> tuple[date, date]:
    today = clock.local_date()
    try:
        start = date.fromisoformat(request.GET.get("from", ""))
    except ValueError:
        start = today - timedelta(days=BILL_DAYS - 1)
    try:
        end = date.fromisoformat(request.GET.get("to", ""))
    except ValueError:
        end = today
    return (start, end) if start <= end else (end, start)


@requires("reference.record")
@require_safe
def bills(request: HttpRequest) -> HttpResponse:
    start, end = _bill_window(request)
    rows = []
    for bill in references.bills_in(start, end).prefetch_related("lines"):
        rows.append([
            _cell("Book", bill.book),
            _cell("Number", bill.number),
            _cell("Page", bill.page or "—"),
            _cell("Date", bill.bill_date),
            _cell("Type", TYPE_TEXT[bill.bill_type]),
            _cell("Lines", len(bill.lines.all())),
            _cell("Entered", "At the issue" if bill.captured_at_issue else "From the bill book"),
        ])  # fmt: skip
    me = _me(request)
    drafts = BillEntryDraft.objects.filter(status="draft", created_by=me).order_by("-updated_at")
    links = [
        {"label": f"Continue the bill entry {d.book} {d.number}", "url": f"/bills/{d.pk}/3/"}
        for d in drafts[:5]
    ]
    unlinked = references.unlinked_period_lines().count()
    return _page(
        request, "bills", "Bills", [BILLS],
        r1={"label": "Date window", "facts": [["Window", f"{start} to {end}"],
                                              ["Bill mode (clinic default)",
                                               MODE_TEXT[issues.current_mode()]]]},
        r2={"label": "Start an entry", "actions": [{"label": "New bill-book entry",
                                                    "url": "/bills/new/"}]},
        r3={"label": "Bill references", "columns": ["Book", "Number", "Page", "Date", "Type",
                                                    "Lines", "Entered"],
            "rows": rows, "filters": [f"{start} to {end}"],
            "empty_text": "No bill is recorded in this window."},
        r4={"label": "To check and related", "notices": [
            {"kind": "info", "text": f"{unlinked} ordinary bill line"
             f"{'s are' if unlinked != 1 else ' is'} not fully linked to issues; period assignment "
             "is done in reconciliation."},
            {"kind": "info", "text": MISSING_MEDICINE},
            {"kind": "info", "text": NOT_PROOF}], "links": [*links, PENDING]},
    )  # fmt: skip


# --- Bill-book entry, steps 1 to 3 (UI-18 to UI-20) -------------------------------------------


def _own_entry(request: HttpRequest, draft_id: uuid.UUID) -> BillEntryDraft | None:
    me = _me(request)
    draft = BillEntryDraft.objects.select_related("for_issue").filter(pk=draft_id).first()
    if draft is None or me is None or draft.created_by_id != me.pk or draft.status == "abandoned":
        return None
    return draft


def _entry_facts(draft: BillEntryDraft) -> list[list[str]]:
    facts = [
        ["Source", SOURCE_TEXT[draft.source_type]],
        ["Book", draft.book],
        ["Page", draft.page or "—"],
        ["Number", draft.number],
    ]
    if draft.bill_date is not None:
        facts.append(["Date", draft.bill_date.isoformat()])
    if draft.bill_type:
        facts.append(["Type", TYPE_TEXT[draft.bill_type]])
    if draft.for_issue is not None and draft.for_issue.posted_document is not None:
        facts.append(["For the pending issue", draft.for_issue.posted_document.number])
    return facts


def _for_issue(request: HttpRequest) -> IssueDraft | None:
    wanted = request.GET.get("for_issue") or ""
    if not _is_uuid(wanted):
        return None
    return references.pending_issue_for(wanted)


def _source(
    request: HttpRequest, draft: BillEntryDraft | None, for_issue: IssueDraft | None
) -> HttpResponse:
    authority = _authority(request)
    initial: dict[str, Any] = {"source_type": "bill_book"}
    if draft is not None:
        initial = {"version": draft.version, "source_type": draft.source_type,
                   "book": draft.book, "page": draft.page, "number": draft.number}  # fmt: skip
    form = forms.BillSourceForm(request.POST or None, initial=initial)
    if request.method == "POST" and form.is_valid():
        data = form.cleaned_data
        try:
            if draft is None:
                draft = references.start_entry(
                    authority, source_type=data["source_type"], book=data["book"],
                    page=data["page"], number=data["number"], for_issue=for_issue,
                )  # fmt: skip
            else:
                draft = references.edit_source(
                    authority, draft.pk, _version(request, draft.version),
                    source_type=data["source_type"], book=data["book"], page=data["page"],
                    number=data["number"],
                )  # fmt: skip
        except ClinicError as error:
            if (response := _fail(request, form, error)) is not None:
                return response
        else:
            return redirect(f"/bills/{draft.pk}/2/")
    # An entry for a pending issue is a full-capture bill, as that issue was posted (D04-32).
    mode_fact = (
        ["Bill mode (for the pending issue)", MODE_TEXT["full_capture"]]
        if for_issue is not None
        else ["Bill mode (clinic default)", MODE_TEXT[issues.current_mode()]]
    )
    facts = [["Entry", "New bill-book entry" if draft is None else f"{draft.book} {draft.number}"],
             mode_fact]  # fmt: skip
    if for_issue is not None and for_issue.posted_document is not None:
        facts.append(["For the pending issue", for_issue.posted_document.number])
    return _page(
        request, "bill_source", "Bill-book entry: source",
        [BILLS, {"label": "Bill-book entry"}],
        r1={"label": "Progress", "facts": facts},
        r2={"label": "Bill-book entry, step 1 of 3: source"},
        form=form, step_number=1, step_total=3, step_label="Source", submit_label="Next",
        cancel_url="/bills/",
        r4={"label": "To check and related", "notices": [
            {"kind": "info", "text": "No patient details are recorded. Enter only the book, "
             "page and number."},
            {"kind": "info", "text": "A bill already recorded with this book and number is "
             "refused; correct it by reversing the first entry."}], "links": [BILLS]},
    )  # fmt: skip


@requires("reference.record")
@require_http_methods(["GET", "HEAD", "POST"])
def bill_new(request: HttpRequest) -> HttpResponse:
    try:
        for_issue = _for_issue(request)
    except ClinicError as error:
        return error_response(request, error)
    return _source(request, None, for_issue)


@requires("reference.record")
@require_http_methods(["GET", "HEAD", "POST"])
def bill_source(request: HttpRequest, draft_id: uuid.UUID) -> HttpResponse:
    draft = _own_entry(request, draft_id)
    if draft is None:
        return _forbidden(request)
    if draft.status == "posted":
        # A resubmission after the commit: the entry's operation status, never a second post.
        return redirect(f"/operations/{draft.post_key}/")
    return _source(request, draft, draft.for_issue)


@requires("reference.record")
@require_http_methods(["GET", "HEAD", "POST"])
def bill_details(request: HttpRequest, draft_id: uuid.UUID) -> HttpResponse:
    draft = _own_entry(request, draft_id)
    if draft is None:
        return _forbidden(request)
    if draft.status == "posted":
        # A resubmission after the commit: the entry's operation status, never a second post.
        return redirect(f"/operations/{draft.post_key}/")
    form = forms.BillDetailsForm(
        request.POST or None,
        initial={"version": draft.version, "bill_date": draft.bill_date or clock.local_date(),
                 "bill_type": draft.bill_type or "ordinary"},
    )  # fmt: skip
    if draft.for_issue_id is not None:
        forms.choose(form, "bill_type", [("ordinary", "Ordinary")])
    if request.method == "POST" and form.is_valid():
        try:
            references.set_details(
                _authority(request), draft.pk, form.cleaned_data["version"],
                bill_date=form.cleaned_data["bill_date"], bill_type=form.cleaned_data["bill_type"],
            )  # fmt: skip
        except ClinicError as error:
            if (response := _fail(request, form, error)) is not None:
                return response
        else:
            return redirect(f"/bills/{draft.pk}/3/")
    return _page(
        request, "bill_details", "Bill-book entry: details",
        [BILLS, {"label": "Bill-book entry", "url": f"/bills/{draft.pk}/1/"}, {"label": "Details"}],
        r1={"label": "Bill identity", "facts": _entry_facts(draft)},
        r2={"label": "Bill-book entry, step 2 of 3: details"},
        form=form, step_number=2, step_total=3, step_label="Details", submit_label="Next",
        cancel_url=f"/bills/{draft.pk}/1/", cancel_label="Back",
        r4={"label": "Bill type", "notices": [
            {"kind": "info", "text": MISSING_MEDICINE},
            {"kind": "info", "text": "Linking a missing-medicine bill to a discrepancy case is "
             "not offered on this screen."}]},
    )  # fmt: skip


@requires("reference.record")
@require_http_methods(["GET", "HEAD", "POST"])
def bill_lines(request: HttpRequest, draft_id: uuid.UUID) -> HttpResponse:
    authority = _authority(request)
    draft = _own_entry(request, draft_id)
    if draft is None:
        return _forbidden(request)
    if draft.status == "posted":
        # A resubmission after the commit: the entry's operation status, never a second post.
        return redirect(f"/operations/{draft.post_key}/")
    if draft.bill_date is None or not draft.bill_type:
        return redirect(f"/bills/{draft.pk}/2/")
    action = request.POST.get("action", "add") if request.method == "POST" else ""
    form = forms.BillLineForm(
        request.POST if action == "add" else None, initial={"version": draft.version}
    )
    choices = _item_pack_choices()
    if draft.for_issue is not None:
        prefix = f"{draft.for_issue.item_id}:"
        choices = [choice for choice in choices if choice[0].startswith(prefix)]
    forms.choose(form, "item_pack", choices)
    errors: list[str] = []
    if action == "add" and form.is_valid():
        try:
            item, pack = _item_pack(form.cleaned_data["item_pack"])
            references.add_entry_line(
                authority, draft.pk, form.cleaned_data["version"], item=item, conversion=pack,
                quantity=form.cleaned_data["quantity"],
            )  # fmt: skip
        except ClinicError as error:
            if (response := _fail(request, form, error)) is not None:
                return response
        else:
            return redirect(f"/bills/{draft.pk}/3/")
    elif action in ("remove", "record"):
        try:
            version = _version(request, draft.version)
            if action == "remove":
                line_id = int(request.POST.get("line") or 0)
                references.remove_entry_line(authority, draft.pk, version, line_id=line_id)
                return redirect(f"/bills/{draft.pk}/3/")
            references.record(_ctx(request), key=draft.post_key, draft_id=draft.pk,
                              version=version)  # fmt: skip
            return redirect(f"/operations/{draft.post_key}/")
        except ClinicError as error:
            if error.code is ErrorCode.FORBIDDEN:
                return error_response(request, error)
            errors.append(error.message)
        except ValueError:
            return _forbidden(request)
    lines = list(draft.lines.select_related("item", "conversion").order_by("line_no"))
    rows = [
        [
            _cell("Item", line.item),
            _cell("Quantity", _entered(line)),
            _cell("Base quantity", show(line.quantity_base, line.item.base_unit)),
            {"label": "Remove", "text": f"Remove {line.item}", "post": {
                "action": f"/bills/{draft.pk}/3/", "value": "remove",
                "fields": [("version", draft.version), ("line", line.pk)]}},
        ]
        for line in lines
    ]  # fmt: skip
    notices = [{"kind": "error", "text": message} for message in errors]
    notices += [
        {"kind": "info", "text": "Recording the entry posts it once with these lines; it moves "
         "no stock and no money. A wrong entry is reversed from History, never edited."},
        {"kind": "info", "text": NOT_PROOF},
    ]  # fmt: skip
    record_form = {
        "label": "Record bill entry",
        "value": "record",
        "action": f"/bills/{draft.pk}/3/",
        "fields": [("version", draft.version)],
    }
    return _page(
        request, "bill_lines", "Bill-book entry: item lines",
        [BILLS, {"label": "Bill-book entry", "url": f"/bills/{draft.pk}/1/"},
         {"label": "Item lines"}],
        r1={"label": "Bill identity", "facts": _entry_facts(draft)},
        r2={"label": "Bill-book entry, step 3 of 3: add a line",
            "forms": [record_form] if lines else []},
        form=form, step_number=3, step_total=3, step_label="Item lines",
        buttons=[{"label": "Add line", "value": "add", "secondary": True}],
        cancel_url=f"/bills/{draft.pk}/2/", cancel_label="Back",
        r3={"label": "Lines entered", "columns": ["Item", "Quantity", "Base quantity", "Remove"],
            "rows": rows, "empty_text": "No lines entered yet."},
        r4={"label": "To check and related", "notices": notices, "links": [
            _status_link(draft.post_key), BILLS,
            {"label": "Abandon this entry", "url": f"/bills/{draft.pk}/abandon/"}]},
    )  # fmt: skip


@requires("reference.record")
@require_http_methods(["GET", "HEAD", "POST"])
def bill_abandon(request: HttpRequest, draft_id: uuid.UUID) -> HttpResponse:
    draft = _own_entry(request, draft_id)
    if draft is None:
        return _forbidden(request)
    if draft.status == "posted":
        # A resubmission after the commit: the entry's operation status, never a second post.
        return redirect(f"/operations/{draft.post_key}/")
    form = forms.AbandonForm(request.POST or None, initial={"version": draft.version})
    if request.method == "POST" and form.is_valid():
        try:
            references.abandon_entry(
                _authority(request), draft.pk, form.cleaned_data["version"],
                reason=form.cleaned_data["reason"],
            )  # fmt: skip
        except ClinicError as error:
            if (response := _fail(request, form, error)) is not None:
                return response
        else:
            return redirect("/bills/")
    return _page(
        request, "bill_abandon", "Abandon bill-book entry", [BILLS, {"label": "Abandon"}],
        r1={"label": "Entry", "facts": _entry_facts(draft)},
        r2={"label": "Abandon",
            "text": "Nothing was recorded; the entry is kept, marked abandoned."},
        form=form, submit_label="Abandon entry", cancel_url=f"/bills/{draft.pk}/3/",
    )  # fmt: skip
