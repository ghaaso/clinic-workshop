"""Receipt posting and a reversal of the same medicine do not deadlock (kernel follow-up,
G04-18).

The receipt locks its items before the stock scope (the ledger's order: documents, items,
scopes). A reversal holds the scope and, when the kernel forces its deferred checks, takes
FOR KEY SHARE on the item row for its movements' foreign keys. The receipt used to lock the
item FOR UPDATE, which conflicts with that, so the two waited for each other and PostgreSQL
broke the deadlock (the kernel retried). The receipt now locks its items FOR NO KEY UPDATE, as
S01's ``freeze_conversion`` and S04's issue do: item edits and other writers of the item still
wait for it, a foreign-key check does not (experiment: FOR UPDATE again, and this test fails
with a retried deadlock, 40P01).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import date
from typing import Any

import pytest

from clinic.catalogue import services as catalogue
from clinic.catalogue.models import Item
from clinic.identity.permissions import Authority
from clinic.identity.testing import Clock
from clinic.inventory.models import Location, StockMovement, StockScope
from clinic.issuing.testing import pause_then_race
from clinic.operations import kernel
from clinic.operations.kernel import CommandContext
from clinic.operations.reversal import reverse_document
from clinic.operations.testing import race_and_see
from clinic.purchasing import orders, posting
from clinic.purchasing.models import Supplier
from clinic.purchasing.testing import LineSpec, Staff, saved_check

pytestmark = pytest.mark.serial

FULL = LineSpec(pack="box", offered="1", accepted="1", rejected="0")


@dataclass(slots=True)
class World:
    receiver: Authority
    doctor: Authority
    reverser: Authority
    supplier: Supplier
    item: Item


@pytest.fixture
def world(committed_db: None, frozen_clock: Clock, staff: Staff) -> World:
    editor = staff("syn-editor", "catalogue.edit")
    item = catalogue.create_item(
        editor, sku="SYN-0001", display_name="SYN Paracetamol", strength_text="500 mg",
        dosage_form="tablet", base_unit="tablet", quantum="1", pack_label="box",
        units_per_pack="100", effective_from=date(2026, 1, 1),
    )  # fmt: skip
    Location.objects.create(code="SYN-PH", name="SYN Pharmacy", kind="usable")
    requester = staff("syn-requester", "purchase.request")
    return World(
        receiver=staff("syn-receiver", "receipt.create"),
        doctor=staff("syn-doctor", "receipt.verify"),
        reverser=staff("syn-reverser", "stock.reverse", "audit.read"),
        supplier=orders.create_supplier(requester, name="SYN Supplier A"),
        item=item,
    )


def retries(monkeypatch: pytest.MonkeyPatch) -> list[object]:
    """The SQLSTATE of every failure the kernel retries from now on (a deadlock is 40P01)."""
    seen: list[object] = []
    original = kernel._is_retryable

    def recording(error: BaseException) -> bool:
        if original(error):
            seen.append(getattr(error.__cause__, "sqlstate", None))
            return True
        return False

    monkeypatch.setattr(kernel, "_is_retryable", recording)
    return seen


def test_a_receipt_and_a_reversal_of_the_same_medicine_do_not_deadlock(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reversal of a first receipt stops after its movements (holding the scope, its
    foreign-key checks not yet made); a second receipt locks the item and waits for the scope;
    the reversal then checks its foreign keys and commits; the receipt posts."""
    first = saved_check(world.receiver, world.supplier, [(world.item, FULL)], reference="SYN-DN-1")
    first.refresh_from_db()
    posted = posting.verify_and_post(
        CommandContext(world.doctor), key=uuid.uuid4(), check_id=first.pk, version=first.version
    )
    second = saved_check(world.receiver, world.supplier, [(world.item, FULL)], reference="SYN-DN-2")
    second.refresh_from_db()
    seen = retries(monkeypatch)

    def reverse() -> Any:
        return reverse_document(
            CommandContext(world.reverser), key=uuid.uuid4(), document_id=posted.document_id,
            reason="SYN entered twice",
        )  # fmt: skip

    def receive() -> Any:
        return posting.verify_and_post(
            CommandContext(world.doctor), key=uuid.uuid4(), check_id=second.pk,
            version=second.version,
        )  # fmt: skip

    race = pause_then_race(reverse, receive, at="after_movements")
    waits = race.waits
    assert seen == [], "no deadlock was broken and retried"
    assert race.first.error is None and race.second.error is None
    assert race.second_was_blocked
    # The receipt got its items (FOR NO KEY UPDATE) and queued on the scope row the reversal
    # holds, in lock_scopes' SELECT ... FOR UPDATE: the ledger's order, items before scopes.
    scope = StockScope._meta.db_table
    assert [(w.statement.startswith(f'SELECT "{scope}".'), w.table, w.mode)
            for w in waits] == [(True, scope, "AccessExclusiveLock")], waits  # fmt: skip
    assert sorted(m.kind for m in StockMovement.objects.all()) == ["receipt", "receipt", "reversal"]


def test_a_receipt_waits_for_a_writer_holding_its_medicine(world: World) -> None:
    """Lock: the receipt's FOR NO KEY UPDATE on the item row (the scope race above names the
    scope only). A writer that holds the medicine's row as another receipt or an issue does
    (FOR NO KEY UPDATE) makes the receipt queue on that row; FOR NO KEY UPDATE conflicts with
    itself, so two writers of one medicine still serialize. Experiment: without the item lock
    the receipt is not blocked and this test fails."""
    check = saved_check(world.receiver, world.supplier, [(world.item, FULL)], reference="SYN-DN-3")
    check.refresh_from_db()

    def hold_item() -> Any:
        return list(Item.objects.select_for_update(no_key=True).filter(pk=world.item.pk))

    def receive() -> Any:
        return posting.verify_and_post(
            CommandContext(world.doctor), key=uuid.uuid4(), check_id=check.pk,
            version=check.version,
        )  # fmt: skip

    seen = race_and_see(hold_item, receive)
    assert seen.race.first.error is None and seen.race.second.error is None
    assert seen.race.second_was_blocked
    table = Item._meta.db_table
    assert [(w.statement.startswith(f'SELECT "{table}".'), w.table, w.mode)
            for w in seen.waits] == [(True, table, "ExclusiveLock")], seen.waits  # fmt: skip
