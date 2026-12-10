"""S10 import screens: UI-68 "Import (staged)" under Settings (R1 batch, R2 steps and fields,
R3 staged rows, R4 exceptions before approval), plus proposed pages for a new mapping, one row's
decision, the approval step, the reconciliation sheet, the source ledger and the cutover.

Every screen is one ``imports/screen.html`` page in the four-region budget, registered in
``clinic.ui.screens.SCREENS``; ``_page`` refuses to render regions other than the registered
ones. Routes carry the interim guard ``clinic.configure`` (PROPOSED ``import.stage`` and
``import.approve``, GU-12); the services check their own capabilities again, including the
target's reading capabilities, so a pay batch is hidden without payroll.read and a salary-paying
account's row without cash.full. Nothing here invents a cost or a balance: a blank cost stays
unknown, a blank balance is an exception.

Recovery: approve, post and cutover carry a key in a hidden field, generated when the page is
drawn, so a resubmitted page replays the first outcome instead of posting twice.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any, Final

from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.http import require_http_methods, require_safe

from clinic.finance import ledger as finance_ledger
from clinic.identity.permissions import Authority, error_response, requires
from clinic.imports import cutover, forms, mapping, openings, staging
from clinic.imports.models import GROUPS, ROW_STATES, STAGES, TARGETS, StagedBatch, StagedRow
from clinic.operations import realdata
from clinic.operations.kernel import CommandContext
from clinic.purchasing.models import Supplier
from clinic.shared.errors import ClinicError, ErrorCode
from clinic.shared.text import normalize_text
from clinic.ui import forest
from clinic.ui.responses import request_id
from clinic.ui.screens import BY_KEY

GUARD: Final = "clinic.configure"  # interim for import.stage / import.approve (GU-12)
HOME: Final = "/settings/import/"
NOT_VISIBLE: Final = "You cannot perform or view this."
TARGET_TEXT: Final = dict(TARGETS)
STAGE_TEXT: Final = dict(STAGES)
STATE_TEXT: Final = dict(ROW_STATES)
GROUP_TEXT: Final = dict(GROUPS)
SYNTHETIC: Final = (
    "Synthetic SYN- files only: no real register is read until the clinic confirms which "
    "registers exist, their form, the cutover date and who signs."
)
REAL_AUTHORIZED: Final = (
    "Real opening files are authorized ({by}, {at}): labels, headers, file names and typed "
    "texts need not carry SYN. Every other rule applies as before: the blind control sheet, two "
    "persons, the first-record and cutoff rules, the restricted pay and cash handling, and the "
    "size and formula limits."
)
# The opening cutoff guards are built (D10-40); this says what they leave open (G10-20).
NOT_GUARDED: Final = (
    "Guarded: cash and pay dated on or before an opening's cutoff are refused, and opening "
    "unpaid pay shares one cutoff with the openings of the accounts that pay salaries. Opening "
    "stock is the shelf at the end of its cutoff day and is approved and posted only after that "
    "day: an issue, delivery, return or adjustment dated on or before the cutoff, happening on "
    "it, or entered by then, is refused. From submission until the batch posts, is withdrawn "
    "or is abandoned (by its preparer, or by a second person who may approve and post it), "
    "its medicines' stock postings and counts wait for it; a batch nobody approves or posts "
    "holds them without end, and only its preparer or such a second person releases it. "
    "Movements of the cutoff day after the paper count belong on the count sheet, not here; "
    "submit the batch before the first "
    "stock movement after the cutoff day, or a medicine moved before that cannot be opened by "
    "import. Anything after the cutoff day is entered once the import has posted, with its "
    "own time. A reversed stock opening is not imported again: the medicine is counted and "
    "the count's differences applied instead. Still open: the pay payment screen does not offer "
    "opening unpaid pay yet; an adjustment records the time it is entered, so one entered after "
    "the cutoff day for something that happened on it is not caught, nor a delivery given a "
    "later delivery date than the true one; and the database's own pay "
    "and stock checks take no lock. Real data still waits for the owner's authorization."
)
BLIND: Final = (
    "The rows and their figures are shown to a second person only after approval, so the "
    "control sheet is entered without seeing the file."
)
SUPPLIER_KINDS: Final = frozenset({"payable", "advance", "credit"})
BATCHES_SHOWN: Final = 50
LEDGER_SHOWN: Final = 200
NO_INVENTION: Final = (
    "A missing cost stays unknown and a missing balance is an exception: nothing here fills "
    "them in."
)
ROWS_SHOWN: Final = 60


def _authority(request: HttpRequest) -> Authority:
    return request.authority  # type: ignore[attr-defined, no-any-return]


def _ctx(request: HttpRequest) -> CommandContext:
    return CommandContext(_authority(request), request_id=request_id(request))


def _page(
    request: HttpRequest,
    screen: str,
    heading: str,
    *,
    last: str = "",
    urls: dict[str, str] | None = None,
    **context: Any,
) -> HttpResponse:
    drawn = tuple(slot for slot in ("R1", "R2", "R3", "R4") if context.get(slot.lower()))
    if drawn != BY_KEY[screen].regions:
        raise RuntimeError(f"{screen} would draw {drawn}, registered {BY_KEY[screen].regions}.")
    authority = _authority(request)
    crumbs = forest.breadcrumb("UI-68", urls=urls, capabilities=authority.capabilities)
    if screen != "imports" and crumbs:
        crumbs[-1] = {"label": crumbs[-1]["label"], "url": HOME}
        crumbs.append({"label": last or heading})
    return render(
        request, "imports/screen.html", {"heading": heading, "breadcrumb": crumbs, **context}
    )


def _forbidden(request: HttpRequest) -> HttpResponse:
    return error_response(request, ClinicError(ErrorCode.FORBIDDEN, NOT_VISIBLE))


def rule_text() -> str:
    """Which rule applies to opening files now: D10-05 (synthetic only) unless the owner has
    authorized real opening files from the server console (D11-18)."""
    state = next(s for s in realdata.states() if s.scope == realdata.OPENING_IMPORTS)
    if not state.on or state.latest is None:
        return SYNTHETIC
    return REAL_AUTHORIZED.format(by=state.latest.authorized_by, at=_when(state.latest.at))


def _cell(label: str, text: object, url: str = "") -> dict[str, str]:
    return {"label": label, "text": str(text), "url": url}


def _when(moment: Any) -> str:
    if isinstance(moment, str):
        moment = datetime.fromisoformat(moment) if moment else None
    return "" if moment is None else f"{timezone.localtime(moment):%Y-%m-%d %H:%M}"


def _page_of(request: HttpRequest, total: int, size: int) -> tuple[int, int]:
    """The 1-based page asked for (clamped) and its first index."""
    try:
        number = int(request.GET.get("page", "1"))
    except ValueError:
        number = 1
    last = max(1, -(-total // size))
    number = min(max(number, 1), last)
    return number, (number - 1) * size


def _paged(
    request: HttpRequest, base: str, total: int, size: int, what: str
) -> tuple[slice, dict[str, Any]]:
    """The slice to show and R3's caption and links: never a silent truncation (G10-10)."""
    number, first = _page_of(request, total, size)
    extra: dict[str, Any] = {}
    if total > size:
        shown_to = min(first + size, total)
        extra["caption"] = f"Showing {what} {first + 1} to {shown_to} of {total}."
        links = []
        if number > 1:
            links.append({"label": "Previous page", "url": f"{base}?page={number - 1}"})
        if shown_to < total:
            links.append({"label": "Next page", "url": f"{base}?page={number + 1}"})
        extra["links"] = links
    return slice(first, first + size), extra


