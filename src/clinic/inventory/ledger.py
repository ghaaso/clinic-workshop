"""The stock ledger: the only code that writes movements, layers, allocations and balances.

Called by posting commands inside :func:`clinic.operations.kernel.run_command` (data model,
"Stock posting algorithm and concurrency", steps 3 to 6):

- Lock order: documents first (the kernel), then the items of pack versions a line uses
  (freezing them), then stock scopes in sorted (item, location) order, then balances in
  sorted (batch, location) order, then layers in FIFO order. Missing scope and balance rows
  are created with a conflict-safe insert before locking. A command that makes more than one
  stock call (lines and a transfer, or several transfers) first calls :func:`lock_holdings`
  with everything those calls touch, so it takes each kind of lock in one sorted batch rather
  than one batch per call (review R5); the later calls find their rows already locked.
- Each movement takes the next sequence of its scope while the scope row is locked, so the
  scope sequence is a committed order (count cutoffs, S05).
- A positive line creates a receipt layer with its cost (unknown cost stays NULL) and origin
  date. A negative line consumes the batch's layers at that location FIFO by posting sequence
  (the layer's scope sequence, then id; root gate G02-03) and records that its document
  depends on each layer's creating document (reversal guard). The origin date is recorded
  history (never after the document's posting date) and does not change the order. No
  negative stock: a shortfall is INSUFFICIENT_STOCK and nothing is written.
- A transfer moves layers to the target as child layers that keep cost and origin date.
- A reversal is the opposite movement: a created layer must be untouched and is consumed back;
  consumed quantity is given back to the very layers it came from (negative allocations), so
  provenance never changes.

Balances, layer remainders and scope sequences are projections; deferred database triggers
(migration 0005) check at commit that each balance equals its movements and its layers, and
that each movement equals its layer and allocations. :func:`verify_projections` repeats those
checks for the verification job.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Final

from django.db import connection

from clinic.catalogue.models import UnitConversion
from clinic.catalogue.services import freeze_conversion
from clinic.inventory.models import (
    Batch,
    LayerAllocation,
    Location,
    StockBalance,
    StockLayer,
    StockMovement,
    StockScope,
)
from clinic.operations.kernel import Posting
from clinic.operations.models import PostedDocument
from clinic.shared.errors import ClinicError, ErrorCode
from clinic.shared.quantity import Quantity, exact_decimal, to_stored_scale

ORDINARY_KINDS: Final = frozenset({"receipt", "issue", "return", "adjustment", "opening"})
DEPENDS_ON_LAYER: Final = "consumes_layer"


@dataclass(frozen=True, slots=True)
class StockLine:
    """One requested change: ``delta`` base units of ``batch`` at ``location`` (signed)."""

    line_no: int
    kind: str
    batch: Batch
    location: Location
    delta: object
    unit_cost: object | None = None
    origin_date: date | None = None
    entered_quantity: object | None = None
    conversion: UnitConversion | None = None
    reason: str = ""


def _invalid(message: str, line: int | None = None) -> ClinicError:
    fields = {f"line-{line}": [message]} if line is not None else None
    return ClinicError(ErrorCode.INVALID_VALUE, message, field_errors=fields)


def _base_quantity(line_no: int, batch: Batch, value: object) -> Decimal:
    item = batch.item
    amount = Quantity.of(value, item.base_unit).require_multiple_of(item.quantum).amount
    if amount == 0:
        raise _invalid("A stock line needs a quantity other than zero.", line_no)
    return amount


# --- locking ----------------------------------------------------------------------------------


def lock_holdings(
    posting: Posting,
    holdings: Iterable[tuple[Batch, Location]],
    conversions: Iterable[UnitConversion] = (),
) -> None:
    """Take every item, scope and balance lock a command's several stock calls will need.

    ``holdings`` are the (batch, location) pairs of all its lines and both ends of all its
    transfers; ``conversions`` the pack versions its lines use. Call it once, before the first
    stock call and after any document is opened.
    """
    freeze_conversions(posting, conversions)
    pairs = list(holdings)
    scopes = lock_scopes((batch.item_id, location.pk) for batch, location in pairs)
    lock_balances(((batch.pk, location.pk) for batch, location in pairs), scopes)


def freeze_conversions(posting: Posting, conversions: Iterable[UnitConversion]) -> None:
    """Freeze the pack versions a command's lines use, locking their items in sorted order.

    Items come before scopes (documents, items, scopes, ...): a command that locks scopes itself
    before ``lock_holdings`` calls this first (root gate KF-08), so ``lock_holdings`` finds them
    frozen and takes no item lock after the scopes."""
    used = {conversion.pk: conversion for conversion in conversions}
    for conversion in sorted(used.values(), key=lambda c: (str(c.item_id), str(c.pk))):
        # A pack version used by a posted line never changes again (S01 D01-13); this locks its
        # item row in sorted order, before any stock scope (documents, items, scopes, ...).
        freeze_conversion(conversion, at=posting.ctx.at)


def _missing_scopes(wanted: Sequence[tuple[str, str]]) -> list[tuple[str, str]]:
    """The wanted (item, location) pairs that have no scope row yet (a plain read, no wait)."""
    items = {item for item, _ in wanted}
    existing = {
        (str(item), str(location))
        for item, location in StockScope.objects.filter(item_id__in=items).values_list(
            "item_id", "location_id"
        )
    }
    return [pair for pair in wanted if pair not in existing]


def lock_scopes(pairs: Iterable[tuple[object, object]]) -> dict[tuple[object, object], StockScope]:
    """Create missing scope rows, then lock all of them in sorted (item, location) order.

    Only rows that do not exist yet are inserted (G05-24, S05 proposal 10): an
    ``INSERT ... ON CONFLICT DO NOTHING`` against an existing row that another transaction is
    updating waits for that transaction, a second wait before the documented one. The
    remaining wait on insert is for a row another transaction is creating at the same moment,
    which the lock below would wait for anyway. A missing row is inserted just before its own
    lock, inside the sorted loop, so creating a scope is in the lock order too (review P3-1: an
    insert of every missing row before the first lock could wait, out of order, for a
    transaction that already holds an earlier scope and wants the same new one).
    """
    wanted = sorted({(str(item), str(location)) for item, location in pairs})
    missing = set(_missing_scopes(wanted))
    scopes: dict[tuple[object, object], StockScope] = {}
    for item, location in wanted:
        if (item, location) in missing:
            StockScope.objects.bulk_create(
                [StockScope(item_id=item, location_id=location)], ignore_conflicts=True
            )
        # One row at a time in the sorted order, so every command takes these locks in the
        # same sequence (no deadlock between two multi-scope postings).
        scope = StockScope.objects.select_for_update().get(item_id=item, location_id=location)
        scopes[(item, location)] = scope
    for scope in scopes.values():
        if scope.gate_reference is not None:
            raise ClinicError(
                ErrorCode.COUNT_IN_PROGRESS,
                "This item is being counted at this location.",
                suggested_next_action="Choose another task or ask for the count to be released.",
            )
        if scope.review_required_at is not None:
            raise ClinicError(
                ErrorCode.INVALID_VALUE,
                "This stock is read-only while a recorded difference is reviewed.",
                suggested_next_action="Ask the maintainer; nothing was posted.",
            )
    return scopes


def set_gate(scopes: Iterable[StockScope], reference: uuid.UUID, *, at: datetime) -> None:
    """Gate ``scopes`` for ``reference`` (an S05 count): no movement posts into them until the
    gate is released (G05-24, S05 proposal 11; the ledger stays the only writer of its table).

    The caller holds every scope's lock (``lock_scopes``, which also refuses a scope already
    gated); a scope gated meanwhile by anything else is a programming error.
    """
    ids = sorted({str(scope.pk) for scope in scopes})
    gated = StockScope.objects.filter(pk__in=ids, gate_reference__isnull=True).update(
        gate_reference=reference, gated_at=at
    )
    if gated != len(ids):
        raise RuntimeError(f"{len(ids) - gated} scope(s) were already gated or do not exist.")


def release_gate(scopes: Iterable[StockScope], reference: uuid.UUID) -> None:
    """Release the gate ``reference`` set on ``scopes`` (the caller holds their locks)."""
    ids = sorted({str(scope.pk) for scope in scopes})
    released = StockScope.objects.filter(pk__in=ids, gate_reference=reference).update(
        gate_reference=None, gated_at=None
    )
    if released != len(ids):
        raise RuntimeError(f"{len(ids) - released} scope(s) are not gated by {reference}.")


def lock_balances(
    pairs: Iterable[tuple[object, object]], scopes: dict[tuple[object, object], StockScope]
) -> dict[tuple[str, str], StockBalance]:
    """Create missing balance rows (zero), then lock them in sorted (batch, location) order."""
    wanted = sorted({(str(batch), str(location)) for batch, location in pairs})
    rows = []
    for batch_id, location_id in wanted:
        item_id = Batch.objects.values_list("item_id", flat=True).get(pk=batch_id)
        scope = scopes[(str(item_id), location_id)]
        rows.append(StockBalance(scope=scope, batch_id=batch_id, location_id=location_id))
    StockBalance.objects.bulk_create(rows, ignore_conflicts=True)
    balances: dict[tuple[str, str], StockBalance] = {}
    for batch_id, location_id in wanted:
        balances[(batch_id, location_id)] = StockBalance.objects.select_for_update().get(
            batch_id=batch_id, location_id=location_id
        )
    return balances


def _next_sequence(scope: StockScope) -> int:
    scope.last_sequence += 1
    StockScope.objects.filter(pk=scope.pk).update(last_sequence=scope.last_sequence)
    return scope.last_sequence


def _movement(
    posting: Posting,
    document: PostedDocument,
    scope: StockScope,
    batch: Batch,
    location: Location,
    *,
    line_no: int,
    effect: str,
    kind: str,
    delta: Decimal,
    reversal_of: StockMovement | None = None,
    entered_quantity: Decimal | None = None,
    conversion: UnitConversion | None = None,
    reason: str = "",
) -> StockMovement:
    sequence = _next_sequence(scope)
    return StockMovement.objects.create(
        document=document,
        line_no=line_no,
        effect=effect,
        kind=kind,
        scope=scope,
        sequence=sequence,
        item_id=batch.item_id,
        batch=batch,
        location=location,
        delta=delta,
        entered_quantity=entered_quantity,
        conversion=conversion,
        reason=reason[:64],
        reversal_of=reversal_of,
        posted_at=posting.ctx.at,
    )


def _apply_to_balance(balance: StockBalance, movement: StockMovement) -> None:
    balance.quantity = to_stored_scale(balance.quantity + movement.delta, what="Balance")
    balance.last_sequence = movement.sequence
    balance.save(update_fields=["quantity", "last_sequence"])


def _consume(
    posting: Posting,
    document: PostedDocument,
    movement: StockMovement,
    needed: Decimal,
    line_no: int,
) -> list[tuple[StockLayer, Decimal]]:
    """Allocate ``needed`` from the holding's layers in posting order; refuse any shortfall."""
    layers = list(
        StockLayer.objects.select_for_update(of=("self",))
        .filter(batch_id=movement.batch_id, location_id=movement.location_id, remaining__gt=0)
        .order_by("origin_sequence", "id")
        .select_related("created_by__document")
    )
    if sum((layer.remaining for layer in layers), Decimal(0)) < needed:
        raise ClinicError(
            ErrorCode.INSUFFICIENT_STOCK,
            "Available quantity changed; review this line.",
            field_errors={f"line-{line_no}": ["Not enough of this batch here."]},
            suggested_next_action="Refresh the batch quantities; the medicine is not switched.",
        )
    taken: list[tuple[StockLayer, Decimal]] = []
    left = needed
    for layer in layers:
        if left == 0:
            break
        quantity = min(layer.remaining, left)
        LayerAllocation.objects.create(movement=movement, layer=layer, quantity=quantity)
        layer.remaining -= quantity
        layer.save(update_fields=["remaining"])
        posting.depends_on(document, layer.created_by.document, DEPENDS_ON_LAYER)
        taken.append((layer, quantity))
        left -= quantity
    return taken


