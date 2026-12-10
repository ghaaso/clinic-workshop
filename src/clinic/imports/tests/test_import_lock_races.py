"""The stock opening's item locks come before its scope locks (kernel follow-up, root gate
KF-08, D02-38).

The stock opening locked every scope of its medicines and only then froze the pack versions
its rows use (``lock_holdings``), which locks each item row: an item lock after a scope lock.
A receipt of the same medicine locks the item first and then the scope, so the two waited for
each other and PostgreSQL broke the deadlock (the kernel retried). The opening now freezes the
pack versions before its scopes. Experiment: freeze after the scopes again, and this test sees
a retried deadlock (40P01).
"""

from __future__ import annotations

import uuid
from datetime import date, timedelta
from typing import Any

import pytest

from clinic.catalogue.models import Item
from clinic.identity.permissions import Authority
from clinic.identity.testing import Clock
from clinic.imports.models import StockOpening
from clinic.imports.testing import CUTOFF, ImportWorld, build_import_world, make_person, stock_row
from clinic.inventory import services as inventory
from clinic.inventory.models import StockMovement
from clinic.issuing.testing import pause_then_race
from clinic.operations import kernel
from clinic.operations.testing import context_for, random_tag
from clinic.purchasing import orders
from clinic.purchasing import posting as receipt_posting
from clinic.purchasing.testing import LineSpec, saved_check
from clinic.shared.errors import ClinicError, ErrorCode

pytestmark = pytest.mark.serial


@pytest.fixture
def committed_imports(committed_db: None, frozen_clock: Clock) -> ImportWorld:
    return build_import_world(frozen_clock.now())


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


def _code(error: BaseException | None) -> ErrorCode | None:
    return error.code if isinstance(error, ClinicError) else None


def test_a_receipt_and_a_stock_opening_of_one_medicine_do_not_deadlock(
    committed_imports: ImportWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The receipt stops after its batches (holding the medicine's item row, no scope yet); the
    opening, whose row uses the medicine's strip pack (not yet frozen) and an already recorded
    batch (so it registers none), freezes the pack and queues on the item row before any scope;
    the receipt then takes its scopes, meets the waiting opening's hold and is refused; the
    opening posts."""
    w = committed_imports
    authority = Authority(w.setup, mfa_verified=True, at=w.at)
    inventory.register_batch(
        authority, w.tablets, lot="SYN-LOT-K", expiry_date=date(2027, 6, 30),
        expiry_precision="day",
    )  # fmt: skip
    receiver = make_person(
        f"syn-receiver-{random_tag()}", ["receipt.create", "supplier.read"],
        w.at - timedelta(hours=1),
    )  # fmt: skip
    doctor = make_person(
        f"syn-doctor-{random_tag()}", ["receipt.verify", "supplier.read", "stock.read"], w.at
    )
    supplier = orders.create_supplier(authority, name=f"SYN Supplier K {random_tag()}")
    spec = LineSpec(pack=None, offered="4", accepted="4", rejected="0", lot="SYN-LOT-R",
                    expiry=date(2027, 6, 30))  # fmt: skip
    check = saved_check(
        w.authority(receiver, w.at - timedelta(minutes=30)), supplier, [(w.tablets, spec)],
        reference="SYN-DN-K", delivery_date=CUTOFF,
    )  # fmt: skip
    check.refresh_from_db()
    row = stock_row("SYN-S-K", "2", code=w.tablets.sku, lot="SYN-LOT-K", unit="strip", cost="1.00")
    batch = w.stage("stock", [row])
    w.validate(batch)
    w.submit(batch)
    control = {
        "rows": 1, "value_minor": 200, "unknown_cost_rows": 0,
        "quantities": {w.tablets.sku: "20"},
    }  # fmt: skip
    w.approve(batch, control)
    batch.refresh_from_db()
    seen = retries(monkeypatch)

    def receive() -> Any:
        return receipt_posting.verify_and_post(
            context_for(doctor, w.at), key=uuid.uuid4(), check_id=check.pk, version=check.version
        )

    race = pause_then_race(receive, lambda: w.post(batch), at="after_batches")
    assert seen == [], "no deadlock was broken and retried"
    assert race.second_was_blocked  # on the medicine's item row, held by the receipt
    item = Item._meta.db_table  # the waiter is the item row, not a scope or another lock
    assert [
        (wait.table, wait.statement.startswith(f'SELECT "{item}".')) for wait in race.waits
    ] == [(item, True)], race.waits
    assert race.second.error is None, race.second.error
    assert _code(race.first.error) is ErrorCode.INVALID_VALUE, race.first.error
    assert StockOpening.objects.filter(item=w.tablets).count() == 1
    assert not StockMovement.objects.filter(item=w.tablets, document__doc_type="receipt").exists()