def _mine(authority: Authority, batch: StagedBatch) -> bool:
    return authority.user is not None and batch.created_by_id == authority.user.pk


def _blind(authority: Authority, batch: StagedBatch) -> bool:
    """A second person sees no figure, count or cell of a file that was never approved,
    whatever its status: an abandoned batch stays blind, or its figures could be copied into
    the approval of the same file staged again (G10-05, gate round 2)."""
    return not _mine(authority, batch) and batch.approval_document_id is None


def _money(minor: int) -> str:
    currency = finance_ledger.ledger_currency()
    return f"{Decimal(minor).scaleb(-currency.exponent):.{currency.exponent}f} {currency.code}"


def _fail(form: Any, error: ClinicError) -> None:
    placed = False
    for name, messages in (error.field_errors or {}).items():
        if name in form.fields and not form.fields[name].widget.is_hidden:
            for message in messages if isinstance(messages, list) else [messages]:
                form.add_error(name, message)
            placed = True
    if not placed:
        form.add_error(None, error.message)


def _batch_url(batch: StagedBatch) -> str:
    return f"{HOME}{batch.pk}/"


def _dry_run_text(authority: Authority, batch: StagedBatch) -> str:
    """The dry run, shown to the preparer and after approval; the reviewer enters the control
    sheet's figures before seeing it, so the approval cannot be copied from the file."""
    if _blind(authority, batch):
        return "Dry run hidden until approved: enter the control sheet's figures to approve."
    return "Dry run: " + "; ".join(f"{k} {v}" for k, v in _dry_run_facts(authority, batch))


