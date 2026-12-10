"""The pending-reference queue and the end-of-day pending view (UI-16; T19).

An issue is pending while it carries one of the four fixed reasons and no live bill link: bill
to be written later, bill written by another person, non-sale use with purpose, unknown. A
pending issue leaves the queue when a bill line is linked to it (a bill-book entry made for
it: one posted in full capture, or in count-derived mode before its medicine's first count,
``references.bill_expected_for``) or, posted count-derived, when S05 confirms the period that
holds its movement (``reconciliation.periods.released_issue_ids``); nothing else resolves it,
and an unknown reference may stay pending with its reason indefinitely. A non-sale use is
listed with its purpose and never expects a bill.

Each business date's list has one named owner, who sees that it is worked through; taking or
handing over the list is audited. The owner is a person holding ``issue.create`` or
``reference.record``; assigning someone else needs ``reference.record``.

The list is shared by everyone who works it (D04-30): it lists every poster's pending issues.
The page shows another person's issue by number, item, quantity, reason and age only; the use
note and the link to the issue appear only for a viewer who may open that issue.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Final

from django.db import IntegrityError, transaction
from django.db.models import QuerySet
from django.utils import timezone

from clinic.identity import services as identity
from clinic.identity.models import User
from clinic.identity.permissions import Authority, effective_capabilities
from clinic.issuing.models import PENDING_REASONS, IssueDraft, PendingOwner
from clinic.issuing.references import alive_links
from clinic.shared.errors import ClinicError, ErrorCode

REASON_TEXT: Final = dict(PENDING_REASONS)
OWNER_CAPABILITIES: Final = ("issue.create", "reference.record")


def end_of(day: date) -> datetime:
    """The first instant after ``day`` in the clinic's zone."""
    return timezone.make_aware(datetime.combine(day + timedelta(days=1), time.min))


def _released_by_reconciliation() -> list[object]:
    """S05 hook (additive): count-derived issues in a confirmed reconciliation period leave the
    queue (G04-19, PROPOSED under Q-16). Imported here so issuing does not load S05 at start."""
    from clinic.reconciliation.periods import released_issue_ids

    return list(released_issue_ids())


def pending_issues(through: date | None = None) -> QuerySet[IssueDraft]:
    """Posted, unreversed issues still pending, posted up to the end of ``through``, oldest
    first."""
    rows = (
        IssueDraft.objects.filter(status="posted", posted_document__reversed_by__isnull=True)
        .exclude(pending_reason="")
        .exclude(pk__in=alive_links().values("issue_id"))
        .exclude(pk__in=_released_by_reconciliation())
        .select_related("item", "posted_document", "created_by")
        .order_by("posted_document__posted_at", "id")
    )
    if through is not None:
        rows = rows.filter(posted_document__posted_at__lt=end_of(through))
    return rows


@dataclass(frozen=True, slots=True)
class DayView:
    day: date
    owner: PendingOwner | None
    rows: list[IssueDraft]
    counts: list[tuple[str, int]]
    oldest: IssueDraft | None


def day_view(day: date) -> DayView:
    rows = list(pending_issues(day))
    counts = [
        (label, sum(1 for row in rows if row.pending_reason == name))
        for name, label in PENDING_REASONS
    ]
    return DayView(
        day=day,
        owner=PendingOwner.objects.select_related("owner").filter(day=day).first(),
        rows=rows,
        counts=counts,
        oldest=rows[0] if rows else None,
    )


def eligible_owners(at: datetime) -> list[User]:
    people = User.objects.filter(is_active=True).order_by("full_name", "username")
    return [
        person
        for person in people
        if set(OWNER_CAPABILITIES) & effective_capabilities(person, mfa_verified=True, at=at)
    ]


def assign_owner(
    authority: Authority, day: date, owner: User, *, expected_version: int
) -> PendingOwner:
    """Take the day's pending list (``owner`` is yourself) or hand it to someone who may work
    it. ``expected_version`` 0 means there was no owner when the page was read."""
    if not authority.authenticated or authority.user is None:
        raise ClinicError(ErrorCode.AUTH_EXPIRED, "Sign in again to continue.")
    if owner.pk == authority.user.pk:
        if not authority.has("issue.create") and not authority.has("reference.record"):
            authority.require("reference.record")
    else:
        authority.require("reference.record")
    owner_caps = effective_capabilities(owner, mfa_verified=True, at=authority.at)
    if not owner.is_active or not set(OWNER_CAPABILITIES) & owner_caps:
        raise ClinicError(
            ErrorCode.INVALID_VALUE,
            "That person cannot work the pending list.",
            field_errors={"owner": ["Choose someone who issues or records bills."]},
        )
    if day > timezone.localdate(authority.at):
        raise ClinicError(
            ErrorCode.INVALID_VALUE, "A day that has not come has no pending list yet."
        )
    with transaction.atomic():
        row = PendingOwner.objects.select_for_update().filter(day=day).first()
        if row is not None and row.owner_id != authority.user.pk and owner.pk == authority.user.pk:
            # Taking a list someone else owns is handing it over, which needs reference.record
            # (S04 gate, G04-13).
            authority.require("reference.record")
        current = row.version if row is not None else 0
        if current != expected_version:
            raise ClinicError(
                ErrorCode.VERSION_CONFLICT,
                "Someone else changed the owner of this list.",
                suggested_next_action="Reload the list and choose again.",
            )
        before = row.owner_id if row is not None else None
        try:
            with transaction.atomic():
                if row is None:
                    row = PendingOwner.objects.create(
                        day=day, owner=owner, assigned_by=authority.user, assigned_at=authority.at
                    )
                else:
                    row.owner = owner
                    row.assigned_by = authority.user
                    row.assigned_at = authority.at
                    row.version += 1
                    row.save()
        except IntegrityError:
            raise ClinicError(
                ErrorCode.VERSION_CONFLICT, "Someone else took this list a moment ago."
            ) from None
        identity.record_event(
            "issuing.pending.owner",
            actor=authority.user,
            target=owner,
            detail={"day": day.isoformat(), "from": str(before) if before else None},
            at=authority.at,
        )
    return row
