"""Variance cases: independent quantity, bill and cash tracks, neutral causes and the closure
guard (S05; T07 with REC-06; notebook section 4.3, PROPOSED).

A case opens on its own when a complete period does not agree (one case per period) or a first
count finds a difference; a reviewer may also open one for a period. It records figures, never
blame: there is no theft, loss, liability or payer field, and nothing links to pay.

- Quantity track: derived from the stock documents (the count's difference applied or not).
- Bill track: undecided, no bill needed, a missing-medicine bill line linked, or not prepared
  with a reason. Linking a bill never resolves anything by itself.
- Cash track: an explanation from a list (reported only) plus links to actual cash records.
- Cause: unknown, reported from the neutral list, or supported by a linked posted document that
  is neither a missing-medicine bill nor a cash record.
- Notified: an in-app event naming who was told. Nothing is sent outside the application.
- Close: RESOLVED with a supported cause; otherwise CLOSED_UNEXPLAINED with a reason. Every
  track needs a disposition first.

Case actions are plain transactions on the case row (FOR UPDATE, then the version the person
saw), each appending a case event.
"""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Any, Final

from django.db import connection, transaction
from django.db.models import QuerySet

from clinic.identity.models import User
from clinic.identity.permissions import Authority
from clinic.inventory.models import StockMovement
from clinic.issuing import references
from clinic.issuing.models import BillLine
from clinic.operations import faults
from clinic.operations.kernel import document_type
from clinic.operations.models import PostedDocument
from clinic.operations.visibility import can_view
from clinic.reconciliation import adjustments, periods
from clinic.reconciliation.models import (
    CASE_STATES,
    CASH_EXPLANATIONS,
    CAUSES,
    CaseBillLink,
    CaseCashLink,
    CaseEvent,
    Count,
    DiscrepancyCase,
)
from clinic.shared.errors import ClinicError, ErrorCode

REVIEW: Final = periods.REVIEW_CAPABILITY
NOTIFY: Final = "case.notify"
CLOSE: Final = "case.close"
RECORD_REFERENCE: Final = "reference.record"
TEXT_LIMIT: Final = 200
# Cash actually received is the only cash record a case's cash track links (never pay, expenses,
# supplier payments or closes).
CASH_RECORD_TYPES: Final = frozenset({"finance.cash_receipt"})
_NUMBER_LOCK: Final = 2052
STATE_TEXT: Final = dict(CASE_STATES)
CAUSE_TEXT: Final = dict(CAUSES)
CASH_TEXT: Final = dict(CASH_EXPLANATIONS)
# Documents that are never evidence of a cause: cash and finance records, and the
# reconciliation's own records (they restate the difference, they do not explain it).
NOT_EVIDENCE: Final = frozenset(
    {"count", "adjustment", "period_review", "boundary_assignment", "reversal"}
)


def _invalid(message: str, **field_errors: str) -> ClinicError:
    return ClinicError(
        ErrorCode.INVALID_VALUE,
        message,
        field_errors={key: [value] for key, value in field_errors.items()} or None,
    )


def _text(value: str, field: str, what: str, *, required: bool) -> str:
    cleaned = " ".join((value or "").split())
    if required and not cleaned:
        raise _invalid(f"Give the {what}.", **{field: "Required."})
    if len(cleaned) > TEXT_LIMIT:
        raise _invalid(
            f"The {what} is longer than {TEXT_LIMIT} characters.", **{field: "Too long."}
        )
    return cleaned


def _next_number() -> str:
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(%s)", [_NUMBER_LOCK])
    return f"CASE-{DiscrepancyCase.objects.count() + 1:04d}"


def _event(case: DiscrepancyCase, kind: str, actor: User, at: Any, **values: Any) -> CaseEvent:
    event = CaseEvent.objects.create(case=case, kind=kind, actor=actor, at=at, **values)
    faults.checkpoint("case.after_event")
    return event


# --- opening ----------------------------------------------------------------------------------