def _dry_run_facts(authority: Authority, batch: StagedBatch) -> list[list[str]]:
    totals = staging.dry_run(batch)
    label = "Rows kept as source only" if batch.target == "history" else "Rows that would post"
    facts = [[label, str(totals["rows"])]]
    if "amount_minor" in totals:
        facts.append(["Total amount", _money(totals["amount_minor"])])
    for name in ("by_kind", "by_supplier", "by_account"):
        for part, minor in totals.get(name, {}).items():
            facts.append([f"Of which {part}", _money(minor)])
    for sku, quantity in totals.get("quantities", {}).items():
        facts.append([f"Quantity {sku}", quantity])
    # The value is shown to whoever may read the batch's cost cells (D10-39).
    if "value_minor" in totals:
        facts.append(["Value of rows with a known cost", _money(totals["value_minor"])])
    if totals.get("unknown_cost_rows"):
        facts.append(["Rows with unknown cost", str(totals["unknown_cost_rows"])])
    return facts


# --- UI-68: the import home ------------------------------------------------------------------


@requires(GUARD)
@require_http_methods(["GET", "HEAD", "POST"])
def home(request: HttpRequest) -> HttpResponse:
    """UI-68: stage a file (R2), the batches this person may see (R3), what is still open (R4)."""
    authority = _authority(request)
    choices = [
        (str(m.pk), f"{m.label}: {TARGET_TEXT[m.target]}")
        for m in staging.latest_mappings(authority)
    ]
    form = forms.StageForm(request.POST or None, request.FILES or None)
    forms.choose(form, "mapping", [("", "Choose a mapping"), *choices])
    if request.method == "POST" and form.is_valid():
        upload = form.cleaned_data["file"]
        content = upload.read(mapping.MAX_BYTES + 1)
        try:
            batch = staging.stage(
                authority,
                mapping_id=form.cleaned_data["mapping"],
                content=content,
                name=upload.name or "file.csv",
                cutoff_date=form.cleaned_data["cutoff_date"],
            )
        except ClinicError as error:
            if error.code is ErrorCode.FORBIDDEN:
                return error_response(request, error)
            _fail(form, error)
        else:
            return redirect(_batch_url(batch))
    batches = staging.visible_batches(authority)
    open_count = sum(1 for b in batches if b.status == "draft")
    window, paging = _paged(request, HOME, len(batches), BATCHES_SHOWN, "batches")
    rows = [
        [
            _cell("Batch", b.source_name, _batch_url(b)),
            _cell("Holds", TARGET_TEXT[b.target]),
            _cell("Cutoff", b.cutoff_date),
            _cell(
                "State",
                "posted"
                if b.status == "posted"
                else "abandoned"
                if b.status == "abandoned"
                else STAGE_TEXT[b.stage],
            ),
        ]
        for b in batches[window]
    ]
    return _page(
        request,
        "imports",
        "Import (staged)",
        r1={
            "label": "Batches",
            "facts": [
                ["Batches you can see", str(len(batches))],
                ["Still open", str(open_count)],
                ["Cutovers", str(len(cutover.cutovers(authority)))],
            ],
        },
        r2={
            "label": "Stage a file",
            "text": "Step 1 of 5: stage. Then validate, decide each "
            "exception, submit for a second person's approval, and post.",
        },
        form=form,
        multipart=True,
        submit_label="Stage the file",
        r3={
            "label": "Staged batches",
            "columns": ["Batch", "Holds", "Cutoff", "State"],
            "rows": rows,
            "empty_text": "No batch yet.",
            **paging,
        },
        r4={
            "label": "Before approval",
            "notices": [
                {"kind": "info", "text": rule_text()},
                {"kind": "info", "text": NO_INVENTION},
            ],
            "links": [
                {"label": "New column mapping", "url": f"{HOME}mappings/new/"},
                {"label": "Source ledger", "url": f"{HOME}source-ledger/"},
                {"label": "Cutover", "url": f"{HOME}cutover/"},
            ],
        },
    )


