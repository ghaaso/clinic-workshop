"""Reconciliation screens (S05): UI-13, UI-36 to UI-48 and UI-66, plus the PROPOSED count
cancel, count set-aside and adjustment review screens.

Every screen is one ``reconciliation/screen.html`` page in the four-region budget, registered in
``clinic.ui.screens.SCREENS``; ``_page`` refuses to render regions other than the registered
ones. Routes are guarded by the capabilities the forest names for each glossary row, and the
services check their own capabilities again. Nothing here creates a bill, cash, a payable or a
pay record, and no wording assigns blame, a payer or a cause the evidence does not support.

Recovery: posting commands carry a key in a hidden field, generated when the page is drawn, so a
resubmitted page replays the first outcome instead of posting twice; a count's save uses the
count's own key for its whole life.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any, Final

from django.db import transaction
from django.forms import HiddenInput
from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.http import require_http_methods, require_safe

from clinic.catalogue.models import Item
from clinic.identity.models import User
from clinic.identity.permissions import Authority, effective_capabilities, error_response, requires
from clinic.inventory.models import Batch, Location, StockBalance
from clinic.issuing import references
from clinic.issuing.issues import current_mode
from clinic.operations.kernel import CommandContext
from clinic.operations.models import PostedDocument
from clinic.operations.visibility import can_view
from clinic.reconciliation import adjustments, cases, counts, forms, modes, periods
from clinic.reconciliation.models import (
    METHODS,
    MODES,
    NON_COUNT_REASONS,
    AdjustmentDraft,
    Count,
    CountLine,
    CountSetAside,
    DiscrepancyCase,
    ReconciliationPeriod,
)
from clinic.shared.errors import ClinicError, ErrorCode
from clinic.ui import forest
from clinic.ui.access import requires_any
from clinic.ui.responses import request_id
from clinic.ui.screens import BY_KEY

CASES: Final = {"label": "Cases", "url": "/cases/"}
ADJUST: Final = {"label": "Expiry or damage adjustment", "url": "/stock/adjust/"}
COUNT_ROWS: Final = 40
REVIEW_QUEUE: Final = 10
# Service field keys that are not this slice's form field names (gate G05-16).
FIELD_ALIASES: Final = {
    "observer": "observer_name",
    "batch": "line",
    "explanation": "cash_explanation",
    "track": "kind",
}
NOT_VISIBLE: Final = "You cannot perform or view this."
MODE_TEXT: Final = dict(MODES)
METHOD_TEXT: Final = dict(METHODS)
REASON_TEXT: Final = dict(NON_COUNT_REASONS)
CASE_READERS: Final = (("case.notify",), ("case.close",))
NO_MONEY: Final = (
    "A count, an adjustment or a case records quantities only: no bill, cash, amount owed or "
    "pay record is created here."
)
AGREE_MEANS: Final = (
    "Quantities agree means the numbers match; it does not show that every record is verified."
)
NOT_PROOF: Final = (
    "A missing-medicine bill or a reported cash outcome does not show where stock went, who "
    "pays, or that the difference is resolved."
)


# --- helpers ----------------------------------------------------------------------------------


def _authority(request: HttpRequest) -> Authority:
    return request.authority  # type: ignore[attr-defined, no-any-return]


def _user_id(authority: Authority) -> uuid.UUID | None:
    return authority.user.pk if authority.user is not None else None


def _ctx(request: HttpRequest) -> CommandContext:
    return CommandContext(_authority(request), request_id=request_id(request))


_ROUTE_NODES: Final = {url: node for node, url in forest.BUILT_ROUTES.items()}


def _opens(authority: Authority, url: str) -> bool:
    path = url.split("?", 1)[0]
    if path in _ROUTE_NODES:
        return _ROUTE_NODES[path] in forest.visible_for(authority.capabilities)
    return True


def _crumbs(
    authority: Authority, screen: str, urls: dict[str, str], anchor: str, last: str, tail: str
) -> list[dict[str, str]]:
    """The forest's path to the screen in this person's tree (gate G05-15), with per-record
    addresses (``urls``), the record's own label (``last``), and for a PROPOSED screen the
    glossary node it hangs from (``anchor``) followed by its own label (``tail``)."""
    node = BY_KEY[screen].glossary_id
    if node == "PROPOSED":
        node = anchor
    crumbs = forest.breadcrumb(node, urls=urls, capabilities=authority.capabilities)
    if last and crumbs:
        crumbs[-1] = {"label": last}
    if tail:
        url = urls.get(node) or forest.BUILT_ROUTES.get(node)
        if crumbs and url and node in forest.visible_for(authority.capabilities):
            crumbs[-1] = {**crumbs[-1], "url": url}
        crumbs.append({"label": tail})
    return crumbs


def _page(
    request: HttpRequest,
    screen: str,
    heading: str,
    *,
    urls: dict[str, str] | None = None,
    anchor: str = "",
    last: str = "",
    tail: str = "",
    **context: Any,
) -> HttpResponse:
    drawn = tuple(slot for slot in ("R1", "R2", "R3", "R4") if context.get(slot.lower()))
    if drawn != BY_KEY[screen].regions:
        raise RuntimeError(f"{screen} would draw {drawn}, registered {BY_KEY[screen].regions}.")
    authority = _authority(request)
    kept = _crumbs(authority, screen, urls or {}, anchor, last, tail)
    for slot, key in (("r4", "links"), ("r2", "actions")):
        region = context.get(slot)
        if isinstance(region, dict) and key in region:
            region[key] = [
                entry for entry in region[key] if "url" not in entry
                or _opens(authority, entry["url"])
            ]  # fmt: skip
    return render(
        request, "reconciliation/screen.html", {"heading": heading, "breadcrumb": kept, **context}
    )


def _cell(label: str, text: object, url: str = "") -> dict[str, str]:
    return {"label": label, "text": str(text), "url": url}


def show(quantity: Decimal | None, unit: str = "") -> str:
    if quantity is None:
        return "not counted"
    text = f"{quantity:f}"
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return f"{text} {unit}".strip()


def _when(moment: datetime | None) -> str:
    return "" if moment is None else f"{timezone.localtime(moment):%Y-%m-%d %H:%M}"


def _forbidden(request: HttpRequest) -> HttpResponse:
    return error_response(request, ClinicError(ErrorCode.FORBIDDEN, NOT_VISIBLE))


def _fail(request: HttpRequest, form: Any, error: ClinicError) -> HttpResponse | None:
    """FORBIDDEN answers as a page; anything else lands on the form. A service key that names
    no field of this form (``observer``, ``batch``, ...) is mapped to the field it means, and
    if none matches the sentence is kept as a form-level error (gate G05-16)."""
    if error.code is ErrorCode.FORBIDDEN:
        return error_response(request, error)
    if not error.field_errors:
        form.add_error(None, error.message)
        return None
    sentence_kept = False
    for key, messages in error.field_errors.items():
        name = key if key in form.fields else FIELD_ALIASES.get(key, "")
        for message in messages:
            if name in form.fields and not isinstance(form.fields[name].widget, HiddenInput):
                form.add_error(name, message)
            elif not sentence_kept:
                form.add_error(None, error.message)
                sentence_kept = True
    return None


def _lost(form: Any, shown: bool) -> list[dict[str, str]]:
    """A form that is not drawn (the action is unavailable to this person) would swallow its
    errors: give them as R4 notices instead (gate G05-16)."""
    if shown or not form.errors:
        return []
    texts = [str(message) for messages in form.errors.values() for message in messages]
    return [{"kind": "error", "text": text} for text in texts]


def _key(request: HttpRequest) -> str:
    """The posting key: the one the page carried, or a new one when the page is drawn."""
    return request.POST.get("key") or str(uuid.uuid4())


def _int(value: str | None) -> int:
    try:
        return int(value or 0)
    except ValueError:
        return 0


def _holding_text(batch: Batch, location: Location) -> str:
    return f"{batch.lot} at {location.name}"


# --- Counts (UI-36 to UI-39) ------------------------------------------------------------------


def _count_state(count: Count, *, reviewer: bool) -> str:
    if count.status == "draft":
        return "Counting (stock of this medicine is held)"
    if count.status == "abandoned":
        return "Cancelled"
    period = periods.period_of(count)
    if counts.is_stale(count):
        return "Stale: an earlier event was entered after it"
    if period is None:
        return "Observed (first count of this medicine)"
    if not reviewer:  # the period's figures and outcome are the reconciliation review's
        return "Observed"
    rec = periods.compute(period)
    return f"Observed; period: {periods.STATES[rec.state]} ({rec.outcome_label})"


def _count_url(authority: Authority, count: Count) -> str:
    """Where a row of the counts list leads: the observations while counting; the count review
    for ``stock.adjust``; otherwise the period for ``reconciliation.review`` (gate G05-08)."""
    if count.status == "draft":
        return f"/counts/{count.pk}/"
    if count.status != "posted":
        return ""
    if authority.has("stock.adjust"):
        return f"/counts/{count.pk}/review/"
    period = periods.period_of(count)
    if period is not None and authority.has("reconciliation.review"):
        return f"/counts/periods/{period.pk}/"
    return ""


@requires("count.capture")
@require_safe
def counts_list(request: HttpRequest) -> HttpResponse:
    authority = _authority(request)
    now = authority.at
    rows = []
    recent = list(Count.objects.select_related("item").order_by("-started_at")[:COUNT_ROWS])
    for count in recent:
        age = counts.gate_age(count, now) if count.status == "draft" else ""
        url = _count_url(authority, count)
        rows.append([
            _cell("Medicine", count.item, url),
            _cell("Started", _when(count.started_at)),
            _cell("Observed", _when(count.observed_at) or "—"),
            _cell("State", _count_state(count, reviewer=authority.has("reconciliation.review")) + (
                {"warn": "; open over 10 minutes", "escalate": "; open over 30 minutes"}.get(
                    age, "")
            )),
        ])  # fmt: skip
    open_cases = cases.open_cases().count()
    notices = [{"kind": "info", "text": NO_MONEY}]
    if len(recent) == COUNT_ROWS:
        notices.insert(0, {"kind": "info", "text": f"Showing the {COUNT_ROWS} most recent "
                           "counts; older counts are kept and are not listed here."})  # fmt: skip
    return _page(
        request, "counts", "Counts",
        r1={"label": "Counting", "text": "A count covers one medicine: every batch at the "
            "pharmacy and on hold. Its stock waits while the count is open."},
        r2={"label": "Start", "actions": [{"label": "Start a count", "url": "/counts/new/"}]},
        r3={"label": "Recent counts", "columns": ["Medicine", "Started", "Observed", "State"],
            "rows": rows, "empty_text": "No count yet."},
        r4={"label": "Related", "notices": notices,
            "facts": [["Open cases", str(open_cases)]],
            "links": [CASES, ADJUST]},
    )  # fmt: skip


@requires("count.capture")
@require_http_methods(["GET", "HEAD", "POST"])
def count_start(request: HttpRequest) -> HttpResponse:
    form = forms.StartCountForm(request.POST or None, initial={"key": uuid.uuid4()})
    items = Item.objects.filter(is_active=True).order_by("name_key")
    forms.choose(form, "item", [(str(item.pk), str(item)) for item in items])
    if request.method == "POST" and form.is_valid():
        item = Item.objects.get(pk=form.cleaned_data["item"])
        try:
            count = counts.start(_authority(request), item=item, key=form.cleaned_data["key"])
        except ClinicError as error:
            if (response := _fail(request, form, error)) is not None:
                return response
        else:
            return redirect(f"/counts/{count.pk}/")
    return _page(
        request, "count_start", "Count, step 1: medicine",
        r1={"label": "Scope", "text": "Choose the medicine. Every batch at every active "
            "location is listed for counting; you may add a batch found that the book does "
            "not list."},
        r2={"label": "Start the count"}, form=form, submit_label="Start count",
        step_number=1, step_total=2, step_label="Medicine", cancel_url="/counts/",
        r4={"label": "While counting", "notices": [
            {"kind": "info", "text": "Issues, receipts and adjustments of this medicine wait "
             "until the count is saved or cancelled. Post or abandon any issue or adjustment "
             "already started for it first: one left open holds back applying this count."},
            {"kind": "info", "text": "If the medicine's latest count is stale, set it aside "
             "before counting again: a recount leaves a stale count and its periods "
             "incomplete."}]},
    )  # fmt: skip


def _draft_count(count_id: uuid.UUID) -> Count | None:
    return Count.objects.select_related("item").filter(pk=count_id).first()


def _line_choices(count: Count) -> list[tuple[str, str]]:
    """The snapshot lines, then every other batch of the item at each active location (found
    stock)."""
    listed = {(line.batch_id, line.location_id) for line in count.lines.all()}
    choices = [
        (f"{line.batch_id}:{line.location_id}", _holding_text(line.batch, line.location))
        for line in count.lines.select_related("batch", "location").order_by("line_no")
    ]
    for location in counts.count_locations():
        for batch in Batch.objects.filter(item_id=count.item_id).order_by("lot"):
            if (batch.pk, location.pk) not in listed:
                choices.append(
                    (f"{batch.pk}:{location.pk}", f"{_holding_text(batch, location)} (found)")
                )
    return choices


@requires("count.capture")
@require_http_methods(["GET", "HEAD", "POST"])
def count_observe(request: HttpRequest, count_id: uuid.UUID) -> HttpResponse:
    count = _draft_count(count_id)
    if count is None:
        return _forbidden(request)
    if count.status != "draft":
        return redirect(f"/counts/{count.pk}/review/")
    form = forms.ObservationForm(request.POST or None, initial={"version": count.version})
    forms.choose(form, "line", _line_choices(count))
    authority = _authority(request)
    problems: list[dict[str, str]] = []
    if request.method == "POST" and request.POST.get("action") == "save":
        form = forms.ObservationForm(initial={"version": count.version})
        forms.choose(form, "line", _line_choices(count))
        try:
            counts.save(
                _ctx(request), key=count.post_key, count_id=count.pk,
                version=_int(request.POST.get("version")),
            )  # fmt: skip
        except ClinicError as error:
            if error.code is ErrorCode.FORBIDDEN:
                return error_response(request, error)
            problems.append({"kind": "error", "text": error.message})
        else:
            return redirect(f"/counts/{count.pk}/review/" if authority.has("stock.adjust")
                            else "/counts/")  # fmt: skip
    elif request.method == "POST" and form.is_valid():
        batch_id, _, location_id = form.cleaned_data["line"].partition(":")
        try:
            counts.record_observation(
                authority, count.pk, form.cleaned_data["version"],
                batch=Batch.objects.select_related("item").get(pk=batch_id),
                location=Location.objects.get(pk=location_id),
                observed=form.cleaned_data["observed"],
                method=form.cleaned_data["method"],
                observer_name=form.cleaned_data["observer_name"],
            )  # fmt: skip
        except ClinicError as error:
            if (response := _fail(request, form, error)) is not None:
                return response
        else:
            return redirect(f"/counts/{count.pk}/")
    lines = count.lines.select_related("batch", "location").order_by("line_no")
    rows = [
        [
            _cell("Batch and location", _holding_text(line.batch, line.location)),
            _cell("Found", show(line.observed_quantity, count.item.base_unit)),
            _cell("How", f"{METHOD_TEXT[line.method]} {line.observer_name}" if line.method
                  else "—"),
        ]
        for line in lines
    ]  # fmt: skip
    uncounted = sum(1 for line in lines if line.observed_quantity is None)
    age = counts.gate_age(count, authority.at)
    notices = [
        *problems,
        {"kind": "info", "text": "The book quantities are not shown while counting."},
    ]
    if age:
        notices.append({"kind": "warn", "text": "This count has been open over "
                        f"{'30' if age == 'escalate' else '10'} minutes; the medicine's stock "
                        "is waiting."})  # fmt: skip
    return _page(
        request, "count_observe", f"Count of {count.item}",
        r1={"label": "Count", "facts": [["Medicine", str(count.item)],
                                        ["Started", _when(count.started_at)],
                                        ["Not counted yet", str(uncounted)]]},
        r2={"label": "Record what was found", "forms": [
            {"action": "", "fields": [("version", count.version)], "value": "save",
             "label": "Save the count"}],
            "actions": [{"label": "Cancel the count", "url": f"/counts/{count.pk}/cancel/",
                         "secondary": True}]},
        form=form, submit_label="Save line", step_number=2, step_total=2,
        step_label="Observations",
        r3={"label": "Lines", "columns": ["Batch and location", "Found", "How"], "rows": rows,
            "empty_text": "The book lists no stock; add any batch you find."},
        r4={"label": "Notes", "notices": notices},
    )  # fmt: skip


@requires("count.capture")
@require_http_methods(["GET", "HEAD", "POST"])
def count_cancel(request: HttpRequest, count_id: uuid.UUID) -> HttpResponse:
    count = _draft_count(count_id)
    if count is None or count.status != "draft":
        return _forbidden(request)
    form = forms.ReasonForm(request.POST or None, initial={"version": count.version})
    if request.method == "POST" and form.is_valid():
        try:
            counts.cancel(
                _authority(request), count.pk, form.cleaned_data["version"],
                reason=form.cleaned_data["reason"],
            )  # fmt: skip
        except ClinicError as error:
            if (response := _fail(request, form, error)) is not None:
                return response
        else:
            return redirect("/counts/")
    return _page(
        request, "count_cancel", "Cancel count",
        anchor="UI-38", urls={"UI-38": f"/counts/{count.pk}/"}, tail="Cancel",
        r1={"label": "Count", "facts": [["Medicine", str(count.item)],
                                        ["Started", _when(count.started_at)]]},
        r2={"label": "Cancel", "text": "The medicine's stock is released; nothing is observed. "
            "The count is kept, marked cancelled, with the reason."},
        form=form, submit_label="Cancel count", cancel_url=f"/counts/{count.pk}/",
        r4={"label": "Note", "notices": [{"kind": "info", "text": NO_MONEY}]},
    )  # fmt: skip


@requires("stock.adjust")
@require_http_methods(["GET", "HEAD", "POST"])
def count_review(request: HttpRequest, count_id: uuid.UUID) -> HttpResponse:
    count = _draft_count(count_id)
    if count is None or count.status != "posted":
        return _forbidden(request)
    unit = count.item.base_unit
    authority = _authority(request)
    form = forms.NoteForm(request.POST or None, initial={"key": uuid.uuid4()})
    notices: list[dict[str, str]] = []
    if request.method == "POST" and form.is_valid():
        try:
            outcome = adjustments.apply_count(
                _ctx(request), key=form.cleaned_data["key"], count_id=count.pk,
                note=form.cleaned_data["note"],
            )  # fmt: skip
        except ClinicError as error:
            if (response := _fail(request, form, error)) is not None:
                return response
        else:
            notices.append({"kind": "ok", "text": f"Posted {outcome.document_number}: the "
                            "differences are applied to the current stock; the cause stays "
                            "unresolved."})  # fmt: skip
    rows = []
    for line in count.lines.select_related("batch", "location").order_by("line_no"):
        delta = counts.line_delta(line)
        rows.append([
            _cell("Batch and location", _holding_text(line.batch, line.location)),
            _cell("Book at the count", show(line.book_quantity, unit)),
            _cell("Found", show(line.observed_quantity, unit)),
            _cell("Difference", "—" if delta is None else show(delta, unit)),
            _cell("How", f"{METHOD_TEXT[line.method]} {line.observer_name}" if line.method
                  else "not counted"),
        ])  # fmt: skip
    later = counts.later_movements(count)
    stale = any(row.late for row in later)
    applied = adjustments.applied_document(count)
    period = periods.period_of(count)
    facts = [
        ["Medicine", str(count.item)],
        ["Observed", _when(count.observed_at)],
        ["Mode of the period it opens", MODE_TEXT.get(count.mode, count.mode)],
        ["Movements since the count", str(len(later))],
    ]
    if applied is not None:
        facts.append(["Differences posted", applied.number])
    actions: list[dict[str, Any]] = []
    reviewer = authority.has("reconciliation.review")
    if period is not None and reviewer:
        actions.append({"label": "Period reconciliation", "url": f"/counts/periods/{period.pk}/"})
    if stale and reviewer:
        # Offered only when the command would accept it; otherwise the reason (gate round 2).
        refusal = periods.set_aside_refusal(count)
        aside: dict[str, Any] = {"label": "Set this count aside", "secondary": True}
        aside.update({"reason": refusal} if refusal else {"url": f"/counts/{count.pk}/set-aside/"})
        actions.append(aside)
    reason = ""
    drafts_open = counts.open_drafts(count.item_id, count.observed_at)
    if applied is not None:
        reason = "Already posted."
    elif stale:
        reason = ("Stale: set this count aside, then count again; a recount alone leaves it "
                  "and its periods incomplete.")  # fmt: skip
    elif period is not None and period.mode == "count_derived":
        reason = "Count-derived period: post the usage from the period reconciliation."
    elif periods.superseded(count):
        reason = "A later count supersedes this one."
    elif _user_id(authority) in adjustments.makers(count):
        reason = "You entered or saved these observations; a second person applies them."
    elif drafts_open:
        reason = "Started before the count and not posted: " + "; ".join(drafts_open) + "."
    r2: dict[str, Any] = {"label": "Apply the differences", "actions": actions}
    if reason:
        actions.insert(0, {"label": "Apply the differences", "reason": reason})
        r2_form = None
    else:
        r2["text"] = (
            "Each counted line's difference from the book at the count is applied to "
            "the stock as it is now (never set back to the count). The cause stays "
            "unresolved until a case shows it."
        )
        r2_form = form
    later_text = "; ".join(
        f"{row.movement.kind} {show(row.movement.delta, unit)}"
        + (f" ({row.why}: makes it stale)" if row.late else "")
        for row in later[:6]
    )
    notices += _lost(form, r2_form is not None)
    return _page(
        request, "count_review", f"Count review: {count.item}",
        r1={"label": "Observation", "facts": facts},
        r2=r2, form=r2_form, submit_label="Apply the differences",
        r3={"label": "Lines", "columns": ["Batch and location", "Book at the count", "Found",
                                          "Difference", "How"],
            "rows": rows, "empty_text": "No line."},
        r4={"label": "Since the count", "notices": [
            *notices,
            {"kind": "warn" if stale else "info",
             "text": f"Later movements: {later_text}." if later else "No movement since."},
            {"kind": "info", "text": NO_MONEY}]},
    )  # fmt: skip


@requires("reconciliation.review")
@require_http_methods(["GET", "HEAD", "POST"])
def count_set_aside(request: HttpRequest, count_id: uuid.UUID) -> HttpResponse:
    count = _draft_count(count_id)
    if count is None or count.status != "posted":
        return _forbidden(request)
    form = forms.SetAsideForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        try:
            periods.set_aside(_authority(request), count.pk, reason=form.cleaned_data["reason"])
        except ClinicError as error:
            if (response := _fail(request, form, error)) is not None:
                return response
        else:
            return redirect("/counts/")
    return _page(
        request, "count_set_aside", "Set a count aside",
        anchor="UI-39", urls={"UI-39": f"/counts/{count.pk}/review/"}, tail="Set aside",
        r1={"label": "Count", "facts": [["Medicine", str(count.item)],
                                        ["Observed", _when(count.observed_at)]]},
        r2={"label": "Set aside", "text": "The observation stays on record; it no longer bounds "
            "a period, so the next count closes the period before it. Only the latest count, "
            "and only while nothing was posted or acknowledged from it."},
        form=form, submit_label="Set aside", cancel_url=f"/counts/{count.pk}/review/",
        r4={"label": "Note", "notices": [{"kind": "info", "text": NO_MONEY}]},
    )  # fmt: skip


# --- Period reconciliation (UI-40 to UI-42) ---------------------------------------------------


def _period(period_id: uuid.UUID) -> ReconciliationPeriod | None:
    return (
        ReconciliationPeriod.objects.select_related("item", "opening_count", "closing_count")
        .filter(pk=period_id)
        .first()
    )


def _observed_label(name: str, count: Count) -> str:
    """An uncounted line takes the book quantity in the total (and makes the period
    Incomplete); the label says so instead of calling the total observed (gate G05-17)."""
    uncounted = CountLine.objects.filter(count=count, observed_quantity__isnull=True).count()
    if not uncounted:
        return f"{name} count (observed)"
    return f"{name} count ({uncounted} line(s) not counted: book used)"


def _figure_rows(rec: periods.Reconciliation) -> list[list[dict[str, str]]]:
    f = rec.figures
    unit = rec.period.item.base_unit
    lines = [
        ("O", _observed_label("Opening", rec.period.opening_count), f.opening),
        ("R", "Receipts", f.receipts),
        ("D", "Returns dispatched", f.returns),
        ("A", "Expiry, damage and other adjustments", f.adjustments),
        ("I", "Issues with a bill reference", f.issues_referenced),
        ("I", "Issues pending a reference", f.issues_pending),
        ("N", "Non-sale use", f.non_sale),
        ("E", "Expected on hand", f.expected),
        ("C", _observed_label("Closing", rec.period.closing_count), f.closing),
        ("V", "Stock variance", f.variance),
        ("U", "Implied usage", f.usage),
        ("Bq", "Billed quantity", f.billed),
        ("M", "Unmatched quantity", f.unmatched),
    ]
    return [
        [_cell("Line", code), _cell("Figure", label), _cell("Quantity", show(value, unit))]
        for code, label, value in lines
    ]


@requires("reconciliation.review")
@require_http_methods(["GET", "HEAD", "POST"])
def period_review(request: HttpRequest, period_id: uuid.UUID) -> HttpResponse:
    period = _period(period_id)
    if period is None:
        return _forbidden(request)
    form = forms.NoteForm(request.POST or None, initial={"key": uuid.uuid4()})
    notices: list[dict[str, str]] = []
    if request.method == "POST" and form.is_valid():
        try:
            outcome = periods.acknowledge(
                _ctx(request), key=form.cleaned_data["key"], period_id=period.pk,
                note=form.cleaned_data["note"],
            )  # fmt: skip
        except ClinicError as error:
            if (response := _fail(request, form, error)) is not None:
                return response
        else:
            notices.append({"kind": "ok", "text": f"Acknowledged {outcome.document_number}."})
    rec = periods.compute(period)
    authority = _authority(request)
    case = DiscrepancyCase.objects.filter(period=period).first()
    level = modes.variance_review_level(period.item)
    is_maker = _user_id(authority) in adjustments.makers(period.closing_count)
    actions: list[dict[str, Any]] = []
    if rec.boundary_open:
        actions.append({"label": "Assign boundary lines", "url": f"/counts/periods/{period.pk}/"
                        "boundary/"})  # fmt: skip
    if period.mode == "count_derived" and rec.applied is None:
        actions.append(
            {"label": "Post count-derived usage", "url": f"/counts/periods/{period.pk}/post/"}
        )
    elif period.mode == "full_capture" and rec.applied is None and authority.has("stock.adjust"):
        actions.append(
            {
                "label": "Apply the closing count's differences",
                "url": f"/counts/{period.closing_count_id}/review/",
            }
        )
    if case is not None and (authority.has("case.notify") or authority.has("case.close")):
        actions.append({"label": f"Case {case.number}", "url": f"/cases/{case.pk}/"})
    if rec.state in ("review", "incomplete") and periods.latest_count(period.item_id) == (
        period.closing_count
    ):
        actions.append(
            {
                "label": "Set the closing count aside",
                "secondary": True,
                "url": f"/counts/{period.closing_count_id}/set-aside/",
            }
        )
    r2: dict[str, Any] = {"label": "Review", "actions": actions}
    r2_form = None
    if rec.state == "review" and is_maker:
        actions.insert(0, {"label": "Acknowledge", "reason": "You entered or saved the closing "
                           "count; a second person acknowledges it."})  # fmt: skip
    elif rec.state == "review":
        r2["text"] = "Acknowledge the period as shown. It holds the period's bills: they are "
        "not reversed without reopening this review."
        r2_form = form
    elif rec.reviews:
        r2["text"] = f"Acknowledged {rec.reviews[0].document.number}."
    facts = [
        ["Medicine", str(period.item)],
        ["From", _when(period.opening_count.observed_at)],
        ["To", _when(period.closing_count.observed_at)],
        ["Mode", MODE_TEXT[period.mode]],
        ["State", periods.STATES[rec.state]],
        ["Outcome", rec.outcome_label],
    ]
    if level is not None and abs(rec.figures.unmatched) >= level:
        facts.append(["Review", f"marked (variance review level {show(level)})"])
    notices = [*notices, *_lost(form, r2_form is not None)] + [
        {"kind": "warn", "text": f"Incomplete: {reason}."} for reason in rec.incomplete
    ]
    notices.append({"kind": "info", "text": AGREE_MEANS})
    notices.append({"kind": "info", "text": NO_MONEY})
    return _page(
        request, "period", f"Period reconciliation: {period.item}",
        r1={"label": "Period", "facts": facts},
        r2=r2, form=r2_form, submit_label="Acknowledge",
        r3={"label": "Figures", "columns": ["Line", "Figure", "Quantity"],
            "rows": _figure_rows(rec), "empty_text": "No figure."},
        r4={"label": "Exceptions", "notices": notices,
            "facts": [["Bill lines in the period", str(len(rec.bill_lines))],
                      ["Boundary lines to assign", str(len(rec.boundary_open))]]},
    )  # fmt: skip


@requires("reconciliation.review")
@require_http_methods(["GET", "HEAD", "POST"])
def period_boundary(request: HttpRequest, period_id: uuid.UUID) -> HttpResponse:
    period = _period(period_id)
    if period is None:
        return _forbidden(request)
    notices: list[dict[str, str]] = []
    if request.method == "POST":
        line_id = request.POST.get("line") or ""
        side = request.POST.get("action") or ""
        line = references.alive_lines().select_related("bill").filter(pk=line_id).first() if (
            _is_uuid(line_id)) else None  # fmt: skip
        count = None
        if line is not None:
            day = line.bill.bill_date
            count = (
                period.closing_count
                if periods.count_day(period.closing_count) == day
                else period.opening_count
            )
        try:
            if line is None or count is None:
                raise ClinicError(ErrorCode.INVALID_VALUE, "That bill line is not available.")
            # "this" assigns the line to this period, "other" to the neighbouring one.
            this_side = "before" if count.pk == period.closing_count_id else "after"
            chosen = this_side if side == "this" else (
                "after" if this_side == "before" else "before")  # fmt: skip
            periods.assign_boundary(
                _ctx(request), key=request.POST.get("key") or uuid.uuid4(),
                bill_line_id=line.pk, count_id=count.pk, side=chosen,
            )  # fmt: skip
        except ClinicError as error:
            if error.code is ErrorCode.FORBIDDEN:
                return error_response(request, error)
            notices.append({"kind": "error", "text": error.message})
        else:
            return redirect(f"/counts/periods/{period.pk}/boundary/")
    rec = periods.compute(period)
    rows = []
    for line in rec.boundary_open:
        fields = [("line", str(line.pk)), ("key", str(uuid.uuid4()))]
        rows.append([
            _cell("Bill", f"{line.bill.book} {line.bill.number}"),
            _cell("Date", line.bill.bill_date),
            _cell("Quantity", show(line.quantity, period.item.base_unit)),
            {"label": "This period", "text": "This period", "post": {
                "action": "", "fields": fields, "value": "this"}},
            {"label": "Neighbouring period", "text": "Neighbouring period", "post": {
                "action": "", "fields": fields, "value": "other"}},
        ])  # fmt: skip
    return _page(
        request, "period_boundary", f"Boundary lines: {period.item}",
        urls={"UI-40": f"/counts/periods/{period.pk}/"},
        r1={"label": "Count days", "facts": [
            ["Opening count day", str(periods.count_day(period.opening_count))],
            ["Closing count day", str(periods.count_day(period.closing_count))]]},
        r2={"label": "Assign", "text": "A bill-book line dated on a count day belongs to the "
            "period that ends or the one that starts that day. Assign each once; an assigned "
            "bill is not reversed afterwards. A bill written at an issue needs no assignment: "
            "the issue's time decides its period.",
            "actions": [{"label": "Back to the reconciliation",
                         "url": f"/counts/periods/{period.pk}/"}]},
        r3={"label": "Lines to assign", "columns": ["Bill", "Date", "Quantity", "This period",
                                                     "Neighbouring period"],
            "rows": rows, "empty_text": "No boundary line is waiting."},
        r4={"label": "Notes", "notices": [*notices, {"kind": "info", "text":
            "The suggested default follows the one demonstrated window (previous count day "
            "excluded, current count day included); it is a proposal, not a rule."}]},
    )  # fmt: skip


def _is_uuid(value: str) -> bool:
    try:
        uuid.UUID(value)
    except ValueError:
        return False
    return True


@requires("reconciliation.review")
@require_http_methods(["GET", "HEAD", "POST"])
def period_usage(request: HttpRequest, period_id: uuid.UUID) -> HttpResponse:
    period = _period(period_id)
    if period is None:
        return _forbidden(request)
    form = forms.NoteForm(request.POST or None, initial={"key": uuid.uuid4()})
    authority = _authority(request)
    if request.method == "POST" and form.is_valid():
        try:
            periods.post_usage(
                _ctx(request), key=form.cleaned_data["key"], period_id=period.pk,
                note=form.cleaned_data["note"],
            )  # fmt: skip
        except ClinicError as error:
            if (response := _fail(request, form, error)) is not None:
                return response
        else:
            return redirect(f"/counts/periods/{period.pk}/")
    rec = periods.compute(period)
    usage, _ = periods.usage_split(rec)
    unit = period.item.base_unit
    total = rec.figures.count_delta
    reason = ""
    if period.mode != "count_derived":
        reason = "Full-capture period: the count's differences are applied from the count."
    elif rec.applied is not None:
        reason = f"Already posted ({rec.applied.number})."
    elif rec.incomplete:
        reason = "The period is incomplete."
    elif not authority.has("stock.adjust"):
        reason = "Posting also needs permission to adjust stock."
    elif _user_id(authority) in adjustments.makers(period.closing_count):
        reason = "You entered or saved the closing count; a second person posts its usage."
    r2: dict[str, Any] = {"label": "Post"}
    if reason:
        r2["actions"] = [{"label": "Post usage", "reason": reason}]
    rows = [
        [_cell("Part", "Bill-supported usage (linked to the period's bills)"),
         _cell("Quantity", show(-usage, unit))],
        [_cell("Part", "Count correction, cause unresolved"),
         _cell("Quantity", show(total + usage, unit))],
        [_cell("Part", "Total change to stock"), _cell("Quantity", show(total, unit))],
    ]  # fmt: skip
    return _page(
        request, "period_usage", f"Post count-derived usage: {period.item}",
        urls={"UI-40": f"/counts/periods/{period.pk}/"},
        r1={"label": "Period", "facts": [["Medicine", str(period.item)],
                                         ["Implied usage", show(rec.figures.usage, unit)],
                                         ["Billed quantity", show(rec.figures.billed, unit)],
                                         ["Outcome", rec.outcome_label]]},
        r2=r2, form=None if reason else form, submit_label="Post usage",
        r3={"label": "What will be posted", "columns": ["Part", "Quantity"], "rows": rows,
            "empty_text": "Nothing to post."},
        r4={"label": "Notes", "notices": [*_lost(form, not reason),
                                          {"kind": "info", "text": NO_MONEY},
                                          {"kind": "info", "text": NOT_PROOF}]},
    )  # fmt: skip


# --- Cases (UI-43 to UI-48) -------------------------------------------------------------------


def _cause_text(case: DiscrepancyCase) -> str:
    return f"{cases.CAUSE_TEXT[case.cause]} ({case.get_cause_status_display().lower()})"


def _set_aside(case: DiscrepancyCase) -> bool:
    """The count the case was opened from was set aside (gate G05-11): annotated, not closed."""
    return CountSetAside.objects.filter(count_id=case.count_id).exists()


def _case(case_id: uuid.UUID) -> DiscrepancyCase | None:
    return DiscrepancyCase.objects.select_related("item", "owner").filter(pk=case_id).first()


def _case_facts(case: DiscrepancyCase) -> list[list[str]]:
    unit = case.item.base_unit
    return [
        ["Case", case.number],
        ["Medicine", str(case.item)],
        ["Quantity", show(case.quantity, unit)],
        ["State", cases.STATE_TEXT[case.status]],
    ]


@requires_any(*CASE_READERS)
@require_safe
def cases_list(request: HttpRequest) -> HttpResponse:
    rows = []
    now = _authority(request).at
    for case in cases.open_cases():
        quantity = show(case.quantity, case.item.base_unit)
        rows.append([
            _cell("Case", case.number, f"/cases/{case.pk}/"),
            _cell("Medicine", case.item),
            _cell("Quantity", quantity + (" (count set aside)" if _set_aside(case) else "")),
            _cell("Owner", case.owner.full_name if case.owner else "—"),
            _cell("Age", f"{(now - case.opened_at).days} days"),
        ])  # fmt: skip
    return _page(
        request, "cases", "Cases",
        r1={"label": "Open cases", "text": "Differences to follow up, with their quantity, bill "
            "and cash tracks kept apart."},
        r3={"label": "Open", "columns": ["Case", "Medicine", "Quantity", "Owner", "Age"],
            "rows": rows, "empty_text": "No open case."},
        r4={"label": "Notes", "notices": [{"kind": "info", "text": NOT_PROOF}]},
    )  # fmt: skip


@requires_any(*CASE_READERS)
@require_http_methods(["GET", "HEAD", "POST"])
def case_detail(request: HttpRequest, case_id: uuid.UUID) -> HttpResponse:
    case = _case(case_id)
    if case is None:
        return _forbidden(request)
    authority = _authority(request)
    form = forms.OwnerForm(
        request.POST or None, initial={"version": case.version, "owner": case.owner_id or ""}
    )
    owners = [
        person for person in User.objects.filter(is_active=True).order_by("full_name")
        if {"reconciliation.review", "case.close"} & effective_capabilities(
            person, mfa_verified=True, at=authority.at)
    ]  # fmt: skip
    forms.choose(form, "owner", [("", "Nobody yet"), *[(str(p.pk), p.full_name) for p in owners]])
    if request.method == "POST" and form.is_valid():
        owner = next((p for p in owners if str(p.pk) == form.cleaned_data["owner"]), None)
        try:
            cases.set_owner(authority, case.pk, form.cleaned_data["version"], owner=owner)
        except ClinicError as error:
            if (response := _fail(request, form, error)) is not None:
                return response
        else:
            return redirect(f"/cases/{case.pk}/")
    rows = [
        [_cell("When", _when(event.at)), _cell("What", event.get_kind_display()),
         _cell("Who", event.actor.full_name),
         _cell("Detail", event.recipients or event.note or "—")]
        for event in case.events.select_related("actor").order_by("at", "id")
    ]  # fmt: skip
    open_case = case.status in ("open", "in_review")
    links = [
        {"label": "Notify", "url": f"/cases/{case.pk}/notify/"},
        {"label": "Link a bill or cash record", "url": f"/cases/{case.pk}/link/"},
        {"label": "Reported cause and cash explanation", "url": f"/cases/{case.pk}/cause/"},
        {"label": "Close", "url": f"/cases/{case.pk}/close/"},
    ] if open_case else []  # fmt: skip
    links = [link for link in links if authority.has(_LINK_NEEDS[link["url"].rsplit("/", 2)[1]])]
    if case.period_id and authority.has("reconciliation.review"):
        links.append({"label": "Period reconciliation", "url": f"/counts/periods/"
                      f"{case.period_id}/"})  # fmt: skip
    may_own = open_case and authority.has("reconciliation.review")
    notices = [{"kind": "info", "text": NOT_PROOF}]
    if _set_aside(case):
        notices.insert(0, {"kind": "warn", "text": "The count this case was opened from was set "
                           "aside: its quantity may no longer stand. Follow the recount, or "
                           "close the case unexplained with the reason."})  # fmt: skip
    return _page(
        request, "case", f"Case {case.number}", last=f"Case {case.number}",
        r1={"label": "Case", "facts": [
            *_case_facts(case),
            ["Quantity track", cases.quantity_track(case)],
            ["Bill track", cases.bill_track(case)],
            ["Cash track", cases.cash_track(case)],
            ["Cause", _cause_text(case)]]},
        r2={"label": "Owner", "text": "" if may_own else (
            f"Owner: {case.owner.full_name if case.owner else 'nobody yet'}.")},
        form=form if may_own else None, submit_label="Set owner",
        r3={"label": "Events", "columns": ["When", "What", "Who", "Detail"], "rows": rows,
            "empty_text": "No event."},
        r4={"label": "Follow-up", "links": links, "notices": notices},
    )  # fmt: skip


_LINK_NEEDS: Final = {"notify": "case.notify", "link": "reference.record", "cause": "case.close",
                      "close": "case.close"}  # fmt: skip


def _case_page(
    request: HttpRequest,
    case: DiscrepancyCase,
    screen: str,
    heading: str,
    label: str,
    **context: Any,
) -> HttpResponse:
    del label  # the forest names the step; the case page is its parent
    return _page(
        request, screen, heading, urls={"UI-44": f"/cases/{case.pk}/"},
        r1={"label": "Case", "facts": _case_facts(case)},
        cancel_url=f"/cases/{case.pk}/", **context,
    )  # fmt: skip


def _open_case(request: HttpRequest, case_id: uuid.UUID) -> DiscrepancyCase | None:
    case = _case(case_id)
    if case is None or case.status not in ("open", "in_review"):
        return None
    return case


@requires("case.notify")
@require_http_methods(["GET", "HEAD", "POST"])
def case_notify(request: HttpRequest, case_id: uuid.UUID) -> HttpResponse:
    case = _open_case(request, case_id)
    if case is None:
        return _forbidden(request)
    form = forms.NotifyForm(request.POST or None, initial={"version": case.version})
    if request.method == "POST" and form.is_valid():
        try:
            cases.notify(
                _authority(request), case.pk, form.cleaned_data["version"],
                recipients=form.cleaned_data["recipients"], note=form.cleaned_data["note"],
            )  # fmt: skip
        except ClinicError as error:
            if (response := _fail(request, form, error)) is not None:
                return response
        else:
            return redirect(f"/cases/{case.pk}/")
    return _case_page(
        request, case, "case_notify", f"Notify: case {case.number}", "Notify",
        r2={"label": "Who was told"}, form=form, submit_label="Record",
        r4={"label": "Note", "notices": [{"kind": "info", "text":
            "This records who was told, in the application only. No message, e-mail or SMS "
            "is sent."}]},
    )  # fmt: skip


def _document_by_number(authority: Authority, number: str) -> PostedDocument | None:
    document = PostedDocument.objects.filter(number=number.strip().upper()).first()
    if document is None or not can_view(authority, document):
        return None
    return document


# The link screen is a child of the case page: reference.record alone does not open a case.
@requires_any(("reference.record", "case.notify"), ("reference.record", "case.close"))
@require_http_methods(["GET", "HEAD", "POST"])
def case_link(request: HttpRequest, case_id: uuid.UUID) -> HttpResponse:
    case = _open_case(request, case_id)
    if case is None:
        return _forbidden(request)
    authority = _authority(request)
    form = forms.LinkForm(request.POST or None, initial={"version": case.version})
    lines = (
        references.alive_lines()
        .filter(item_id=case.item_id, bill__bill_type="missing_medicine")
        .select_related("bill")
        .order_by("bill__bill_date")
    )
    forms.choose(form, "bill_line", [("", "—"), *[
        (str(line.pk), f"{line.bill.book} {line.bill.number} ({line.bill.bill_date}), "
         f"{show(line.quantity, case.item.base_unit)}") for line in lines]])  # fmt: skip
    if request.method == "POST" and form.is_valid():
        data = form.cleaned_data
        try:
            if data["kind"] == "bill":
                if not data["bill_line"]:
                    raise ClinicError(ErrorCode.INVALID_VALUE, "Choose the bill line.",
                                      field_errors={"bill_line": ["Required."]})  # fmt: skip
                cases.link_bill(authority, case.pk, data["version"],
                                bill_line_id=data["bill_line"])  # fmt: skip
            elif data["kind"] == "cash":
                document = _document_by_number(authority, data["document"])
                if document is None:
                    raise ClinicError(ErrorCode.INVALID_VALUE, "No cash record with that number "
                                      "is visible to you.",
                                      field_errors={"document": ["Not found."]})  # fmt: skip
                cases.link_cash(authority, case.pk, data["version"], document_id=document.pk)
            else:
                cases.set_bill_track(authority, case.pk, data["version"], track=data["kind"],
                                     note=data["note"])  # fmt: skip
        except ClinicError as error:
            if (response := _fail(request, form, error)) is not None:
                return response
        else:
            return redirect(f"/cases/{case.pk}/")
    return _case_page(
        request, case, "case_link", f"Link: case {case.number}", "Link",
        r2={"label": "Bill track or cash record"}, form=form, submit_label="Record",
        r4={"label": "Note", "notices": [{"kind": "info", "text": NOT_PROOF}]},
    )  # fmt: skip


@requires("case.close")
@require_http_methods(["GET", "HEAD", "POST"])
def case_cause(request: HttpRequest, case_id: uuid.UUID) -> HttpResponse:
    case = _open_case(request, case_id)
    if case is None:
        return _forbidden(request)
    authority = _authority(request)
    shown = case.evidence_document  # filled in only if this person may see it (gate G05-19)
    form = forms.CauseForm(request.POST or None, initial={
        "version": case.version, "cause": case.cause, "cash_explanation": case.cash_explanation,
        "note": case.cause_note,
        "evidence": shown.number if shown and can_view(authority, shown) else ""})  # fmt: skip
    if request.method == "POST" and form.is_valid():
        data = form.cleaned_data
        try:
            evidence = None
            if data["evidence"]:
                evidence = _document_by_number(authority, data["evidence"])
                if evidence is None:
                    raise ClinicError(ErrorCode.INVALID_VALUE, "No posted document with that "
                                      "number is visible to you.",
                                      field_errors={"evidence": ["Not found."]})  # fmt: skip
            hidden_kept = (
                not data["evidence"] and shown is not None and not can_view(authority, shown)
            )
            unchanged = (
                data["cause"],
                data["note"],
                case.evidence_document_id if hidden_kept else (evidence.pk if evidence else None),
            ) == (case.cause, case.cause_note, case.evidence_document_id)
            with transaction.atomic():  # both changes or neither
                version = data["version"]
                if not unchanged:
                    version = cases.record_cause(
                        authority,
                        case.pk,
                        version,
                        cause=data["cause"],
                        note=data["note"],
                        evidence_id=evidence.pk
                        if evidence
                        else (case.evidence_document_id if hidden_kept else None),
                    ).version
                if data["cash_explanation"] and data["cash_explanation"] != case.cash_explanation:
                    cases.report_cash(authority, case.pk, version,
                                      explanation=data["cash_explanation"])  # fmt: skip
        except ClinicError as error:
            if (response := _fail(request, form, error)) is not None:
                return response
        else:
            return redirect(f"/cases/{case.pk}/")
    return _case_page(
        request, case, "case_cause", f"Cause: case {case.number}", "Cause",
        r2={"label": "Reported cause and cash explanation"}, form=form, submit_label="Record",
        r4={"label": "Note", "notices": [{"kind": "info", "text":
            "A cause is reported until a posted document that shows it is linked; only then is "
            "it supported. A cash explanation stays reported until a cash record is linked."}]},
    )  # fmt: skip


@requires("case.close")
@require_http_methods(["GET", "HEAD", "POST"])
def case_close(request: HttpRequest, case_id: uuid.UUID) -> HttpResponse:
    case = _open_case(request, case_id)
    if case is None:
        return _forbidden(request)
    form = forms.CloseForm(request.POST or None, initial={"version": case.version})
    if request.method == "POST" and form.is_valid():
        try:
            cases.close(
                _authority(request), case.pk, form.cleaned_data["version"],
                outcome=form.cleaned_data["outcome"], reason=form.cleaned_data["reason"],
            )  # fmt: skip
        except ClinicError as error:
            if (response := _fail(request, form, error)) is not None:
                return response
        else:
            return redirect(f"/cases/{case.pk}/")
    rows = [
        [_cell("Track", "Quantity"), _cell("Disposition", cases.quantity_track(case))],
        [_cell("Track", "Bill"), _cell("Disposition", cases.bill_track(case))],
        [_cell("Track", "Cash"), _cell("Disposition", cases.cash_track(case))],
        [_cell("Track", "Cause"), _cell("Disposition", _cause_text(case))],
    ]  # fmt: skip
    return _case_page(
        request, case, "case_close", f"Close: case {case.number}", "Close",
        r2={"label": "Close"}, form=form, submit_label="Close case",
        r3={"label": "Tracks", "columns": ["Track", "Disposition"], "rows": rows,
            "empty_text": "No track."},
        r4={"label": "Closure rule", "notices": [{"kind": "info", "text":
            "Resolved needs a supported cause. A linked bill or cash record alone does not "
            "resolve a case; close it unexplained with a reason instead."}]},
    )  # fmt: skip


# --- Expiry or damage adjustment (UI-13) and its review ---------------------------------------


def _holdings() -> list[tuple[str, str]]:
    rows = (
        StockBalance.objects.filter(quantity__gt=0)
        .select_related("batch", "batch__item", "location")
        .order_by("batch__item__name_key", "batch__lot")
    )
    return [
        (f"{row.batch_id}:{row.location_id}",
         f"{row.batch.item} {_holding_text(row.batch, row.location)} "
         f"({show(row.quantity, row.batch.item.base_unit)})")
        for row in rows
    ]  # fmt: skip


@requires("stock.adjust")
@require_http_methods(["GET", "HEAD", "POST"])
def adjust_new(request: HttpRequest) -> HttpResponse:
    form = forms.AdjustmentForm(request.POST or None)
    forms.choose(form, "holding", _holdings())
    authority = _authority(request)
    if request.method == "POST" and form.is_valid():
        batch_id, _, location_id = form.cleaned_data["holding"].partition(":")
        try:
            draft = adjustments.prepare(
                authority, reason=form.cleaned_data["reason"],
                batch=Batch.objects.select_related("item").get(pk=batch_id),
                location=Location.objects.get(pk=location_id),
                quantity=form.cleaned_data["quantity"], evidence=form.cleaned_data["evidence"],
            )  # fmt: skip
        except ClinicError as error:
            if (response := _fail(request, form, error)) is not None:
                return response
        else:
            return redirect(f"/stock/adjust/{draft.pk}/")
    waiting = list(AdjustmentDraft.objects.filter(status="draft").select_related(
        "batch", "batch__item", "created_by").order_by("created_at")[:REVIEW_QUEUE])  # fmt: skip
    links = [
        {"label": f"Review: {REASON_TEXT[d.reason_code]}, {d.batch.item} "
         f"{show(d.quantity, d.batch.item.base_unit)} by {d.created_by.full_name}",
         "url": f"/stock/adjust/{d.pk}/"}
        for d in waiting
    ]  # fmt: skip
    notices = [{"kind": "info", "text": NO_MONEY}]
    if len(waiting) == REVIEW_QUEUE:
        notices.insert(0, {"kind": "info", "text": f"Showing the {REVIEW_QUEUE} oldest waiting "
                           "for review; more are waiting."})  # fmt: skip
    return _page(
        request, "adjust", "Expiry or damage adjustment",
        r1={"label": "Removal outside a count", "text": "For expired stock disposed of, damage "
            "found after acceptance, or another approved removal. A supplier return is "
            "dispatched as a return; a count difference is applied from its count."},
        r2={"label": "Prepare"}, form=form, submit_label="Save for review",
        r4={"label": "Waiting for review", "links": links, "notices": notices},
    )  # fmt: skip


@requires("stock.adjust")
@require_http_methods(["GET", "HEAD", "POST"])
def adjust_review(request: HttpRequest, draft_id: uuid.UUID) -> HttpResponse:
    draft = AdjustmentDraft.objects.select_related(
        "batch", "batch__item", "location", "created_by", "posted_document"
    ).filter(pk=draft_id).first()  # fmt: skip
    if draft is None or draft.status == "abandoned":
        return _forbidden(request)
    authority = _authority(request)
    form = forms.ReviewForm(request.POST or None,
                            initial={"key": uuid.uuid4(), "version": draft.version})  # fmt: skip
    if request.method == "POST" and form.is_valid() and draft.status == "draft":
        try:
            adjustments.post(
                _ctx(request), key=form.cleaned_data["key"], draft_id=draft.pk,
                version=form.cleaned_data["version"],
            )  # fmt: skip
        except ClinicError as error:
            if (response := _fail(request, form, error)) is not None:
                return response
        else:
            return redirect(f"/stock/adjust/{draft.pk}/")
    unit = draft.batch.item.base_unit
    r2: dict[str, Any] = {"label": "Review"}
    r2_form = None
    if draft.status == "posted" and draft.posted_document is not None:
        r2["text"] = f"Posted {draft.posted_document.number}."
    elif draft.created_by_id == _user_id(authority):
        r2["actions"] = [{"label": "Post", "reason": "You prepared it; a second person posts."}]
    else:
        r2["text"] = "Post removes the quantity from this batch at this location."
        r2_form = form
    return _page(
        request, "adjust_review", "Review adjustment", anchor="UI-13", tail="Review",
        r1={"label": "Adjustment", "facts": [
            ["Reason", REASON_TEXT[draft.reason_code]],
            ["Batch", f"{draft.batch.item} {_holding_text(draft.batch, draft.location)}"],
            ["Quantity removed", show(draft.quantity, unit)],
            ["Evidence", draft.evidence],
            ["Prepared by", draft.created_by.full_name]]},
        r2=r2, form=r2_form, submit_label="Post",
        r4={"label": "Note", "notices": [*_lost(form, r2_form is not None),
                                         {"kind": "info", "text": NO_MONEY}]},
    )  # fmt: skip


# --- Item mode and variance review level (UI-66) ----------------------------------------------


@requires("clinic.configure")
@require_http_methods(["GET", "HEAD", "POST"])
def item_mode(request: HttpRequest) -> HttpResponse:
    items = list(Item.objects.filter(is_active=True).order_by("name_key"))
    # ?item= opens one medicine with the values this person sees, so a change made meanwhile by
    # someone else is a VERSION_CONFLICT instead of a silent overwrite.
    chosen = next((i for i in items if str(i.pk) == request.GET.get("item")), None)
    initial: dict[str, str] = {}
    if chosen is not None:
        initial = {
            "item": str(chosen.pk), "mode": chosen.reconciliation_mode,
            "variance_review_level": "" if chosen.variance_review_level is None
            else show(chosen.variance_review_level),
            "expected": f"{chosen.reconciliation_mode}|"
            f"{'' if chosen.variance_review_level is None else chosen.variance_review_level}",
        }  # fmt: skip
    form = forms.ItemModeForm(request.POST or None, initial=initial)
    forms.choose(form, "item", [(str(item.pk), str(item)) for item in items])
    if request.method == "POST" and form.is_valid():
        item = next(i for i in items if str(i.pk) == form.cleaned_data["item"])
        expected_mode, _, expected_level = (form.cleaned_data["expected"] or "|").partition("|")
        try:
            modes.set_item_mode(
                _authority(request), item.pk, mode=form.cleaned_data["mode"],
                level=form.cleaned_data["variance_review_level"], expected_mode=expected_mode,
                expected_level=expected_level or None,
            )  # fmt: skip
        except ClinicError as error:
            if (response := _fail(request, form, error)) is not None:
                return response
        else:
            return redirect("/settings/item-mode/")
    links = [
        {"label": f"{item}: "
         + MODE_TEXT.get(item.reconciliation_mode, "Clinic default")
         + ("" if item.variance_review_level is None
            else f", variance review level {show(item.variance_review_level)}"),
         "url": f"/settings/item-mode/?item={item.pk}"}
        for item in items if item.reconciliation_mode or item.variance_review_level is not None
    ]  # fmt: skip
    return _page(
        request, "item_mode", "Item mode and variance review level",
        r1={"label": "Mode", "text": "Full capture posts each issue with its bill; count-derived "
            "checks the period's bills against counts. A change takes effect at the medicine's "
            "next count, so each period keeps one mode; for a medicine not yet counted, it "
            "applies at the counter at once. Clinic default: "
            f"{MODE_TEXT[current_mode()]}."},
        r2={"label": "Set"}, form=form, submit_label="Save",
        r4={"label": "Set per medicine (open one to change it)", "links": links,
            "notices": [] if links else [{"kind": "info", "text": "No medicine has its own "
                                          "mode or variance review level."}]},
    )  # fmt: skip