def _quantity(rec: periods.Reconciliation) -> Decimal:
    """One sign for every case (gate G05-12, REC-01): positive is less stock than the records
    explain (unbilled usage M, a shortfall -V), negative is more (found stock U, bills
    exceeding usage M)."""
    figures = rec.figures
    if rec.outcome == "found_stock":
        return figures.usage
    if rec.outcome == "stock_variance":
        return -figures.variance
    return figures.unmatched


def open_for_period(rec: periods.Reconciliation, actor: User, at: Any) -> DiscrepancyCase | None:
    """The period's case, opened if the complete period does not agree (idempotent)."""
    period = rec.period
    existing = DiscrepancyCase.objects.filter(period=period).first()
    if existing is not None or rec.incomplete or rec.outcome == "agree":
        return existing
    case = DiscrepancyCase.objects.create(
        number=_next_number(),
        item_id=period.item_id,
        source="period",
        period=period,
        count=period.closing_count,
        outcome=rec.outcome,
        figures=rec.figures.as_dict(),
        quantity=_quantity(rec),
        opened_at=at,
        opened_by=actor,
    )
    _event(case, "opened", actor, at, data={"outcome": rec.outcome})
    return case


def open_for_count(count: Count, actor: User, at: Any) -> DiscrepancyCase | None:
    """An item's first count opens no period; a difference on it opens a count case."""
    deltas = [counts_delta for counts_delta in _deltas(count) if counts_delta]
    if not deltas or DiscrepancyCase.objects.filter(count=count, source="count").exists():
        return None
    total = sum(deltas, Decimal(0))
    case = DiscrepancyCase.objects.create(
        number=_next_number(),
        item_id=count.item_id,
        source="count",
        count=count,
        outcome="count_difference",
        figures={"count_delta": str(total)},
        quantity=-total,  # the same sign as a period case: a shortfall is positive
        opened_at=at,
        opened_by=actor,
    )
    _event(case, "opened", actor, at, data={"outcome": "count_difference"})
    return case


def _deltas(count: Count) -> list[Decimal]:
    from clinic.reconciliation import counts

    return [delta for line in count.lines.all() if (delta := counts.line_delta(line)) is not None]


def open_case(authority: Authority, period_id: uuid.UUID | str) -> DiscrepancyCase:
    """The reviewer opens the period's case by hand (a complete period that does not agree)."""
    authority.require(REVIEW)
    actor = adjustments.actor(authority)
    with transaction.atomic():
        period = periods.lock_period(uuid.UUID(str(period_id)))
        rec = periods.compute(period)
        if rec.incomplete:
            raise ClinicError(
                ErrorCode.RECONCILIATION_INCOMPLETE,
                "This period is incomplete: " + "; ".join(rec.incomplete) + ".",
            )
        if rec.outcome == "agree":
            raise _invalid("The quantities agree; there is no difference to follow up.")
        case = open_for_period(rec, actor, authority.at)
        if case is None:
            raise RuntimeError("A complete period that does not agree has a case.")
        return case


# --- reading ----------------------------------------------------------------------------------


def open_cases() -> QuerySet[DiscrepancyCase]:
    return (
        DiscrepancyCase.objects.filter(status__in=["open", "in_review"])
        .select_related("item", "owner")
        .order_by("opened_at", "number")
    )


def quantity_track(case: DiscrepancyCase) -> str:
    """Whether the count's difference is posted to stock (separately from any cause)."""
    if periods.applied_alive(case.count) is not None:
        return (
            "Difference posted; cause unresolved"
            if case.cause_status != "supported"
            else ("Difference posted")
        )
    return "Difference not posted"


def cash_track(case: DiscrepancyCase) -> str:
    """The cash track as shown. A linked cash record whose document was reversed since is shown
    as reversed, not as linked (display only; G05-23, S05 proposal 14, D05-33)."""
    if case.cash_links.filter(document__reversed_by__isnull=True).exists():
        return "Cash record linked"
    explained = CASH_TEXT[case.cash_explanation] if case.cash_explanation else ""
    if case.cash_links.exists():
        return "Linked cash record since reversed" + (
            f"; reported: {explained}" if explained else ""
        )
    return f"Reported: {explained}" if explained else "Unknown"