@requires(GUARD)
@require_http_methods(["GET", "HEAD", "POST"])
def mapping_new(request: HttpRequest) -> HttpResponse:
    authority = _authority(request)
    form = forms.MappingForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        try:
            staging.create_mapping(
                authority,
                source_form=(
                    "SYN mapping entered on the import screen"
                    if staging.synthetic_only()
                    or staging.SOURCE_CODE.match(form.cleaned_data["source_code"])
                    else "Mapping entered on the import screen"
                ),
                **form.cleaned_data,
            )
        except ClinicError as error:
            if error.code is ErrorCode.FORBIDDEN:
                return error_response(request, error)
            _fail(form, error)
        else:
            return redirect(HOME)
    fields = "; ".join(
        f"{target}: {', '.join(mapping.headers_of(target))}" for target, _ in TARGETS
    )
    return _page(
        request,
        "import_mapping",
        "New column mapping",
        r1={
            "label": "Mapping",
            "text": "A mapping is fixed once made; a changed file layout "
            "gets the next version of its source code.",
        },
        r2={"label": "Columns"},
        form=form,
        submit_label="Save the mapping",
        cancel_url=HOME,
        r4={"label": "Fields by kind of file", "notices": [{"kind": "info", "text": fields}]},
    )


# --- one batch -------------------------------------------------------------------------------


def _load(request: HttpRequest, batch_id: uuid.UUID) -> StagedBatch | None:
    try:
        batch = staging.batch_for(_authority(request), batch_id)
    except ClinicError:
        return None
    if openings.salary_rows(batch) and not _authority(request).has("cash.full"):
        return None
    return batch


def _actions(authority: Authority, batch: StagedBatch) -> tuple[list[dict[str, Any]], list[Any]]:
    """R2's small forms for this person and stage, and why others are unavailable."""
    mine = _mine(authority, batch)
    url = _batch_url(batch)
    forms_: list[dict[str, Any]] = []
    actions: list[dict[str, str]] = []
    version = [("version", str(batch.version))]
    if batch.status != "draft":
        return forms_, actions
    # Approve and Post are offered only to a holder of every capability they need (G10-14).
    able = authority.has(*openings.capabilities_for(batch))
    missing = "you do not hold every permission this batch's approval and posting need"
    if mine and batch.stage in ("staged", "validated"):
        forms_.append({"action": url, "fields": version, "value": "validate", "label": "Validate"})
        if batch.stage == "validated":
            forms_.append(
                {
                    "action": url,
                    "fields": version,
                    "value": "submit",
                    "label": "Submit for approval",
                }
            )
    if mine and batch.stage == "submitted":
        forms_.append(
            {
                "action": url,
                "fields": version,
                "value": "withdraw",
                "label": "Withdraw to change it",
            }
        )
    if mine and batch.stage == "approved" and batch.sheet:
        actions.append({"label": "Read the signed reconciliation sheet", "url": f"{url}sheet/"})
    if not mine and batch.stage == "submitted" and not able:
        actions.append({"label": "Approve against the control sheet", "reason": missing})
    if not mine and batch.stage == "approved" and not able:
        actions.append({"label": "Post the openings", "reason": missing})
    if not mine and batch.stage == "submitted" and able:
        actions.append({"label": "Approve against the control sheet", "url": f"{url}approve/"})
    if not mine and batch.stage == "approved" and able:
        forms_.append(
            {
                "action": url,
                "fields": [*version, ("key", str(uuid.uuid4()))],
                "value": "post",
                "label": "Post the openings",
            }
        )
    if mine and batch.stage in ("submitted", "approved"):
        actions.append(
            {
                "label": "Approve or post",
                "reason": "a second person approves and posts what you staged",
            }
        )
    if mine or staging.may_abandon_held(authority, batch):
        # A second person may abandon a waiting stock batch, so its hold never outlasts its
        # preparer (RS-1).
        actions.append({"label": "Abandon this batch", "url": f"{url}abandon/", "secondary": "1"})
    return forms_, actions