# --- posting ----------------------------------------------------------------------------------


def post_lines(
    posting: Posting, document: PostedDocument, lines: Sequence[StockLine]
) -> list[StockMovement]:
    """Post receipt, issue, return, adjustment or opening lines of one document atomically."""
    posting.require_own(document)
    if not lines:
        raise _invalid("A stock document needs at least one line.")
    prepared: list[tuple[StockLine, Decimal, Decimal | None]] = []
    for line in lines:
        if line.kind not in ORDINARY_KINDS:
            raise _invalid(f"Unknown stock line kind {line.kind!r}.", line.line_no)
        if not line.location.is_active:
            raise _invalid("That location is not active.", line.line_no)
        delta = _base_quantity(line.line_no, line.batch, line.delta)
        cost = None
        if line.unit_cost is not None:
            cost = to_stored_scale(exact_decimal(line.unit_cost, what="Unit cost"), what="Cost")
            if cost < 0:
                raise _invalid("A unit cost cannot be negative.", line.line_no)
        if delta < 0 and cost is not None:
            raise _invalid("Only incoming stock carries a cost.", line.line_no)
        if line.origin_date is not None and (delta < 0 or line.origin_date > document.posting_date):
            raise _invalid(
                "Only incoming stock has an origin date, on or before the posting date.",
                line.line_no,
            )
        if line.conversion is not None and line.conversion.item_id != line.batch.item_id:
            raise _invalid("That pack belongs to another item.", line.line_no)
        prepared.append((line, delta, cost))
    freeze_conversions(posting, (line.conversion for line in lines if line.conversion))
    scopes = lock_scopes((line.batch.item_id, line.location.pk) for line, _, _ in prepared)
    balances = lock_balances(((line.batch.pk, line.location.pk) for line, _, _ in prepared), scopes)
    movements: list[StockMovement] = []
    for line, delta, cost in prepared:
        scope = scopes[(str(line.batch.item_id), str(line.location.pk))]
        entered = (
            None
            if line.entered_quantity is None
            else to_stored_scale(exact_decimal(line.entered_quantity, what="Entered"), what="Qty")
        )
        movement = _movement(
            posting,
            document,
            scope,
            line.batch,
            line.location,
            line_no=line.line_no,
            effect="main",
            kind=line.kind,
            delta=delta,
            entered_quantity=entered,
            conversion=line.conversion,
            reason=line.reason,
        )
        if delta > 0:
            StockLayer.objects.create(
                created_by=movement,
                batch=line.batch,
                location=line.location,
                original=delta,
                remaining=delta,
                unit_cost=cost,
                origin_date=line.origin_date or document.posting_date,
                origin_sequence=movement.sequence,
            )
        else:
            _consume(posting, document, movement, -delta, line.line_no)
        _apply_to_balance(balances[(str(line.batch.pk), str(line.location.pk))], movement)
        movements.append(movement)
    posting.checkpoint("after_movements")
    return movements