def bill_track(case: DiscrepancyCase) -> str:
    """The bill track as shown. A linked missing-medicine bill line that is no longer alive (its
    line or its bill was reversed) is shown as reversed; the recorded track is unchanged
    (display only; G05-23, S05 proposal 14, D05-33)."""
    text = case.get_bill_track_display()
    if case.bill_track != "linked":
        return text
    lines = case.bill_links.values("bill_line_id")
    if references.alive_lines().filter(pk__in=lines).exists():
        return text
    return "Missing-medicine bill linked, since reversed"


# --- actions ----------------------------------------------------------------------------------


def _lock_case(case_id: uuid.UUID | str, version: int) -> DiscrepancyCase:
    """The case row FOR UPDATE, then the version the person saw (the race lock: two reviewers
    acting on one case run one after the other, and the second gets VERSION_CONFLICT)."""
    case = DiscrepancyCase.objects.select_for_update().filter(pk=case_id).first()
    if case is None:
        raise ClinicError(ErrorCode.FORBIDDEN, adjustments.NOT_VISIBLE)
    if case.version != version:
        raise ClinicError(
            ErrorCode.VERSION_CONFLICT,
            "Someone else changed this case; review it again.",
        )
    return case


def _require_any(authority: Authority, *names: str) -> None:
    """Any one of ``names`` (the forest's alternatives for the screen) is enough."""
    if not any(authority.has(name) for name in names):
        authority.require(names[0])


def _require_open(case: DiscrepancyCase) -> None:
    if case.status not in ("open", "in_review"):
        raise _invalid("This case is closed.")


def _bump(case: DiscrepancyCase, *fields: str) -> DiscrepancyCase:
    case.version += 1
    case.save(update_fields=[*fields, "version"])
    return case


def notify(
    authority: Authority, case_id: uuid.UUID | str, version: int, *, recipients: str, note: str
) -> CaseEvent:
    """Record, in the application only, who was told. Nothing is sent anywhere."""
    authority.require(NOTIFY)
    actor = adjustments.actor(authority)
    names = _text(recipients, "recipients", "people told", required=True)
    cleaned = _text(note, "note", "note", required=False)
    with transaction.atomic():
        case = _lock_case(case_id, version)
        _require_open(case)
        _bump(case)
        return _event(case, "notified", actor, authority.at, recipients=names, note=cleaned)


def set_owner(
    authority: Authority, case_id: uuid.UUID | str, version: int, *, owner: User | None
) -> DiscrepancyCase:
    authority.require(REVIEW)
    actor = adjustments.actor(authority)
    with transaction.atomic():
        case = _lock_case(case_id, version)
        _require_open(case)
        case.owner = owner
        if case.status == "open":
            case.status = "in_review"
        _bump(case, "owner", "status")
        _event(case, "owner", actor, authority.at, data={"owner": owner.username if owner else ""})
        return case


def link_bill(
    authority: Authority, case_id: uuid.UUID | str, version: int, *, bill_line_id: uuid.UUID | str
) -> CaseBillLink:
    """Link a missing-medicine bill line of the same item to the case. The bill track becomes
    linked; the cause and the closure are unchanged (a bill alone never resolves)."""
    _require_any(authority, REVIEW, RECORD_REFERENCE)
    actor = adjustments.actor(authority)
    with transaction.atomic():
        case = _lock_case(case_id, version)
        _require_open(case)
        line = references.alive_lines().select_related("bill").filter(pk=bill_line_id).first()
        if line is None or line.item_id != case.item_id:
            raise _invalid("That bill line is not available for this medicine.")
        if line.bill.bill_type != "missing_medicine":
            raise _invalid(
                "Only a missing-medicine bill line is linked to a case; an ordinary line "
                "belongs to a period."
            )
        if CaseBillLink.objects.filter(bill_line=line).exists():
            raise ClinicError(ErrorCode.BILL_LINE_ASSIGNED, "This bill line is already linked.")
        link = CaseBillLink.objects.create(
            case=case, bill_line=line, linked_by=actor, linked_at=authority.at
        )
        case.bill_track = "linked"
        _bump(case, "bill_track")
        _event(
            case, "bill_link", actor, authority.at, data={"bill_line": str(line.pk),
                                                          "quantity": str(line.quantity)},
        )  # fmt: skip
        return link


