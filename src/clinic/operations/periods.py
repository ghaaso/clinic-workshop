"""Period controls: a closed period is never rewritten (data model, "Valuation and backdating").

Every posted document carries a ``posting_date`` that must lie after ``closed_through``. The
actual event time and an external document's date are stored as history and may be earlier,
even inside a closed period: a late correction is posted now, in the open period, never into
the closed one. Closing moves ``closed_through`` forward only; there is no reopen command.

Concurrency: posting reads the control row FOR SHARE (here, and again in the document insert
trigger, so a code path that skips this function is still checked), closing locks it FOR
UPDATE. A close therefore waits for postings in flight and every later posting sees it.

Who may close: until a period-close capability is named (proposal in the S02 task record), the
designated finance authority's restricted ``cash.close`` is required (D02-09).
"""

from __future__ import annotations

from datetime import date
from typing import Final

from django.db import connection, transaction
from django.utils import timezone

from clinic.identity.permissions import Authority
from clinic.operations.models import AuditEvent, PeriodClose, PeriodControl
from clinic.shared.errors import ClinicError, ErrorCode

CLOSE_CAPABILITY: Final = "cash.close"

_TABLE: Final = "public.clinic_operations_periodcontrol"  # never a temporary table


def closed_through(*, lock: str = "") -> date | None:
    """The last closed business date (``None``: nothing closed). ``lock`` is "", "share" or
    "update".

    The control row is created by operations migration 0005 and never deleted; reading it
    inserts nothing, so the only wait a posting has on a close is its FOR SHARE (G02-06).
    """
    clause = {"": "", "share": " FOR SHARE", "update": " FOR UPDATE"}[lock]
    with connection.cursor() as cursor:
        cursor.execute(f"SELECT closed_through FROM {_TABLE} WHERE singleton{clause}")  # noqa: S608
        row = cursor.fetchone()
    if row is None:
        raise RuntimeError("The period-control row is missing; run the migrations.")
    value = row[0]
    return value if isinstance(value, date) else None


def require_open(posting_date: date) -> None:
    """Raise PERIOD_CLOSED unless ``posting_date`` is after the closed boundary."""
    boundary = closed_through(lock="share")
    if boundary is not None and posting_date <= boundary:
        raise ClinicError(
            ErrorCode.PERIOD_CLOSED,
            f"The period through {boundary:%Y-%m-%d} is closed.",
            field_errors={"posting_date": [f"Use a date after {boundary:%Y-%m-%d}."]},
            suggested_next_action="Post a correction in the open period; keep the event date.",
        )


def close_period(authority: Authority, *, through: date, reason: str) -> PeriodClose:
    """Close every business date up to and including ``through`` (before today)."""
    authority.require(CLOSE_CAPABILITY)
    user = authority.user
    if user is None:  # require() already refused anonymous callers
        raise ClinicError(ErrorCode.FORBIDDEN, "You cannot perform or view this.")
    cleaned = " ".join(reason.split())
    if not cleaned:
        raise ClinicError(
            ErrorCode.INVALID_VALUE,
            "Give a reason for closing the period.",
            field_errors={"reason": ["Required."]},
        )
    today = timezone.localdate(authority.at)
    if through >= today:
        raise ClinicError(
            ErrorCode.INVALID_VALUE,
            "Only dates before today can be closed.",
            field_errors={"through": [f"Use a date before {today:%Y-%m-%d}."]},
        )
    with transaction.atomic():
        previous = closed_through(lock="update")
        if previous is not None and through <= previous:
            raise ClinicError(
                ErrorCode.PERIOD_CLOSED,
                f"The period through {previous:%Y-%m-%d} is already closed.",
                suggested_next_action="Periods are never reopened automatically.",
            )
        PeriodControl.objects.filter(singleton=True).update(closed_through=through)
        record = PeriodClose.objects.create(
            closed_through=through,
            previous=previous,
            closed_by=user,
            at=authority.at,
            reason=cleaned[:300],
        )
        AuditEvent.objects.create(
            at=authority.at,
            action="operations.period.close",
            outcome="ok",
            classification="finance",
            actor=user,
            reason=cleaned[:300],
            change={
                "closed_through": through.isoformat(),
                "previous": previous.isoformat() if previous else None,
            },
        )
    return record