def transfer(
    posting: Posting,
    document: PostedDocument,
    *,
    line_no: int,
    batch: Batch,
    source: Location,
    target: Location,
    quantity: object,
) -> list[StockMovement]:
    """Move stock of one batch between locations, keeping each layer's cost and origin."""
    posting.require_own(document)
    if source.pk == target.pk:
        raise _invalid("Choose two different locations.", line_no)
    if not (source.is_active and target.is_active):
        raise _invalid("Both locations must be active.", line_no)
    amount = _base_quantity(line_no, batch, quantity)
    if amount < 0:
        raise _invalid("A transfer quantity is positive.", line_no)
    pairs = [(batch.item_id, source.pk), (batch.item_id, target.pk)]
    scopes = lock_scopes(pairs)
    balances = lock_balances([(batch.pk, source.pk), (batch.pk, target.pk)], scopes)
    out = _movement(
        posting,
        document,
        scopes[(str(batch.item_id), str(source.pk))],
        batch,
        source,
        line_no=line_no,
        effect="out",
        kind="transfer_out",
        delta=-amount,
    )
    taken = _consume(posting, document, out, amount, line_no)
    _apply_to_balance(balances[(str(batch.pk), str(source.pk))], out)
    movements = [out]
    target_scope = scopes[(str(batch.item_id), str(target.pk))]
    for index, (parent, part) in enumerate(taken, start=1):
        incoming = _movement(
            posting,
            document,
            target_scope,
            batch,
            target,
            line_no=line_no,
            effect=f"in{index}",
            kind="transfer_in",
            delta=part,
        )
        StockLayer.objects.create(
            created_by=incoming,
            batch=batch,
            location=target,
            original=part,
            remaining=part,
            unit_cost=parent.unit_cost,
            origin_date=parent.origin_date,
            origin_sequence=incoming.sequence,
            parent=parent,
        )
        _apply_to_balance(balances[(str(batch.pk), str(target.pk))], incoming)
        movements.append(incoming)
    posting.checkpoint("after_movements")
    return movements


