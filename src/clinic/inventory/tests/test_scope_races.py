"""Where ``lock_scopes`` waits (kernel follow-up, G05-24, S05 proposal 10).

A posting holds a scope row it updated (the movement's sequence). A second ``lock_scopes`` on
the same scope must wait in its documented place, the ``SELECT ... FOR UPDATE`` of the scope
row, and not earlier in the conflict-safe insert that creates missing scopes: an
``INSERT ... ON CONFLICT DO NOTHING`` against an existing row that another transaction is
updating waits for that transaction (experiment: insert unconditionally again and this test
fails, the waiting statement being the INSERT).
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from django.db import transaction

from clinic.identity.testing import Clock
from clinic.inventory import ledger
from clinic.inventory.models import StockScope
from clinic.operations.testing import (
    Line,
    StockWorld,
    build_world,
    make_poster,
    post_reference,
    race_and_see,
)

pytestmark = pytest.mark.serial


@pytest.fixture
def committed_world(committed_db: None, frozen_clock: Clock) -> StockWorld:
    return build_world(make_poster(at=frozen_clock.now()), frozen_clock.now())


def test_a_second_lock_scopes_waits_on_the_scope_row_lock_not_on_the_insert(
    committed_world: StockWorld,
) -> None:
    world = committed_world
    post_reference(world.ctx(), uuid.uuid4(), lines=[Line(world.batch_a, world.pharmacy, "5")])

    def issue() -> Any:
        return post_reference(
            world.ctx(), uuid.uuid4(), lines=[Line(world.batch_a, world.pharmacy, "-1", "issue")]
        )

    def lock() -> Any:
        with transaction.atomic():
            return ledger.lock_scopes([(world.item.pk, world.pharmacy.pk)])

    seen = race_and_see(issue, lock)
    assert seen.race.first.error is None
    assert seen.race.second.error is None
    assert seen.race.second_was_blocked
    table = StockScope._meta.db_table
    # A FOR UPDATE waiter holds the row's tuple lock (AccessExclusiveLock) while it queues; an
    # insert waiting on a conflicting key holds none.
    assert [
        (wait.statement.startswith(f'SELECT "{table}".'), wait.table, wait.mode)
        for wait in seen.waits
    ] == [(True, table, "AccessExclusiveLock")], seen.waits