def set_bill_track(
    authority: Authority, case_id: uuid.UUID | str, version: int, *, track: str, note: str = ""
) -> DiscrepancyCase:
    """No bill needed, or not prepared with a reason (a linked bill is set by linking)."""
    _require_any(authority, REVIEW, RECORD_REFERENCE)
    actor = adjustments.actor(authority)
    if track not in ("none", "not_prepared"):
        raise _invalid("Choose no bill needed or not prepared.", track="Choose.")
    cleaned = _text(note, "note", "reason", required=track == "not_prepared")
    with transaction.atomic():
        case = _lock_case(case_id, version)
        _require_open(case)
        if case.bill_links.exists():
            raise _invalid("A missing-medicine bill is linked to this case.")
        case.bill_track, case.bill_note = track, cleaned
        _bump(case, "bill_track", "bill_note")
        _event(case, "bill_track", actor, authority.at, note=cleaned, data={"track": track})
        return case


def report_cash(
    authority: Authority,
    case_id: uuid.UUID | str,
    version: int,
    *,
    explanation: str,
    note: str = "",
) -> DiscrepancyCase:
    """A cash explanation from the list. It stays reported until an actual cash record is
    linked; the payer stays unknown."""
    _require_any(authority, REVIEW, CLOSE)
    actor = adjustments.actor(authority)
    if explanation not in CASH_TEXT:
        raise _invalid("Choose a cash explanation from the list.", explanation="Choose.")
    cleaned = _text(note, "note", "note", required=False)
    with transaction.atomic():
        case = _lock_case(case_id, version)
        _require_open(case)
        case.cash_explanation = explanation
        _bump(case, "cash_explanation")
        _event(
            case, "cash_explanation", actor, authority.at, note=cleaned,
            data={"explanation": explanation},
        )  # fmt: skip
        return case


def link_cash(
    authority: Authority, case_id: uuid.UUID | str, version: int, *, document_id: uuid.UUID | str
) -> CaseCashLink:
    """Link an actual cash record (a posted finance document the person may see)."""
    _require_any(authority, REVIEW, RECORD_REFERENCE)
    actor = adjustments.actor(authority)
    with transaction.atomic():
        case = _lock_case(case_id, version)
        _require_open(case)
        document = PostedDocument.objects.filter(pk=document_id).first()
        if document is None or not can_view(authority, document):
            raise ClinicError(ErrorCode.FORBIDDEN, adjustments.NOT_VISIBLE)
        if (
            document.doc_type not in CASH_RECORD_TYPES
            or document.purpose != "post"
            or document.classification != "finance"
        ):
            raise _invalid("Only a posted cash receipt is linked to the cash track.")
        if CaseCashLink.objects.filter(case=case, document=document).exists():
            raise _invalid("That cash record is already linked.")
        link = CaseCashLink.objects.create(
            case=case, document=document, linked_by=actor, linked_at=authority.at
        )
        _bump(case)
        _event(case, "cash_link", actor, authority.at, data={"document": document.number})
        return link


