"""Screens owned by the UI package that read other apps' data and have no glossary row yet.

"Your cover" (PROPOSED, S01 remainder G01-23): the covers a person has lent and the covers lent
to them, readable by anyone signed in without ``user.manage``, because a lender has no other way
to see or end the cover they gave. It reads the identity app's delegations (read-only) and links to
the identity app's own "end cover" action; it changes nothing itself.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Final

from django.db.models import Q
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import render
from django.views.decorators.http import require_safe

from clinic.identity import capabilities as registry
from clinic.identity.models import Delegation, User
from clinic.identity.permissions import Authority, _held_directly, requires

HISTORY_DAYS: Final = 90
SOON: Final = timedelta(days=3)
MAX_ROWS: Final = 100


def cover_status(cover: Delegation, at: datetime, lender_holds: bool = True) -> str:
    """Status as text: ended early, ended, waiting for confirmation, not started, in force, or
    "Lender no longer holds this" (cover ends the moment the lender loses the capability, so a row
    inside its window that gives nothing must not read "In force")."""
    if cover.revoked_at is not None:
        return "Ended early"
    if cover.ends_at <= at:
        return "Ended"
    if registry.needs_review(cover.capability_id) and cover.reviewed_at is None:
        return "Waiting for confirmation"
    if cover.starts_at > at:
        return "Not started"
    return "In force" if lender_holds else "Lender no longer holds this"


def _row(cover: Delegation, me: User, at: datetime, lender_holds: bool) -> dict[str, object]:
    status = cover_status(cover, at, lender_holds)
    lent = cover.delegator_id == me.pk
    may_end = me.pk in {cover.delegator_id, cover.created_by_id}
    definition = registry.CAPABILITIES.get(cover.capability_id)
    return {
        "direction": "You lent this" if lent else "Lent to you",
        "person": (cover.delegate if lent else cover.delegator).full_name,
        "capability": cover.capability_id,
        "meaning": definition.description if definition else "",
        "starts_at": cover.starts_at,
        "ends_at": cover.ends_at,
        "status": status,
        "end_url": f"/people/covers/{cover.pk}/revoke/"
        if may_end
        and status
        in {"In force", "Not started", "Waiting for confirmation", "Lender no longer holds this"}
        else "",
        "soon": status == "In force" and cover.ends_at - at <= SOON,
    }


@requires()
@require_safe
def covers(request: HttpRequest) -> HttpResponse:
    authority: Authority = request.authority  # type: ignore[attr-defined]
    me = authority.user
    if me is None:  # requires() has refused anonymous callers; this narrows the type
        raise Http404
    at = authority.at
    found = list(
        Delegation.objects.filter(Q(delegator=me) | Q(delegate=me))
        .filter(ends_at__gte=at - timedelta(days=HISTORY_DAYS))
        .select_related("delegator", "delegate")
        .order_by("-ends_at", "id")[: MAX_ROWS + 1]
    )
    held: dict[object, frozenset[str]] = {}

    def lender_holds(cover: Delegation) -> bool:
        if cover.delegator_id not in held:
            # Directly held only: cover the lender holds through someone else's cover is not theirs
            # to lend (permissions._held_by_delegation counts a delegation only while the
            # delegator holds the capability directly), so it would give the borrower nothing.
            held[cover.delegator_id] = (
                frozenset(_held_directly(cover.delegator, at))
                if cover.delegator.is_active
                else frozenset()
            )
        return cover.capability_id in held[cover.delegator_id]

    rows = [_row(cover, me, at, lender_holds(cover)) for cover in found[:MAX_ROWS]]
    return render(
        request,
        "clinic/covers.html",
        {
            "rows": rows,
            "more": len(found) > MAX_ROWS,
            "in_force": sum(1 for row in rows if row["status"] == "In force"),
            "ending_soon": [row for row in rows if row["soon"]],
            "as_of": at,
            "history_days": HISTORY_DAYS,
            "breadcrumb": [{"label": "Your cover"}],
        },
    )
