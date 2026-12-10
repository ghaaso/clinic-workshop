"""Per-item reconciliation mode and variance review level (S05; UI-66; notebook sections 4.2
and 4.5, PROPOSED).

An item's mode is full capture or count-derived; blank means the clinic default (S04's
``IssuingSettings``). The mode in force when a count is saved is recorded on the count and is
the mode of the period that count opens, so a change takes effect only at the next count
boundary and each period has exactly one mode. That holds for a counted medicine; for a medicine
not yet counted, a change applies at the counter at once (its issues post under its configured
mode, ``issuing.issues.posting_mode``, D04-32). A change is refused while a count of the item is
in progress. The variance review level is a quantity: a period difference at or beyond it is
marked for review (informative; nothing is blocked by it; who reviews is Q-03). It is not the
plan's reorder "review level" (UI-04, UI-10), which stays unbuilt (gate G05-06).

Both are catalogue fields (catalogue migration 0003, additive) changed with ``clinic.configure``
(interim; ``item.mode`` is proposed). They are written with a queryset update that leaves the
item's version alone, so drafts that froze the item version stay valid.
"""

from __future__ import annotations

import uuid
from decimal import Decimal, InvalidOperation
from typing import Any, Final

from django.db import transaction

from clinic.catalogue.models import Item
from clinic.identity.permissions import Authority
from clinic.issuing.issues import item_mode
from clinic.operations import faults
from clinic.operations.models import AuditEvent
from clinic.reconciliation.models import MODE_NAMES, Count
from clinic.shared.errors import ClinicError, ErrorCode

CONFIGURE: Final = "clinic.configure"


def mode_for(item: Item) -> str:
    """The item's own mode, or the clinic default when it has none (S04's ``item_mode``, which
    issue posting asks too; G05-23)."""
    return item_mode(item)


def variance_review_level(item: Item) -> Decimal | None:
    level = getattr(item, "variance_review_level", None)
    return Decimal(level) if level is not None else None


def needs_review(item: Item, difference: Decimal) -> bool:
    level = variance_review_level(item)
    return level is not None and abs(difference) >= level


def _invalid(message: str, **field_errors: str) -> ClinicError:
    return ClinicError(
        ErrorCode.INVALID_VALUE,
        message,
        field_errors={key: [value] for key, value in field_errors.items()} or None,
    )


def _level(value: object) -> Decimal | None:
    if value in (None, ""):
        return None
    try:
        level = Decimal(str(value).strip())
    except InvalidOperation as error:
        raise _invalid(
            "Enter the variance review level as a quantity.", variance_review_level="A number."
        ) from error
    if not level.is_finite() or level <= 0 or level != level.quantize(Decimal("0.000001")):
        raise _invalid(
            "The variance review level is a quantity above zero.",
            variance_review_level="More than zero.",
        )
    return level


def set_item_mode(
    authority: Authority,
    item_id: uuid.UUID | str,
    *,
    mode: str,
    level: object,
    expected_mode: str,
    expected_level: object,
) -> Item:
    """Set an item's mode (blank for the clinic default) and variance review level, optimistically
    against the values the person saw."""
    authority.require(CONFIGURE)
    if mode not in ("", *MODE_NAMES):
        raise _invalid("Choose full capture, count-derived or the clinic default.", mode="Choose.")
    new_level = _level(level)
    seen_level = _level(expected_level)
    with transaction.atomic():
        item = Item.objects.select_for_update().filter(pk=item_id).first()
        if item is None:
            raise ClinicError(ErrorCode.FORBIDDEN, "You cannot perform or view this.")
        before: dict[str, Any] = {
            "mode": item.reconciliation_mode,
            "variance_review_level": str(item.variance_review_level)
            if item.variance_review_level is not None
            else "",
        }
        if item.reconciliation_mode != expected_mode or item.variance_review_level != seen_level:
            raise ClinicError(ErrorCode.VERSION_CONFLICT, "Someone else changed this setting.")
        if Count.objects.filter(item=item, status="draft").exists():
            raise ClinicError(
                ErrorCode.COUNT_IN_PROGRESS,
                "A count of this medicine is in progress; change the mode after it is saved.",
            )
        Item.objects.filter(pk=item.pk).update(
            reconciliation_mode=mode, variance_review_level=new_level
        )
        if authority.user is None:
            raise ClinicError(ErrorCode.AUTH_EXPIRED, "Sign in again to continue.")
        AuditEvent.objects.create(
            at=authority.at,
            action="reconciliation.item_mode.set",
            outcome="ok",
            classification="stock",
            actor=authority.user,
            change={
                "item": str(item.pk),
                "before": before,
                "after": {"mode": mode, "variance_review_level": str(new_level or "")},
            },
        )
        faults.checkpoint("item_mode.after_update")
        item.refresh_from_db()
        return item
