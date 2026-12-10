"""64-bit advisory-lock keys and the race harness's own lock timeout (kernel follow-up, G02-20,
staging-rig finding F-S02-2).

The kernel serialized an idempotency key with ``pg_advisory_xact_lock(2002, hashtext(key))``:
a 32-bit hash, so two unrelated keys could share a lock. The staging rig found such a pair in
under a second. Now every kernel key lock is one 64-bit key, ``hashtextextended(key,
namespace)``: the same pair no longer meets (experiment: the old form again, and the first test
fails, the second key waiting on the first).
"""

from __future__ import annotations

import threading
import time
import uuid
from typing import Any

import pytest
from django.conf import settings
from django.db import OperationalError, connection, connections, transaction

from clinic.identity.testing import Clock
from clinic.operations import kernel, testing
from clinic.operations.kernel import key_in_flight
from clinic.operations.models import DocumentCounter
from clinic.operations.testing import Runner, hold_then_race, make_poster

pytestmark = pytest.mark.serial

# Two idempotency-key-shaped strings with equal hashtext on PostgreSQL 17 (the staging rig's
# pair, evidence f_posix_checks-20261104T104717Z, check 5a).
PAIR = (
    uuid.UUID("030bd4e5-437b-48a9-9dcd-577792a46af5"),
    uuid.UUID("6deb39f7-15e6-4cf4-96f9-35e50d4ae84f"),
)


def test_the_rigs_colliding_pair_no_longer_shares_a_key_lock(
    committed_db: None, frozen_clock: Clock
) -> None:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT hashtext(%s) = hashtext(%s), "
            "hashtextextended(%s, %s) = hashtextextended(%s, %s)",
            [str(PAIR[0]), str(PAIR[1]), str(PAIR[0]), 2002, str(PAIR[1]), 2002],
        )
        shared_32, shared_64 = cursor.fetchone()
    assert shared_32, "the precondition: the pair collides in the old 32-bit form"
    assert not shared_64
    poster = make_poster(at=frozen_clock.now())
    race = hold_then_race(
        lambda: kernel._lock_key(PAIR[0], poster), lambda: kernel._lock_key(PAIR[1], poster)
    )
    assert race.first.error is None and race.second.error is None
    assert not race.second_was_blocked
    # The same key still serializes (the lock itself is in place).
    same = hold_then_race(
        lambda: kernel._lock_key(PAIR[0], poster), lambda: kernel._lock_key(PAIR[0], poster)
    )
    assert same.second_was_blocked


def test_key_in_flight_reports_only_the_key_in_flight(
    committed_db: None, frozen_clock: Clock
) -> None:
    poster = make_poster(at=frozen_clock.now())
    seen: dict[str, bool] = {}

    def first() -> None:
        kernel._lock_key(PAIR[0], poster)

    def second() -> None:
        seen["other"] = key_in_flight(PAIR[1], poster)
        seen["same"] = key_in_flight(PAIR[0], poster)

    race = hold_then_race(first, second)
    assert race.second.error is None
    assert seen == {"other": False, "same": True}


def test_a_stuck_thread_makes_the_cleanup_fail_after_its_lock_timeout(
    committed_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``committed_db``'s cleanup must not hang behind a race thread stuck in its transaction
    (G02-20): its ALTER TABLE gives up after ``CLEANUP_LOCK_TIMEOUT``. Shortened to one second
    here; the production value is 15 seconds."""
    assert testing.CLEANUP_LOCK_TIMEOUT == "15s"
    before = testing._snapshot()
    prefix = f"SYN{testing.random_tag(4).upper()}"
    DocumentCounter.objects.create(prefix=prefix)  # a committed change the cleanup must undo
    holding, release = threading.Event(), threading.Event()

    def stuck() -> Any:
        with transaction.atomic():
            DocumentCounter.objects.create(prefix=prefix + "X")  # ROW EXCLUSIVE on the table
            holding.set()
            release.wait(30)

    thread = Runner(stuck)
    thread.start()
    assert holding.wait(10)
    monkeypatch.setattr(testing, "CLEANUP_LOCK_TIMEOUT", "1s")
    started = time.monotonic()
    try:
        with pytest.raises(OperationalError, match="lock timeout"):
            testing._cleanup(before)
        elapsed = time.monotonic() - started
    finally:
        release.set()
        thread.join(30)
        connections[settings.MIGRATION_DATABASE_ALIAS].close()
    assert 0.9 <= elapsed < 10, elapsed
    # Once the thread is gone the same cleanup succeeds.
    testing._cleanup(before)
    assert not DocumentCounter.objects.filter(prefix__startswith=prefix).exists()