def reverse_stock(
    posting: Posting, original: PostedDocument, reversal: PostedDocument
) -> list[StockMovement]:
    """Post the exact opposite of every movement of ``original`` under ``reversal``.

    A layer the original created must still hold all of its quantity (otherwise a later
    document consumed it: DEPENDENT_POSTINGS); consumed quantity goes back to the layers it was
    taken from.
    """
    posting.require_own(reversal)
    moved = list(
        StockMovement.objects.filter(document=original)
        .select_related("batch")
        .order_by("line_no", "effect")
    )
    if not moved:
        return []
    scopes = lock_scopes((m.item_id, m.location_id) for m in moved)
    balances = lock_balances(((m.batch_id, m.location_id) for m in moved), scopes)
    created = {
        layer.created_by_id: layer
        for layer in StockLayer.objects.select_for_update()
        .filter(created_by__in=[m.pk for m in moved])
        .order_by("id")
    }
    taken = list(LayerAllocation.objects.filter(movement__in=[m.pk for m in moved]).order_by("id"))
    # Quantity the original itself took from a layer it created comes back with this reversal,
    # so it does not block (root gate G02-13); only later documents' consumption does.
    own: dict[object, Decimal] = {}
    for allocation in taken:
        own[allocation.layer_id] = own.get(allocation.layer_id, Decimal(0)) + allocation.quantity
    blocked = [
        layer
        for layer in created.values()
        if layer.remaining + own.get(layer.pk, Decimal(0)) != layer.original
    ]
    if blocked:
        raise ClinicError(
            ErrorCode.DEPENDENT_POSTINGS,
            "Stock from this document was already used by later postings.",
            suggested_next_action="Reverse the dependent postings first; nothing was changed.",
        )
    by_movement: dict[object, list[LayerAllocation]] = {}
    for allocation in taken:
        by_movement.setdefault(allocation.movement_id, []).append(allocation)
    # Undo in reverse order of posting so a transfer's incoming layers go before its outgoing.
    reversed_movements: list[StockMovement] = []
    for movement in sorted(moved, key=lambda m: m.sequence, reverse=True):
        scope = scopes[(str(movement.item_id), str(movement.location_id))]
        opposite = _movement(
            posting,
            reversal,
            scope,
            movement.batch,
            movement.location,
            line_no=movement.line_no,
            effect=movement.effect,
            kind="reversal",
            delta=-movement.delta,
            reversal_of=movement,
        )
        layer = created.get(movement.pk)
        if layer is not None:
            LayerAllocation.objects.create(movement=opposite, layer=layer, quantity=layer.original)
            layer.remaining = Decimal(0)
            layer.save(update_fields=["remaining"])
        for allocation in by_movement.get(movement.pk, []):
            restored = StockLayer.objects.select_for_update().get(pk=allocation.layer_id)
            LayerAllocation.objects.create(
                movement=opposite,
                layer=restored,
                quantity=-allocation.quantity,
                reversal_of=allocation,
            )
            restored.remaining += allocation.quantity
            restored.save(update_fields=["remaining"])
        _apply_to_balance(balances[(str(movement.batch_id), str(movement.location_id))], opposite)
        reversed_movements.append(opposite)
    posting.checkpoint("after_movements")
    return reversed_movements