@requires(GUARD)
@require_http_methods(["GET", "HEAD", "POST"])
def batch(request: HttpRequest, batch_id: uuid.UUID) -> HttpResponse:
    """UI-68 for one batch: its facts (R1), the next step (R2), its rows (R3), its exceptions."""
    authority = _authority(request)
    found = _load(request, batch_id)
    if found is None:
        return _forbidden(request)
    notices: list[dict[str, str]] = []
    if request.method == "POST":
        action = request.POST.get("action", "")
        try:
            version = int(request.POST.get("version", "0"))
            if action == "validate":
                staging.validate(authority, found.pk, version)
            elif action == "submit":
                staging.submit(authority, found.pk, version)
            elif action == "withdraw":
                staging.withdraw(authority, found.pk, version)
            elif action == "post":
                openings.post(
                    _ctx(request),
                    key=request.POST.get("key", ""),
                    batch_id=found.pk,
                    version=version,
                )
            else:
                raise ClinicError(ErrorCode.INVALID_VALUE, "Choose a step.")
        except (ClinicError, ValueError) as error:
            if isinstance(error, ClinicError) and error.code is ErrorCode.FORBIDDEN:
                return error_response(request, error)
            text = error.message if isinstance(error, ClinicError) else "Reload the page."
            notices.append({"kind": "error", "text": text})
        else:
            return redirect(_batch_url(found))
        found = _load(request, batch_id) or found
    blind = _blind(authority, found)
    rows = [] if blind else staging.rows_of(found)
    by_state: dict[str, int] = {}
    for row in rows:
        by_state[row.state] = by_state.get(row.state, 0) + 1
    state = (
        "posted"
        if found.status == "posted"
        else "abandoned"
        if found.status == "abandoned"
        else STAGE_TEXT[found.stage]
    )
    facts = [
        ["State", state],
        ["Holds", TARGET_TEXT[found.target]],
        ["File", found.source_name],
        ["SHA-256", found.source_sha256[:16] + "…"],
        ["Mapping", found.mapping_version],
        ["Cutoff", str(found.cutoff_date)],
        ["Staged", _when(found.created_at)],
        *[[STATE_TEXT[k].capitalize(), str(v)] for k, v in sorted(by_state.items())],
    ]
    small, actions = _actions(authority, found)
    url = _batch_url(found)
    window, paging = _paged(request, url, len(rows), ROWS_SHOWN, "rows")
    table = [
        [
            _cell("Row", row.row_number, f"{url}rows/{row.row_number}/"),
            _cell("Source id", row.source_id),
            _cell("State", STATE_TEXT[row.state]),
            _cell(
                "Detail",
                "; ".join([*row.errors, row.mapped.get("notes", "")]).strip("; ")
                or row.mapped.get("item_label", row.mapped.get("supplier_label", "")),
            ),
        ]
        for row in rows[window]
    ]
    report = [] if blind else staging.exception_report(found)
    blocking = [line for line in report if line.state in staging.BLOCKING]
    links = [{"label": "Reconciliation sheet", "url": f"{url}sheet/"}] if found.sheet else []
    if blind:
        notices.append({"kind": "info", "text": BLIND})
    elif blocking:
        notices.append(
            {
                "kind": "warn",
                "text": f"{len(blocking)} row(s) are rejected or "
                "unresolved: map or exclude each one before submitting.",
            }
        )
        # Every blocking row, not only those on this page of R3 (G10-10).
        links = [
            *(
                {
                    "label": f"Row {line.row_number} ({STATE_TEXT[line.state]})",
                    "url": f"{url}rows/{line.row_number}/",
                }
                for line in blocking
            ),
            *links,
        ]
    elif found.status == "draft":
        notices.append(
            {
                "kind": "info",
                "text": "Every row is valid, source-only, a repeat or consciously excluded.",
            }
        )
    return _page(
        request,
        "import_batch",
        f"Import {found.source_name}",
        last=found.source_name,
        r1={"label": "Batch", "facts": facts},
        r2={
            "label": "Next step",
            "text": _dry_run_text(authority, found),
            "forms": small,
            "actions": actions,
        },
        r3={
            "label": "Staged rows",
            "columns": ["Row", "Source id", "State", "Detail"],
            "rows": table,
            "empty_text": BLIND if blind else "No rows.",
            **paging,
        },
        r4={
            "label": "Exceptions before approval",
            "notices": [
                *notices,
                {"kind": "info", "text": rule_text()},
                {"kind": "info", "text": NO_INVENTION},
            ],
            "links": links,
        },
    )


@requires(GUARD)
@require_http_methods(["GET", "HEAD", "POST"])
def row(request: HttpRequest, batch_id: uuid.UUID, number: int) -> HttpResponse:
    """One staged row: its source cells (R1), a decision (R2), its errors (R4)."""
    authority = _authority(request)
    found = _load(request, batch_id)
    staged = (
        StagedRow.objects.filter(batch_id=found.pk, row_number=number).first() if found else None
    )
    if found is None or staged is None or _blind(authority, found):
        # A second person sees no raw cell before approval (G10-05).
        return _forbidden(request)
    form = forms.DecideForm(request.POST or None, initial={"version": found.version})
    candidates = staging.candidates_of(staged)
    choices = [("", "—"), *[(str(c.pk), f"{c.sku} {c}") for c in candidates]]
    if found.target == "supplier" and staged.state == "unresolved":
        choices = [
            ("", "—"),
            *[(str(s.pk), s.name) for s in Supplier.objects.order_by("name")],
        ]
    forms.choose(form, "choice", choices)
    if request.method == "POST" and form.is_valid():
        chosen = form.cleaned_data["choice"]
        try:
            staging.decide(
                authority,
                found.pk,
                form.cleaned_data["version"],
                row_number=number,
                item_id=chosen if found.target == "stock" else "",
                supplier_id=chosen if found.target == "supplier" else "",
                exclude_reason=form.cleaned_data["exclude_reason"],
            )
        except ClinicError as error:
            if error.code is ErrorCode.FORBIDDEN:
                return error_response(request, error)
            _fail(form, error)
        else:
            return redirect(_batch_url(found))
    facts = [[header, value] for header, value in staged.data.items()]
    notices = [{"kind": "error", "text": text} for text in staged.errors]
    if staged.mapped.get("notes"):
        notices.append({"kind": "info", "text": staged.mapped["notes"]})
    if not notices:
        notices.append({"kind": "info", "text": f"State: {STATE_TEXT[staged.state]}."})
    return _page(
        request,
        "import_row",
        f"Row {number}",
        last=f"Row {number}",
        r1={"label": f"Row {number} as in the file ({staged.source_id})", "facts": facts},
        r2={
            "label": "Decision",
            "text": "Map an unresolved match to one listed candidate, or "
            "exclude the row with a reason. A rejected value stays rejected.",
        },
        form=form,
        submit_label="Record the decision",
        cancel_url=_batch_url(found),
        r4={"label": "Errors and notes", "notices": notices},
    )


