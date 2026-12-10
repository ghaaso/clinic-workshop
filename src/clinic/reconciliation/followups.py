"""What saving a count, applying its differences or reviewing a period starts, inside the same
command.

Kept apart from ``counts`` and ``adjustments`` so those modules do not import the period and
case modules that read them (imports here are deferred for the same reason).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from clinic.operations.kernel import Posting
from clinic.operations.models import PostedDocument
from clinic.reconciliation.models import Count
from clinic.shared.errors import ClinicError, ErrorCode

if TYPE_CHECKING:
    from clinic.reconciliation.periods import Reconciliation


def after_count_saved(posting: Posting, count: Count, document: PostedDocument) -> dict[str, Any]:
    """Open the period this count closes (none for the item's first count)."""
    from clinic.reconciliation import cases, periods

    period = periods.open_period(count, posting.ctx.at)
    if period is None:
        case = cases.open_for_count(count, posting.ctx.actor, posting.ctx.at)
        return {"period": None, "case": case.number if case else None}
    rec = periods.compute(period)
    case = cases.open_for_period(rec, posting.ctx.actor, posting.ctx.at)
    return {
        "period": str(period.pk),
        "outcome": "incomplete" if rec.incomplete else rec.outcome,
        "case": case.number if case else None,
    }


def require_count_correction_path(count: Count) -> None:
    """A count that closes a count-derived period posts its usage from the period (UI-42), not
    as a plain correction; and only the item's latest count is applied on its own."""
    from clinic.reconciliation import periods

    if periods.superseded(count):
        raise ClinicError(
            ErrorCode.INVALID_VALUE,
            "A later count of this medicine supersedes this one; its difference already "
            "includes this count's.",
        )
    period = periods.period_of(count)
    if period is not None and period.mode == "count_derived":
        raise ClinicError(
            ErrorCode.INVALID_VALUE,
            "This count closes a count-derived period: post its usage from the period "
            "reconciliation.",
        )


def hold_period_bills(count: Count) -> list[PostedDocument]:
    """The bill documents of the period ``count`` closes, held FOR SHARE (none for a first
    count)."""
    from clinic.reconciliation import periods

    period = periods.period_of(count)
    if period is None:
        return []
    return periods.hold_bills(periods.compute(period).bill_lines)


def after_count_applied(posting: Posting, count: Count, document: PostedDocument) -> dict[str, Any]:
    """A period whose closing count's difference is now posted keeps (or gets) its case."""
    from clinic.reconciliation import cases, periods

    period = periods.period_of(count)
    if period is None:
        return {}
    case = cases.open_for_period(periods.compute(period), posting.ctx.actor, posting.ctx.at)
    return {"case": case.number if case else None}


def after_period_reviewed(
    posting: Posting, rec: Reconciliation, document: PostedDocument
) -> dict[str, Any]:
    from clinic.reconciliation import cases

    case = cases.open_for_period(rec, posting.ctx.actor, posting.ctx.at)
    return {"case": case.number if case else None}