def record_cause(
    authority: Authority,
    case_id: uuid.UUID | str,
    version: int,
    *,
    cause: str,
    note: str = "",
    evidence_id: uuid.UUID | str | None = None,
) -> DiscrepancyCase:
    """Reported from the neutral list, or supported with linked evidence: a posted document the
    person may see that is neither a cash record, a missing-medicine bill nor one of the
    reconciliation's own records."""
    _require_any(authority, REVIEW, CLOSE)
    actor = adjustments.actor(authority)
    if cause not in CAUSE_TEXT:
        raise _invalid("Choose a cause from the list.", cause="Choose.")
    cleaned = _text(note, "note", "description", required=cause == "other")
    evidence: PostedDocument | None = None
    if evidence_id:
        if cause == "unknown":
            raise _invalid("An unknown cause has no evidence.", cause="Choose a cause.")
        evidence = PostedDocument.objects.filter(pk=evidence_id).first()
        if evidence is None or not can_view(authority, evidence):
            raise ClinicError(ErrorCode.FORBIDDEN, adjustments.NOT_VISIBLE)
        _require_evidence(evidence)
    with transaction.atomic():
        case = _lock_case(case_id, version)
        _require_open(case)
        if evidence is not None:
            _require_about(evidence, case.item_id)
        case.cause = cause
        case.cause_note = cleaned
        case.evidence_document = evidence
        case.cause_status = (
            "unknown"
            if cause == "unknown"
            else ("supported" if evidence is not None else "reported")
        )
        _bump(case, "cause", "cause_note", "evidence_document", "cause_status")
        _event(
            case, "cause", actor, authority.at, note=cleaned,
            data={"cause": cause, "status": case.cause_status,
                  "evidence": evidence.number if evidence else ""},
        )  # fmt: skip
        return case


def _require_evidence(document: PostedDocument) -> None:
    if document.purpose != "post" or PostedDocument.objects.filter(reversal_of=document).exists():
        raise _invalid("Evidence is a posted document that is not reversed.")
    kind = document_type(document.doc_type)
    code = kind.code if kind is not None else document.doc_type
    if code.startswith("finance.") or document.classification == "finance" or code in NOT_EVIDENCE:
        raise _invalid(
            "A cash record or the reconciliation's own record does not show a cause.",
            evidence="Choose another document.",
        )
    if references.alive_bills().filter(document=document, bill_type="missing_medicine").exists():
        raise _invalid(
            "A missing-medicine bill alone does not show a cause.",
            evidence="Choose another document.",
        )


def _require_about(document: PostedDocument, item_id: uuid.UUID) -> None:
    """Evidence of a case's cause is a document about the case's medicine."""
    concerns_item = (
        StockMovement.objects.filter(document=document, item_id=item_id).exists()
        or BillLine.objects.filter(document=document, item_id=item_id).exists()
    )
    if not concerns_item:
        raise _invalid(
            "The evidence must be a document about this medicine.",
            evidence="Choose a document with this medicine on it.",
        )


def close(
    authority: Authority,
    case_id: uuid.UUID | str,
    version: int,
    *,
    outcome: str,
    reason: str = "",
) -> DiscrepancyCase:
    """RESOLVED needs a supported cause; otherwise CLOSED_UNEXPLAINED with a reason. The bill
    and cash tracks need a disposition first."""
    authority.require(CLOSE)
    actor = adjustments.actor(authority)
    if outcome not in ("resolved", "closed_unexplained"):
        raise _invalid("Choose resolved or closed unexplained.", outcome="Choose.")
    cleaned = _text(reason, "reason", "reason", required=outcome == "closed_unexplained")
    with transaction.atomic():
        case = _lock_case(case_id, version)
        _require_open(case)
        if outcome == "resolved" and case.cause_status != "supported":
            raise _invalid(
                "A case is resolved only with a supported cause; a linked bill or cash record "
                "alone does not resolve it. Close it unexplained with a reason instead.",
                outcome="Needs a supported cause.",
            )
        if case.bill_track == "undecided":
            raise _invalid("Set the bill track first.", outcome="Bill track undecided.")
        if not case.cash_explanation:
            raise _invalid(
                "Record the cash explanation first (it may be unknown).",
                outcome="Cash track undecided.",
            )
        case.status = outcome
        case.closure_reason = cleaned
        case.closed_at = authority.at
        case.closed_by = actor
        _bump(case, "status", "closure_reason", "closed_at", "closed_by")
        _event(case, "closed", actor, authority.at, note=cleaned, data={"outcome": outcome})
        return case