def _control_from(batch: StagedBatch, rows: int, text: str) -> dict[str, Any]:
    control: dict[str, Any] = {"rows": rows}
    cleaned = text.strip()
    if batch.target == "stock":
        quantities = {}
        for line in cleaned.splitlines():
            sku, sep, quantity = line.partition("=")
            if line.strip() and not sep:
                raise ClinicError(
                    ErrorCode.INVALID_VALUE,
                    "Write each line as code = quantity.",
                    field_errors={"totals": "Write code = quantity."},
                )
            name = sku.strip()
            if not line.strip():
                continue
            if name.casefold() == "value":
                exponent = finance_ledger.ledger_currency().exponent
                control["value_minor"] = mapping.parse_amount(quantity.strip(), exponent, "value")
            elif name.casefold() == "unknown":
                control["unknown_cost_rows"] = int(quantity.strip())
            else:
                quantities[name] = quantity.strip()
        control["quantities"] = quantities
    elif batch.target == "history":
        # The rows on the control sheet are the rows kept as source only (G10-17).
        if cleaned:
            raise ClinicError(
                ErrorCode.INVALID_VALUE,
                "A history file has no totals: enter only the rows kept as source only.",
                field_errors={"totals": "Leave empty for a history file."},
            )
    else:
        exponent = finance_ledger.ledger_currency().exponent
        parts: dict[str, int] = {}
        total: int | None = None
        for line in cleaned.splitlines():
            name, sep, amount = line.partition("=")
            if not line.strip():
                continue
            if sep:
                parts[name.strip()] = mapping.parse_amount(amount.strip(), exponent, "amount")
            else:
                total = mapping.parse_amount(line.strip(), exponent, "total amount")
        if total is None and not parts:
            raise ClinicError(
                ErrorCode.INVALID_VALUE,
                "Enter the control sheet's total amount.",
                field_errors={"totals": "Required."},
            )
        control["amount_minor"] = total if total is not None else sum(parts.values())
        for name, minor in parts.items():
            if batch.target == "cash":
                part = "by_account"
            elif batch.target == "supplier" and name.casefold() in SUPPLIER_KINDS:
                part, name = "by_kind", name.casefold()
            elif batch.target == "supplier":
                # A supplier line names a supplier of this application; anything else (a
                # mistyped kind) is refused here, not as a disagreement (gate round 2).
                if not Supplier.objects.filter(name_key=normalize_text(name)).exists():
                    raise ClinicError(
                        ErrorCode.INVALID_VALUE,
                        f"{name!r} is neither a kind (payable, advance, credit) nor a supplier's "
                        "name.",
                        field_errors={"totals": "Use a kind or a supplier's name."},
                    )
                part = "by_supplier"
            else:
                raise ClinicError(
                    ErrorCode.INVALID_VALUE,
                    "A pay file's control sheet gives the total amount only.",
                    field_errors={"totals": "Enter the total amount only."},
                )
            control.setdefault(part, {})[name] = minor
    return control