# --- reading and verification -----------------------------------------------------------------


def on_hand(batch: Batch, location: Location) -> Decimal:
    row = StockBalance.objects.filter(batch=batch, location=location).first()
    return row.quantity if row is not None else Decimal(0)


_VERIFY_SQL: Final = """
WITH moved AS (
    SELECT batch_id, location_id, SUM(delta) AS total
    FROM clinic_inventory_stockmovement GROUP BY batch_id, location_id
), layered AS (
    SELECT batch_id, location_id, SUM(remaining) AS total
    FROM clinic_inventory_stocklayer GROUP BY batch_id, location_id
)
SELECT b.scope_id
FROM clinic_inventory_stockbalance b
LEFT JOIN moved m ON m.batch_id = b.batch_id AND m.location_id = b.location_id
LEFT JOIN layered l ON l.batch_id = b.batch_id AND l.location_id = b.location_id
WHERE b.quantity <> COALESCE(m.total, 0) OR b.quantity <> COALESCE(l.total, 0)
UNION
SELECT s.id FROM clinic_inventory_stockscope s
WHERE s.last_sequence <> COALESCE(
    (SELECT MAX(sequence) FROM clinic_inventory_stockmovement mv WHERE mv.scope_id = s.id), 0)
UNION
SELECT DISTINCT b.scope_id
FROM clinic_inventory_stocklayer y
JOIN clinic_inventory_stockbalance b ON b.batch_id = y.batch_id AND b.location_id = y.location_id
WHERE y.remaining <> y.original - COALESCE(
    (SELECT SUM(a.quantity) FROM clinic_inventory_layerallocation a WHERE a.layer_id = y.id), 0)
UNION
SELECT DISTINCT mv.scope_id
FROM clinic_inventory_stockmovement mv
WHERE mv.delta <> COALESCE(
    (SELECT SUM(y.original) FROM clinic_inventory_stocklayer y WHERE y.created_by_id = mv.id), 0)
  - COALESCE(
    (SELECT SUM(a.quantity) FROM clinic_inventory_layerallocation a WHERE a.movement_id = mv.id), 0)
UNION
SELECT mv.scope_id
FROM clinic_inventory_stockmovement mv
JOIN clinic_inventory_batch bt ON bt.id = mv.batch_id
JOIN clinic_inventory_stockscope s ON s.id = mv.scope_id
WHERE bt.item_id <> s.item_id OR mv.item_id <> s.item_id OR mv.location_id <> s.location_id
UNION
SELECT b.scope_id
FROM clinic_inventory_stockbalance b
JOIN clinic_inventory_batch bt ON bt.id = b.batch_id
JOIN clinic_inventory_stockscope s ON s.id = b.scope_id
WHERE bt.item_id <> s.item_id OR b.location_id <> s.location_id
"""


def verify_projections() -> list[str]:
    """Scope IDs whose balances, layer remainders, movements or sequences disagree, or whose
    movements and balances belong to a batch of another item."""
    with connection.cursor() as cursor:
        cursor.execute(_VERIFY_SQL)
        return sorted(str(row[0]) for row in cursor.fetchall())
