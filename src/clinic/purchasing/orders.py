"""Suppliers, purchase requests and orders, and order-line dispositions (S03; Q-03, Q-07, Q-17).

None of these commands posts stock or money (data model: "no stock or liability on order"), so
they do not run through the posting kernel. Each one locks its row, compares the version the
person saw (VERSION_CONFLICT otherwise: a double click or a second editor cannot both win),
writes an append-only ``OrderEvent`` and commits once.

- Approval is verbal-approval evidence: the recorder names the person who approved, how and
  when. That person must hold ``purchase.approve`` (restricted, the designated authority; USER-17
  names the doctor) at the time given. The record is what the recorder REPORTS; a native
  in-app approval is proposed future behaviour and not built.
- A line not supplied stays open until it is carried forward (its open quantity moves to a line
  on another order of the same supplier, counted as one more request) or cancelled. Nothing
  reorders automatically and no timer runs.
- Adding a line for an item that already has an open line elsewhere returns the
  OPEN_ORDER_LINE warning with those lines; it never blocks.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Final

from django.db import IntegrityError, connection, transaction
from django.db.models import Q, QuerySet, Sum

from clinic.catalogue.models import Item, UnitConversion
from clinic.identity.models import CapabilityGrant, User
from clinic.identity.permissions import Authority, effective_capabilities
from clinic.purchasing import units
from clinic.purchasing.models import (
    APPROVAL_METHOD_NAMES,
    DeliveryCheckLine,
    OrderEvent,
    PurchaseOrder,
    PurchaseOrderLine,
    PurchasingCounter,
    ReturnPolicyVersion,
    Supplier,
)
from clinic.shared.errors import ClinicError, ErrorCode, WarningCode

# Interim guards until the owner names the capabilities (proposals in the S03 task record):
# supplier records and their information-only schedule need ``purchase.request`` (proposed
# ``supplier.manage`` / ``supplier.schedule``); a return policy needs ``clinic.configure``
# (proposed ``return.policy``), as the UI track's prototypes already guard them.
SUPPLIER_EDIT: Final = "purchase.request"
POLICY_EDIT: Final = "clinic.configure"
REQUEST: Final = "purchase.request"
APPROVE: Final = "purchase.approve"
LINE_UPDATE: Final = "order.line.update"
# Orders whose lines can still be open (an order still being written counts: a second request
# for the same item is exactly what the warning is for).
LIVE_STATES: Final = ("draft", "approval_requested", "approved", "ordered")


@dataclass(frozen=True, slots=True)
class Warning:
    code: WarningCode
    message: str
    lines: tuple[PurchaseOrderLine, ...] = ()


def _invalid(message: str, **field_errors: str) -> ClinicError:
    return ClinicError(
        ErrorCode.INVALID_VALUE,
        message,
        field_errors={k: [v] for k, v in field_errors.items()} or None,
    )


def _conflict(message: str) -> ClinicError:
    return ClinicError(
        ErrorCode.VERSION_CONFLICT,
        message,
        suggested_next_action="Reload the page and compare your entries before saving again.",
    )


def _clean(text: str, limit: int) -> str:
    cleaned = " ".join(text.split())
    if len(cleaned) > limit:
        raise _invalid(f"At most {limit} characters.")
    return cleaned


def actor(authority: Authority) -> User:
    """The acting person (``Authority.require`` has already refused anyone signed out)."""
    if authority.user is None:
        raise ClinicError(ErrorCode.AUTH_EXPIRED, "Sign in again to continue.")
    return authority.user


def next_number(prefix: str) -> str:
    """The next human number for ``prefix`` (gaps allowed, never reused)."""
    PurchasingCounter.objects.bulk_create([PurchasingCounter(prefix=prefix)], ignore_conflicts=True)
    with connection.cursor() as cursor:
        cursor.execute(
            "UPDATE clinic_purchasing_purchasingcounter SET last_value = last_value + 1 "
            "WHERE prefix = %s RETURNING last_value",
            [prefix],
        )
        value = cursor.fetchone()[0]
    return f"{prefix}-{value:06d}"


def _event(
    order: PurchaseOrder,
    action: str,
    authority: Authority,
    line: PurchaseOrderLine | None = None,
    **detail: Any,
) -> None:
    OrderEvent.objects.create(
        order=order,
        line_no=line.line_no if line is not None else None,
        action=action,
        actor=actor(authority),
        at=authority.at,
        detail={key: str(value) for key, value in detail.items()},
    )


# --- suppliers --------------------------------------------------------------------------------


def create_supplier(
    authority: Authority,
    *,
    name: str,
    contact: str = "",
    usual_order_days: str = "",
    usual_delivery_days: str = "",
    order_channel: str = "",
) -> Supplier:
    authority.require(SUPPLIER_EDIT)
    cleaned = _clean(name, 120)
    if not cleaned:
        raise _invalid("Give the supplier's name.", name="Required.")
    try:
        with transaction.atomic():
            return Supplier.objects.create(
                name=cleaned,
                contact=_clean(contact, 160),
                usual_order_days=_clean(usual_order_days, 120),
                usual_delivery_days=_clean(usual_delivery_days, 120),
                order_channel=_clean(order_channel, 120),
                created_by=actor(authority),
                created_at=authority.at,
                updated_at=authority.at,
            )
    except IntegrityError:
        raise _invalid("A supplier with that name exists.", name="Already recorded.") from None


def update_supplier_schedule(
    authority: Authority,
    supplier_id: uuid.UUID | str,
    expected_version: int,
    *,
    usual_order_days: str,
    usual_delivery_days: str,
    order_channel: str,
) -> Supplier:
    """Store the supplier's usual days and channel as information only: nothing is scheduled,
    expected or reminded because of them."""
    authority.require(SUPPLIER_EDIT)
    with transaction.atomic():
        supplier = Supplier.objects.select_for_update().filter(pk=supplier_id).first()
        if supplier is None:
            raise ClinicError(ErrorCode.FORBIDDEN, "You cannot perform or view this.")
        if supplier.version != expected_version:
            raise _conflict("Someone else changed this supplier.")
        supplier.usual_order_days = _clean(usual_order_days, 120)
        supplier.usual_delivery_days = _clean(usual_delivery_days, 120)
        supplier.order_channel = _clean(order_channel, 120)
        supplier.version += 1
        supplier.updated_at = authority.at
        supplier.save(
            update_fields=[
                "usual_order_days",
                "usual_delivery_days",
                "order_channel",
                "version",
                "updated_at",
            ]
        )
    return supplier


def record_return_policy(
    authority: Authority,
    supplier: Supplier,
    *,
    status: str,
    effective_from: date,
    duration_days: int | None = None,
    eligible_items: str = "",
    evidence: str = "",
) -> ReturnPolicyVersion:
    """Add the next policy version. "unknown" carries no duration; "confirmed" needs a
    duration counted from the delivery date and the evidence it rests on."""
    authority.require(POLICY_EDIT)
    if status not in {"unknown", "confirmed"}:
        raise _invalid("Choose unknown or confirmed.", status="Required.")
    if status == "confirmed" and (not duration_days or duration_days <= 0 or not evidence.strip()):
        raise _invalid(
            "A confirmed policy needs its duration from delivery and its evidence.",
            evidence="Required for a confirmed policy.",
        )
    if status == "unknown":
        duration_days = None
    with transaction.atomic():
        Supplier.objects.select_for_update().get(pk=supplier.pk)
        latest = supplier.policies.order_by("-version").values_list("version", flat=True).first()
        return ReturnPolicyVersion.objects.create(
            supplier=supplier,
            version=(latest or 0) + 1,
            status=status,
            duration_days=duration_days,
            eligible_items=_clean(eligible_items, 300),
            evidence=_clean(evidence, 300),
            effective_from=effective_from,
            recorded_by=actor(authority),
            recorded_at=authority.at,
        )


def current_policy(supplier: Supplier, on: date) -> ReturnPolicyVersion | None:
    """The policy version in force on ``on``; ``None`` means unknown (no default period)."""
    return (
        supplier.policies.filter(effective_from__lte=on)
        .order_by("-effective_from", "-version")
        .first()
    )


# --- quantities read from posted receipts -----------------------------------------------------


def received_by_line(line_ids: Iterable[uuid.UUID]) -> dict[uuid.UUID, Decimal]:
    """Accepted base quantity of posted, unreversed receipts per order line.

    Read from the delivery-check lines of posted receipts, never stored on the order line, so
    reversing a receipt through History reopens the quantity it had received (D03-03).
    """
    ids = list(line_ids)
    if not ids:
        return {}
    rows = (
        DeliveryCheckLine.objects.filter(
            order_line__in=ids,
            check_document__status="posted",
            check_document__posted_document__reversed_by__isnull=True,
        )
        .values("order_line")
        .annotate(total=Sum("accepted_base"))
    )
    return {row["order_line"]: row["total"] or Decimal(0) for row in rows}


def open_quantity(line: PurchaseOrderLine, received: Mapping[uuid.UUID, Decimal]) -> Decimal:
    """Ordered - received - cancelled - carried, never below zero (a receipt beyond the open
    quantity is refused when it is posted, so this only floors a later reversal's effect)."""
    left = (
        line.ordered_base
        - received.get(line.pk, Decimal(0))
        - line.cancelled_base
        - line.carried_base
    )
    return max(left, Decimal(0))


def open_lines(
    item: Item | None = None, supplier: Supplier | None = None
) -> list[tuple[PurchaseOrderLine, Decimal]]:
    """Lines with an open quantity on live orders, with that quantity (T21)."""
    rows: QuerySet[PurchaseOrderLine] = (
        PurchaseOrderLine.objects.filter(
            order__status__in=LIVE_STATES, disposition__in=["open", "not_supplied"]
        )
        .select_related("order", "order__supplier", "item")
        .order_by("order__requested_at", "order__number", "line_no")
    )
    if item is not None:
        rows = rows.filter(item=item)
    if supplier is not None:
        rows = rows.filter(order__supplier=supplier)
    found = list(rows)
    received = received_by_line(line.pk for line in found)
    return [(line, quantity) for line in found if (quantity := open_quantity(line, received)) > 0]


def _open_line_warning(item: Item, exclude: PurchaseOrder) -> list[Warning]:
    others = [line for line, _ in open_lines(item=item) if line.order_id != exclude.pk]
    if not others:
        return []
    numbers = ", ".join(sorted({line.order.number for line in others}))
    return [
        Warning(
            WarningCode.OPEN_ORDER_LINE,
            f"This item already has an open order line ({numbers}). Ordering again repeats "
            "quantity that is already open; it remains possible.",
            tuple(others),
        )
    ]


# --- orders -----------------------------------------------------------------------------------


def _locked_order(order_id: uuid.UUID | str, expected_version: int) -> PurchaseOrder:
    order = (
        PurchaseOrder.objects.select_for_update(of=("self",))
        .select_related("supplier")
        .filter(pk=order_id)
        .first()
    )
    if order is None:
        raise ClinicError(ErrorCode.FORBIDDEN, "You cannot perform or view this.")
    if order.version != expected_version:
        raise _conflict("Someone else changed this order.")
    return order


def _bump(order: PurchaseOrder, at: datetime, fields: list[str]) -> None:
    order.version += 1
    order.updated_at = at
    order.save(update_fields=[*fields, "version", "updated_at"])


def create_order(
    authority: Authority, *, supplier: Supplier, needed_by: date | None = None, note: str = ""
) -> PurchaseOrder:
    authority.require(REQUEST)
    if not supplier.is_active:
        raise _invalid("That supplier is not active.", supplier="Choose an active supplier.")
    with transaction.atomic():
        order = PurchaseOrder.objects.create(
            number=next_number("PR"),
            supplier=supplier,
            needed_by=needed_by,
            note=_clean(note, 300),
            requested_by=actor(authority),
            requested_at=authority.at,
            updated_at=authority.at,
        )
        _event(order, "order.create", authority, supplier=supplier.pk)
    return order


def add_line(
    authority: Authority,
    order_id: uuid.UUID | str,
    expected_version: int,
    *,
    item: Item,
    conversion: UnitConversion | None,
    quantity: object,
) -> tuple[PurchaseOrderLine, list[Warning]]:
    """Add a requested line to a draft order. Returns the OPEN_ORDER_LINE warning when the item
    already has an open line on another live order; the line is added either way."""
    authority.require(REQUEST)
    if not item.is_active:
        raise _invalid("That item is not active.", item="Choose an active item.")
    converted = units.convert(item, conversion, quantity, field="quantity")
    with transaction.atomic():
        order = _locked_order(order_id, expected_version)
        if order.status != "draft":
            raise _invalid("Lines are added while the request is a draft.")
        number = (order.lines.order_by("-line_no").values_list("line_no", flat=True).first()) or 0
        line = PurchaseOrderLine.objects.create(
            order=order,
            line_no=number + 1,
            item=item,
            conversion=conversion,
            unit_label=converted.unit_label,
            entered_quantity=converted.entered,
            ordered_base=converted.base,
        )
        _bump(order, authority.at, [])
        _event(order, "line.add", authority, line, item=item.pk, base=converted.base)
        warnings = _open_line_warning(item, order)
    return line, warnings


def remove_line(
    authority: Authority,
    order_id: uuid.UUID | str,
    expected_version: int,
    *,
    line_id: uuid.UUID | str,
) -> None:
    """Take a line off a draft order (nothing was ordered yet). The event keeps what it was."""
    authority.require(REQUEST)
    with transaction.atomic():
        order = _locked_order(order_id, expected_version)
        if order.status != "draft":
            raise _invalid("Lines are removed only while the request is a draft.")
        line = order.lines.filter(pk=line_id, carried_from__isnull=True).first()
        if line is None:
            raise _invalid("That line cannot be removed here; cancel it instead.")
        _event(order, "line.remove", authority, line, item=line.item_id, base=line.ordered_base)
        line.delete()
        _bump(order, authority.at, [])


def request_approval(
    authority: Authority, order_id: uuid.UUID | str, expected_version: int
) -> PurchaseOrder:
    authority.require(REQUEST)
    with transaction.atomic():
        order = _locked_order(order_id, expected_version)
        if order.status != "draft":
            raise _invalid("Only a draft request is sent for approval.")
        if not order.lines.exists():
            raise _invalid("Add at least one line first.")
        order.status = "approval_requested"
        order.approval_requested_at = authority.at
        _bump(order, authority.at, ["status", "approval_requested_at"])
        _event(order, "order.approval_requested", authority)
    return order


def acted_on(order: PurchaseOrder) -> set[object]:
    """Everyone who acted on the request: its requester and every actor of its events."""
    actors = set(OrderEvent.objects.filter(order=order).values_list("actor_id", flat=True))
    return actors | {order.requested_by_id}


def _reviewed_grant_at(approver: User, at: datetime) -> bool:
    """A ``purchase.approve`` grant in force at ``at`` that had been reviewed by then (S03 gate
    X3; since D01-27 the identity check also requires the review by then, so this is a second
    guard)."""
    return CapabilityGrant.objects.filter(
        Q(effective_until__isnull=True) | Q(effective_until__gt=at),
        user=approver,
        capability_id=APPROVE,
        revoked_at__isnull=True,
        effective_from__lte=at,
        reviewed_at__lte=at,
    ).exists()


def record_verbal_approval(
    authority: Authority,
    order_id: uuid.UUID | str,
    expected_version: int,
    *,
    approver: User,
    method: str,
    given_at: datetime,
    note: str = "",
) -> PurchaseOrder:
    """Record that ``approver`` approved this request outside the application (evidence).

    The recorder needs ``purchase.request`` (or ``purchase.approve``) in an MFA-verified session,
    because the record stands for a restricted approval. The approver is never the recorder nor
    anyone who acted on the request (its events: creating it, adding or removing lines, asking
    for approval); no self-approval exception exists. The approver must hold ``purchase.approve``
    at ``given_at`` from a grant already reviewed then, and still hold it now; ``given_at`` lies
    between the request for approval (to the minute, the form's precision) and now. The record
    keeps both names, the method and both times; it is the recorder's account, not a signature.
    """
    if not (authority.has(REQUEST) or authority.has(APPROVE)):
        authority.require(REQUEST)
    if not authority.mfa_verified:
        raise ClinicError(
            ErrorCode.FORBIDDEN,
            "Recording a purchase approval needs a verified sign-in.",
            suggested_next_action="Confirm your second factor, then record the approval.",
        )
    if method not in APPROVAL_METHOD_NAMES:
        raise _invalid("Choose how the approval was given.", approval_method="Required.")
    if given_at > authority.at:
        raise _invalid("The approval time cannot be in the future.", given_at="Use the time.")
    if approver.pk == actor(authority).pk:
        raise _invalid(
            "The approver cannot record their own approval; someone else records it.",
            approver="Name the person who approved.",
        )
    if (
        not approver.is_active
        or not _reviewed_grant_at(approver, given_at)
        or not all(
            APPROVE in effective_capabilities(approver, mfa_verified=True, at=moment)
            for moment in (given_at, authority.at)
        )
    ):
        raise _invalid(
            "That person could not approve purchases at that time.",
            approver="Name the person who holds purchase approval.",
        )
    with transaction.atomic():
        order = _locked_order(order_id, expected_version)
        if order.status != "approval_requested":
            raise _invalid("Only a request awaiting approval can be approved.")
        if approver.pk in acted_on(order):
            raise _invalid(
                "Someone who asked for or prepared this purchase cannot approve it.",
                approver="Name another person who holds purchase approval.",
            )
        asked = (order.approval_requested_at or order.requested_at).replace(second=0, microsecond=0)
        if given_at < asked:
            raise _invalid(
                "The approval cannot be earlier than the request for approval.",
                given_at="Use the time the approval was given.",
            )
        order.status = "approved"
        order.approved_by = approver
        order.approval_method = method
        order.approval_given_at = given_at
        order.approval_note = _clean(note, 300)
        order.approval_recorded_by = actor(authority)
        order.approval_recorded_at = authority.at
        _bump(
            order,
            authority.at,
            [
                "status",
                "approved_by",
                "approval_method",
                "approval_given_at",
                "approval_note",
                "approval_recorded_by",
                "approval_recorded_at",
            ],
        )
        _event(
            order,
            "order.approval_recorded",
            authority,
            approver=approver.pk,
            method=method,
            given_at=given_at.isoformat(),
        )
    return order


def mark_ordered(
    authority: Authority, order_id: uuid.UUID | str, expected_version: int, *, reference: str = ""
) -> PurchaseOrder:
    """The approved request was sent to the supplier (by phone, message, in person)."""
    authority.require(REQUEST)
    with transaction.atomic():
        order = _locked_order(order_id, expected_version)
        if order.status != "approved":
            raise _invalid("Only an approved request is marked as ordered.")
        order.status = "ordered"
        order.ordered_by = actor(authority)
        order.ordered_at = authority.at
        order.order_reference = _clean(reference, 120)
        _bump(order, authority.at, ["status", "ordered_by", "ordered_at", "order_reference"])
        _event(order, "order.ordered", authority, reference=order.order_reference)
    return order


def cancel_order(
    authority: Authority, order_id: uuid.UUID | str, expected_version: int, *, reason: str
) -> PurchaseOrder:
    """Cancel a request or order that has received nothing; its lines close with it."""
    if not (authority.has(REQUEST) or authority.has(APPROVE)):
        authority.require(REQUEST)
    cleaned = _clean(reason, 300)
    if not cleaned:
        raise _invalid("Give a reason for cancelling.", reason="Required.")
    with transaction.atomic():
        order = _locked_order(order_id, expected_version)
        if order.status == "cancelled":
            raise _invalid("This order is already cancelled.")
        lines = list(order.lines.select_for_update().order_by("id"))
        received = received_by_line(line.pk for line in lines)
        if any(received.get(line.pk, Decimal(0)) > 0 for line in lines):
            raise _invalid("Goods were received on this order; cancel its open lines instead.")
        if order.deliveries.filter(status="draft").exists():
            raise _invalid(
                "A delivery check against this order is not posted yet; post or abandon it "
                "before cancelling the order."
            )
        order.status = "cancelled"
        order.cancel_reason = cleaned
        _bump(order, authority.at, ["status", "cancel_reason"])
        _event(order, "order.cancel", authority, reason=cleaned)
    return order


# --- line dispositions (Q-17, T21) ------------------------------------------------------------


def set_disposition(
    authority: Authority,
    line_id: uuid.UUID | str,
    expected_version: int,
    *,
    disposition: str,
    note: str = "",
    target_order: PurchaseOrder | None = None,
) -> tuple[PurchaseOrderLine, list[Warning]]:
    """Record what happened to an ordered line the supplier did not deliver in full.

    - ``not_supplied``: the line stays open (no timer, no automatic reorder);
    - ``carry_forward``: the open quantity moves to a new line on ``target_order`` (a draft of
      the same supplier) with one more request counted; this line closes;
    - ``cancel``: the open quantity is cancelled; this line closes.
    """
    authority.require(LINE_UPDATE)
    if disposition not in {"not_supplied", "carry_forward", "cancel"}:
        raise _invalid("Choose not supplied, carry forward or cancel.", disposition="Required.")
    cleaned = _clean(note, 300)
    warnings: list[Warning] = []
    with transaction.atomic():
        # Documents first: the line's order, then a target order, then the line (sorted ids).
        line = PurchaseOrderLine.objects.select_related("order", "item").filter(pk=line_id).first()
        if line is None:
            raise ClinicError(ErrorCode.FORBIDDEN, "You cannot perform or view this.")
        orders = {line.order_id}
        if target_order is not None:
            orders.add(target_order.pk)
        locked = {
            order.pk: order
            for order in PurchaseOrder.objects.select_for_update()
            .filter(pk__in=sorted(orders, key=str))
            .order_by("id")
        }
        line = PurchaseOrderLine.objects.select_for_update().select_related("item").get(pk=line.pk)
        order = locked[line.order_id]
        if line.version != expected_version:
            raise _conflict("Someone else changed this line.")
        if order.status != "ordered":
            raise _invalid("Only a line of an order sent to the supplier has a disposition.")
        if line.disposition in {"carried_forward", "cancelled"}:
            raise _invalid("This line is already closed.")
        open_now = open_quantity(line, received_by_line([line.pk]))
        if open_now <= 0:
            raise _invalid("Nothing is open on this line.")
        fields = ["disposition", "supplier_note", "disposition_by", "disposition_at", "version"]
        if disposition == "not_supplied":
            line.disposition = "not_supplied"
        elif disposition == "cancel":
            line.disposition = "cancelled"
            line.cancelled_base += open_now
            fields.append("cancelled_base")
        else:
            target = locked.get(target_order.pk) if target_order is not None else None
            if target is None:
                raise _invalid("Choose the request to carry this line to.", target="Required.")
            if target.pk == order.pk or target.status != "draft":
                raise _invalid("Carry the line to a draft request.", target="Choose a draft.")
            if target.supplier_id != order.supplier_id:
                raise _invalid("Carry the line to a request for the same supplier.")
            if target.lines.filter(carried_from=line).exists():
                raise _invalid("This line was already carried forward.")
            number = target.lines.order_by("-line_no").values_list("line_no", flat=True).first()
            # The open quantity moves in base units: it need not be a whole number of packs.
            carried = PurchaseOrderLine.objects.create(
                order=target,
                line_no=(number or 0) + 1,
                item=line.item,
                conversion=None,
                unit_label=line.item.base_unit,
                entered_quantity=open_now,
                ordered_base=open_now,
                times_requested=line.times_requested + 1,
                carried_from=line,
                supplier_note=cleaned,
            )
            line.disposition = "carried_forward"
            line.carried_base += open_now
            fields.append("carried_base")
            _bump(target, authority.at, [])
            _event(target, "line.carried_in", authority, carried, source=line.pk, base=open_now)
        line.supplier_note = cleaned
        line.disposition_by = actor(authority)
        line.disposition_at = authority.at
        line.version += 1
        line.save(update_fields=fields)
        _event(order, f"line.{disposition}", authority, line, open=open_now, note=cleaned)
        if disposition == "not_supplied":
            warnings = _open_line_warning(line.item, order)
    return line, warnings