@requires(GUARD)
@require_http_methods(["GET", "HEAD", "POST"])
def approve(request: HttpRequest, batch_id: uuid.UUID) -> HttpResponse:
    """The second person enters the approved control sheet's figures; the dry run must equal
    them or nothing is approved."""
    found = _load(request, batch_id)
    if found is None or _mine(_authority(request), found):
        return _forbidden(request)
    form = forms.ApproveForm(
        request.POST or None, initial={"version": found.version, "key": uuid.uuid4()}
    )
    if request.method == "POST" and form.is_valid():
        try:
            control = _control_from(found, form.cleaned_data["rows"], form.cleaned_data["totals"])
            openings.approve(
                _ctx(request),
                key=form.cleaned_data["key"],
                batch_id=found.pk,
                version=form.cleaned_data["version"],
                control=control,
                note=form.cleaned_data["note"],
            )
        except (ClinicError, ValueError) as error:
            if isinstance(error, ClinicError) and error.code is ErrorCode.FORBIDDEN:
                return error_response(request, error)
            if isinstance(error, ClinicError):
                _fail(form, error)
            else:
                form.add_error("totals", "Enter a whole number of rows.")
        else:
            return redirect(_batch_url(found))
    return _page(
        request,
        "import_approve",
        "Approve against the control sheet",
        last="Approve",
        urls={},
        r1={
            "label": "The batch",
            "facts": [
                ["Holds", TARGET_TEXT[found.target]],
                ["File", found.source_name],
                ["Mapping", found.mapping_version],
                ["Cutoff", str(found.cutoff_date)],
            ],
        },
        r2={"label": "Control sheet"},
        form=form,
        submit_label="Approve",
        cancel_url=_batch_url(found),
        r4={
            "label": "Before you sign",
            "notices": [
                {
                    "kind": "info",
                    "text": "Enter the figures from the approved control sheet, not "
                    "from this page. If they differ, nothing is approved.",
                },
                {"kind": "info", "text": NO_INVENTION},
            ],
        },
    )


@requires(GUARD)
@require_http_methods(["GET", "HEAD", "POST"])
def abandon(request: HttpRequest, batch_id: uuid.UUID) -> HttpResponse:
    """The preparer abandons an unposted batch, approved or not, with a reason (D10-26); a
    second person who may approve and post it abandons a waiting stock batch (RS-1)."""
    found = _load(request, batch_id)
    if found is None or found.status != "draft":
        return _forbidden(request)
    authority = _authority(request)
    if not (_mine(authority, found) or staging.may_abandon_held(authority, found)):
        return _forbidden(request)
    form = forms.AbandonForm(request.POST or None, initial={"version": found.version})
    if request.method == "POST" and form.is_valid():
        try:
            staging.abandon(
                _authority(request),
                found.pk,
                form.cleaned_data["version"],
                reason=form.cleaned_data["reason"],
            )
        except ClinicError as error:
            if error.code is ErrorCode.FORBIDDEN:
                return error_response(request, error)
            _fail(form, error)
        else:
            return redirect(_batch_url(found))
    return _page(
        request,
        "import_abandon",
        "Abandon the batch",
        last="Abandon",
        r1={
            "label": "The batch",
            "facts": [
                ["Holds", TARGET_TEXT[found.target]],
                ["File", found.source_name],
                ["Stage", STAGE_TEXT[found.stage]],
            ],
        },
        r2={"label": "Reason"},
        form=form,
        submit_label="Abandon",
        cancel_url=_batch_url(found),
        r4={
            "label": "What abandoning does",
            "notices": [
                {
                    "kind": "info",
                    "text": "Nothing is posted. The file, its rows and any approval stay as "
                    "history; the same file can then be staged again.",
                },
            ],
        },
    )


@requires(GUARD)
@require_safe
def sheet(request: HttpRequest, batch_id: uuid.UUID) -> HttpResponse:
    """The batch's reconciliation sheet: signed figures (R1), what was posted (R3), the opening
    control and any difference (R4)."""
    found = _load(request, batch_id)
    if found is None or not found.sheet:
        return _forbidden(request)
    data = cutover.reconciliation_sheet(_authority(request), found.pk)
    signed = data["sheet"]
    facts = [
        ["Cutoff", signed.get("cutoff", "")],
        ["Signed by", signed.get("signed_by_label", "")],
        ["Signed at", _when(signed.get("signed_at", ""))],
        ["Approval", signed.get("approval", "")],
        ["Status", signed.get("status", "")],
    ]
    posted = data["posted"]["documents"]
    rows = [
        [
            _cell("Document", d["document"]),
            _cell("Amount", _money(d["amount_minor"]) if "amount_minor" in d else ""),
            _cell("Lines", d.get("lines", "")),
        ]
        for d in posted
    ]
    notices = [{"kind": "warn", "text": f"{k}: {v}"} for k, v in data["posted_differences"].items()]
    if not notices and found.status == "posted":
        notices.append({"kind": "ok", "text": "What was posted equals the signed control sheet."})
    control = data["opening_control"]
    notices.append(
        {
            "kind": "info",
            "text": "Opening control (disclosed, never a plug): debit "
            f"{_money(control['debit_minor'])}, credit {_money(control['credit_minor'])}.",
        }
    )
    exceptions = signed.get("exceptions", [])
    for exception in exceptions[:10]:
        notices.append(
            {
                "kind": "info",
                "text": f"Row {exception['row']} {exception['state']}: {exception['detail']}",
            }
        )
    if len(exceptions) > 10:
        notices.append(
            {
                "kind": "info",
                "text": f"Showing 10 of {len(exceptions)} exceptions; the batch page lists "
                "every row.",
            }
        )
    notices.append({"kind": "warn", "text": NOT_GUARDED})
    return _page(
        request,
        "import_sheet",
        "Reconciliation sheet",
        last="Reconciliation sheet",
        r1={"label": "Signed", "facts": facts},
        r3={
            "label": "Posted openings",
            "columns": ["Document", "Amount", "Lines"],
            "rows": rows,
            "empty_text": "Nothing posted yet.",
        },
        r4={"label": "Differences and opening control", "notices": notices},
    )


