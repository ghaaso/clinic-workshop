"""History (UI-60), Document detail (UI-61) and Operation status (UI-62).

Visibility is by document classification (D02-11, ``visibility``): a document the viewer may
not see answers like a missing one, and dependent postings are listed only as far as the
viewer may see them, with a count of the rest.
Reversing needs the document type's own reverse capability; there is no manual-journal screen.

Operation status answers "was this posted?" for the person who sent the key: posted opens the
document when the sender may see it there, and otherwise shows its number, type and posting
date on the status page as the durable receipt (root gate G02-10: posting does not need
``audit.read``); a command still holding the key shows "Checking whether this was posted", and
an unknown key (or someone else's) is "not posted".
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any
from urllib.parse import urlencode

from django import forms
from django.db.models import Q
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import redirect, render
from django.views.decorators.http import require_http_methods

from clinic.finance.models import JournalLine
from clinic.identity.permissions import Authority, error_response, requires, wants_json
from clinic.inventory.models import StockMovement
from clinic.operations.kernel import CommandContext, document_type, key_in_flight
from clinic.operations.models import OperationRecord, PostedDocument
from clinic.operations.reversal import reversal_notes, reverse_document, unreversed_dependents
from clinic.operations.visibility import (
    NOT_VISIBLE,
    can_view,
    split_visible,
    visible_classifications,
    visible_documents,
)
from clinic.shared import clock
from clinic.shared.errors import ClinicError, ErrorCode
from clinic.ui.forms import ClinicForm
from clinic.ui.responses import request_id

WINDOW_DAYS = 30
PAGE_SIZE = 50


def _authority(request: HttpRequest) -> Authority:
    return request.authority  # type: ignore[attr-defined, no-any-return]


def _label(document: PostedDocument) -> str:
    kind = document_type(document.doc_type)
    return kind.label if kind else document.doc_type


# --- UI-60 History ----------------------------------------------------------------------------


class WindowForm(ClinicForm):
    start = forms.DateField(label="From", required=False, widget=forms.DateInput({"type": "date"}))
    end = forms.DateField(label="To", required=False, widget=forms.DateInput({"type": "date"}))
    scope = forms.ChoiceField(label="Show", required=False)


@requires("audit.read")
def history(request: HttpRequest) -> HttpResponse:
    authority = _authority(request)
    allowed = visible_classifications(authority)
    form = WindowForm(request.GET or None)
    scope_field = form.fields["scope"]
    if isinstance(scope_field, forms.ChoiceField):
        scope_field.choices = [("", "Everything I may see")] + [(c, c) for c in allowed]
    today = clock.local_date()
    start, end, scope = today - timedelta(days=WINDOW_DAYS), today, ""
    if form.is_bound and form.is_valid():
        start = form.cleaned_data["start"] or start
        end = form.cleaned_data["end"] or end
        scope = form.cleaned_data["scope"] or ""
    documents = visible_documents(authority).filter(posting_date__gte=start, posting_date__lte=end)
    if scope:
        documents = documents.filter(classification=scope)
    rows = list(
        documents.select_related("posted_by", "reversal_of").order_by("-posted_at", "-number")[
            :PAGE_SIZE
        ]
    )
    reversed_ids = set(
        PostedDocument.objects.filter(reversal_of__in=[r.pk for r in rows]).values_list(
            "reversal_of_id", flat=True
        )
    )
    recent_reversals = list(
        visible_documents(authority).filter(purpose="reverse").select_related("reversal_of")
        .order_by("-posted_at")[:5]
    )  # fmt: skip
    return render(
        request,
        "operations/history.html",
        {
            "form": form,
            "start": start,
            "end": end,
            "rows": [
                {
                    "document": row,
                    "label": _label(row),
                    "status": "reversed" if row.pk in reversed_ids else row.status,
                }
                for row in rows
            ],
            "truncated": len(rows) == PAGE_SIZE,
            "recent_reversals": recent_reversals,
            "breadcrumb": [{"label": "History"}],
        },
    )


# --- UI-61 Document detail --------------------------------------------------------------------


class ReverseForm(ClinicForm):
    reason = forms.CharField(
        label="Reason for the reversal", max_length=300, widget=forms.Textarea({"rows": 2})
    )
    confirm = forms.BooleanField(
        label="I checked the lines and the related postings listed on this page"
    )
    key = forms.UUIDField(widget=forms.HiddenInput)
    expected = forms.CharField(widget=forms.HiddenInput)


def _visible_document(authority: Authority, document_id: uuid.UUID) -> PostedDocument:
    document = (
        visible_documents(authority)
        .select_related("posted_by", "reversal_of")
        .filter(pk=document_id)
        .first()
    )
    if document is None:
        raise ClinicError(ErrorCode.FORBIDDEN, NOT_VISIBLE)
    return document


@requires("audit.read")
@require_http_methods(["GET", "POST"])
def document_detail(request: HttpRequest, document_id: uuid.UUID) -> HttpResponse:
    authority = _authority(request)
    try:
        document = _visible_document(authority, document_id)
    except ClinicError as error:
        return error_response(request, error)
    reversal = PostedDocument.objects.filter(reversal_of=document).first()
    kind = document_type(document.doc_type)
    may_reverse = (
        kind is not None
        and kind.reverse_capability is not None
        and authority.has(kind.reverse_capability)
    )
    can_reverse = may_reverse and document.purpose == "post" and reversal is None
    state = "reversed" if reversal else "posted"
    form = ReverseForm(request.POST or None, initial={"key": uuid.uuid4(), "expected": state})
    if request.method == "POST":
        # Refused for anyone without the type's reverse capability, whatever the document's
        # state (root gate G02-15); a holder posting a stale form gets the conflict below.
        if not may_reverse:
            return error_response(request, ClinicError(ErrorCode.FORBIDDEN, NOT_VISIBLE))
        if form.is_valid():
            key = form.cleaned_data["key"]
            if form.cleaned_data["expected"] != state:
                form.add_clinic_error(
                    ClinicError(
                        ErrorCode.VERSION_CONFLICT,
                        f"This document changed: it is now {state}. Reload and check again.",
                    )
                )
            else:
                try:
                    reverse_document(
                        CommandContext(authority, request_id=request_id(request)),
                        key=key,
                        document_id=document.pk,
                        reason=form.cleaned_data["reason"],
                    )
                except ClinicError as error:
                    if error.code is ErrorCode.FORBIDDEN:
                        return error_response(request, error)
                    form.add_clinic_error(error)
                else:
                    return redirect(f"/operations/{key}/")
    dependents, hidden_dependents = split_visible(authority, unreversed_dependents(document))
    show_reverse_form = can_reverse or (may_reverse and bool(form.errors))
    return render(
        request,
        "operations/document_detail.html",
        {
            "document": document,
            "label": _label(document),
            "status": state,
            "reversal": reversal,
            "currency": _currency(),
            "movements": StockMovement.objects.filter(document=document)
            .select_related("batch", "location", "item")
            .order_by("line_no", "effect"),
            "journal_lines": _journal_lines(authority, document),
            "dependents": dependents,
            "hidden_dependents": hidden_dependents,
            "can_reverse": can_reverse,
            "show_reverse_form": show_reverse_form,
            # Per-type notes only beside the form of a document still reversible (G08-24;
            # review P3-4: not beside a stale form's "it is now reversed").
            "reversal_notes": reversal_notes(authority, document) if can_reverse else [],
            "form": form,
            "breadcrumb": [{"label": "History", "url": "/history/"}, {"label": document.number}],
        },
    )


def _currency() -> str:
    from clinic.operations import config

    row = config.current()
    return str(row.currency_code)


def _journal_lines(authority: Authority, document: PostedDocument) -> list[JournalLine]:
    if not authority.has("report.finance"):
        return []
    lines = JournalLine.objects.filter(journal__document=document).select_related(
        "account", "journal"
    )
    if not authority.has("payroll.read"):
        lines = lines.filter(~Q(account__restricted=True))
    return list(lines.order_by("journal__purpose", "journal__revision", "line_no"))


# --- UI-62 Operation status -------------------------------------------------------------------


def operation_status(request: HttpRequest, key: str) -> HttpResponse:
    authority = _authority(request)
    if not authority.authenticated:
        if wants_json(request):
            return error_response(
                request, ClinicError(ErrorCode.AUTH_EXPIRED, "Sign in again to continue.")
            )
        return redirect(f"/login/?{urlencode({'next': request.get_full_path()})}")
    try:
        parsed = uuid.UUID(key)
    except ValueError:
        return error_response(request, ClinicError(ErrorCode.FORBIDDEN, NOT_VISIBLE))
    record = (
        OperationRecord.objects.select_related("document")
        .filter(pk=parsed, actor=authority.user)
        .first()
    )
    if record is not None and record.document is not None:
        state = "posted"
    elif authority.user is not None and key_in_flight(parsed, authority.user):
        state = "in_progress"
    else:
        state = "not_found"
    if wants_json(request):
        body: dict[str, Any] = {"key": str(parsed), "state": state}
        if state == "posted" and record is not None and record.document is not None:
            body["document_id"] = str(record.document_id)
            body["document_number"] = record.document.number
        return JsonResponse(body)
    document = record.document if state == "posted" and record is not None else None
    if document is not None and can_view(authority, document):
        return redirect(f"/history/{document.pk}/")
    return render(
        request,
        "operations/operation_status.html",
        {
            "key": parsed,
            "state": state,
            "document": document,
            "label": _label(document) if document is not None else "",
            "checked_at": clock.now(),
            "breadcrumb": [{"label": "Operation status"}],
        },
    )