@requires(GUARD)
@require_safe
def source_ledger(request: HttpRequest) -> HttpResponse:
    entries = cutover.source_ledger(_authority(request))
    window, paging = _paged(request, f"{HOME}source-ledger/", len(entries), LEDGER_SHOWN, "rows")
    rows = [
        [
            _cell("Source id", f"{e.source_code}:{e.source_id}"),
            _cell("Row", e.row_number),
            _cell("Became", e.target_label),
            _cell("Document", e.document),
        ]
        for e in entries[window]
    ]
    return _page(
        request,
        "import_ledger",
        "Source ledger",
        last="Source ledger",
        r1={"label": "Source to new record", "facts": [["Rows mapped", str(len(entries))]]},
        r3={
            "label": "Every imported row",
            "columns": ["Source id", "Row", "Became", "Document"],
            "rows": rows,
            "empty_text": "Nothing imported yet.",
            **paging,
        },
        r4={
            "label": "Source-only",
            "notices": [
                {
                    "kind": "info",
                    "text": "Register history with no typed document stays source-only: "
                    "it is listed here and posts nothing.",
                }
            ],
        },
    )


@requires(GUARD)
@require_http_methods(["GET", "HEAD", "POST"])
def cutover_page(request: HttpRequest) -> HttpResponse:
    authority = _authority(request)
    form = forms.CutoverForm(request.POST or None, initial={"key": uuid.uuid4()})
    if request.method == "POST" and form.is_valid():
        try:
            cutover.declare_cutover(_ctx(request), **form.cleaned_data)
        except ClinicError as error:
            if error.code is ErrorCode.FORBIDDEN:
                return error_response(request, error)
            _fail(form, error)
        else:
            return redirect(f"{HOME}cutover/")
    declared = cutover.cutovers(authority)
    disclosure = [
        [heading, _money(net)]
        for heading, net in cutover.opening_control_disclosure(authority).items()
    ]
    rows = [
        [
            _cell("Group", GROUP_TEXT[c.group]),
            _cell("Cutover", c.cutover_date),
            _cell("Supersedes", c.superseded_sources),
            _cell("Declared by", c.declared_by),
        ]
        for c in declared
    ]
    return _page(
        request,
        "import_cutover",
        "Cutover",
        last="Cutover",
        r1={
            "label": "Cutover",
            "text": "From the cutover date this application is the one "
            "record of the group; no further openings are imported for it.",
        },
        r2={"label": "Declare a cutover"},
        form=form,
        submit_label="Declare the cutover",
        cancel_url=HOME,
        r3={
            "label": "Declared",
            "columns": ["Group", "Cutover", "Supersedes", "Declared by"],
            "rows": rows,
            "empty_text": "No cutover yet.",
        },
        r4={
            "label": "Who declares",
            "notices": [
                {
                    "kind": "info",
                    "text": "The designated reviewer, not the person who staged the imports "
                    "(proposed until the clinic names who signs).",
                },
                {"kind": "warn", "text": NOT_GUARDED},
                *(
                    [
                        {
                            "kind": "warn",
                            "text": "A document that is not an opening posted to the opening "
                            "control (listed as Unexpected): report it; it is a defect.",
                        }
                    ]
                    if any(heading.startswith("Unexpected") for heading, _ in disclosure)
                    else []
                ),
                {
                    "kind": "info",
                    "text": "Opening control by document type (net debit; disclosed, never a plug)."
                    if disclosure
                    else "No opening control line yet.",
                },
            ],
            "facts": disclosure,
        },
    )
