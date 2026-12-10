"""G08-27 races with real commits, on the S02 two-connection harness: two re-accruals of a slot a
reversal freed (D08-07), and the own-pay reversal refusal for an increase correction while its
staff record is being linked to the reverser (D08-20, D08-21, D08-23).

Each test names the lock it relies on, or says that none orders the interleaving. The lock- and
guard-removal experiments are reported with the G08-27 follow-up. ``second_was_blocked`` is
timing evidence from this machine; the outcomes asserted do not depend on timing. Nothing here
says anything about production load or about interleavings not tried.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import date
from typing import Any

import pytest
from django.db import IntegrityError

from clinic.finance.testing import make_person
from clinic.identity.models import User
from clinic.identity.testing import Clock
from clinic.operations import reversal
from clinic.operations.kernel import CommandContext
from clinic.operations.models import PostedDocument
from clinic.operations.reversal import reverse_document
from clinic.operations.testing import Runner, context_for, hold_then_race, lcu, random_tag
from clinic.people import accruals, staff
from clinic.people.models import Employee, PayAccrual, PayPeriod
from clinic.people.testing import MAKER_CAPABILITIES, PayWorld, accrue, build_pay_world, correct
from clinic.shared.errors import ClinicError, ErrorCode

pytestmark = pytest.mark.serial

REVERSER = ["payroll.read", "payroll.approve", "audit.read"]


@pytest.fixture
def committed_pay(committed_db: None, frozen_clock: Clock) -> PayWorld:
    return build_pay_world(frozen_clock.now())


def _code(error: BaseException | None) -> ErrorCode | None:
    return error.code if isinstance(error, ClinicError) else None


def _reverse(person: User, world: PayWorld, document_id: Any) -> Any:
    return reverse_document(
        context_for(person, world.at),
        key=uuid.uuid4(),
        document_id=document_id,
        reason="SYN posted in error",
    )


def _freed_slot(world: PayWorld) -> tuple[PayAccrual, str]:
    """A 300.00 accrual from one pay-sheet line, posted and fully reversed by a third person, so
    its source and its period are free again (D08-07)."""
    source = f"SYN-PAYSHEET-{random_tag(8)}"
    original = accrue(world, 30_000, source=source)
    third = make_person(f"syn-race-reverser-{random_tag(6)}", REVERSER, world.at)
    _reverse(third, world, original.posted_document_id)
    assert not accruals.holding_slots().filter(pk=original.pk).exists()
    return original, source


def _start(world: PayWorld, maker: User, period: PayPeriod, source: str) -> Any:
    def run() -> Any:
        return accruals.start_accrual(
            world.authority(maker), period_id=period.pk, base=lcu(31_000), source_reference=source
        )

    return run


def _standing_for(source: str) -> list[PayAccrual]:
    return list(accruals.holding_slots().filter(source_key=source.casefold()))


def test_two_re_accruals_of_a_freed_period_and_source_make_one_draft(
    committed_pay: PayWorld,
) -> None:
    """Lock proved: the staff record row (``Employee`` ``FOR NO KEY UPDATE``), taken by
    ``start_accrual`` before it reads which accruals hold the source and the period, backed by
    migration 0010's transaction advisory locks on the source and then the period, taken by the
    insert trigger before it checks the same. Two makers re-accrue the reversed accrual's period
    from the same pay-sheet line at once: the second waits, then finds the first's draft holding
    the source or the period and is refused by the service's own check (INVALID_VALUE), not by
    the trigger ("prepared meanwhile"), which only the staff-row lock ensures (review P2-1: with
    that lock removed the second reaches the trigger, experiment E-A1b); one draft holds the
    slot."""
    world = committed_pay
    _original, source = _freed_slot(world)
    second_maker = make_person(f"syn-race-maker-{random_tag(6)}", MAKER_CAPABILITIES, world.at)
    race = hold_then_race(
        _start(world, world.maker, world.october, source),
        _start(world, second_maker, world.october, source),
    )
    assert race.first.error is None, race.first.error
    assert race.second_was_blocked
    assert _code(race.second.error) is ErrorCode.INVALID_VALUE, race.second.error
    message = race.second.error.message  # type: ignore[union-attr]
    assert "prepared meanwhile" not in message, message
    assert "already accrued in a standing accrual" in message or (
        "already has a standing accrual" in message
    ), message
    standing = _standing_for(source)
    assert [a.pk for a in standing] == [race.first.result.pk]
    assert standing[0].status == "draft" and standing[0].period_id == world.october.pk


def test_two_re_accruals_of_a_freed_source_for_two_records_make_one_draft(
    committed_pay: PayWorld,
) -> None:
    """Lock proved: migration 0010's advisory lock on the source alone. The freed pay-sheet line
    is re-accrued at once for the record it was wrongly posted to and for another record, so
    the service's staff-row locks are on two different rows and order nothing; the second
    insert's trigger waits on the source lock, then sees the first's committed draft and
    refuses, which the service reports as prepared meanwhile (INVALID_VALUE)."""
    world = committed_pay
    _original, source = _freed_slot(world)
    other_october = staff.add_period(
        world.authority(),
        employee_id=world.other.pk,
        start=date(2026, 10, 1),
        end=date(2026, 10, 31),
    )
    second_maker = make_person(f"syn-race-maker-{random_tag(6)}", MAKER_CAPABILITIES, world.at)
    race = hold_then_race(
        _start(world, world.maker, world.october, source),
        _start(world, second_maker, other_october, source),
    )
    assert race.first.error is None, race.first.error
    assert race.second_was_blocked
    assert _code(race.second.error) is ErrorCode.INVALID_VALUE, race.second.error
    assert "prepared meanwhile" in race.second.error.message  # type: ignore[union-attr]
    assert [a.pk for a in _standing_for(source)] == [race.first.result.pk]


# --- an increase correction's own-pay reversal while its record is linked ----------------------


def _increase(world: PayWorld) -> tuple[PayAccrual, PayAccrual, User]:
    """300.00 accrued and increased to 350.00 (v2) for a record not yet linked, and a third
    holder of ``payroll.approve`` (neither v2's maker nor its approver) who is that record's
    person and is about to be linked to it."""
    original = accrue(world, 30_000)
    increase = correct(world, original, 35_000)
    assert increase.delta_minor == 5_000
    person = make_person(f"syn-race-own-{random_tag(6)}", REVERSER, world.at)
    assert world.employee.person_id is None
    return original, increase, person


def _link(world: PayWorld, person: User) -> Any:
    def run() -> Any:
        return staff.link_person(
            world.authority(world.maker), employee_id=world.employee.pk, person_id=person.pk
        )

    return run


@pytest.fixture
def check_hook() -> Iterator[list[Any]]:
    """A test-only reversal check appended after S08's own, removed afterwards."""
    added: list[Any] = []
    try:
        yield added
    finally:
        for check in added:
            reversal.REVERSAL_CHECKS.remove(check)


def test_a_link_committed_after_the_service_check_is_refused_by_the_database(
    committed_pay: PayWorld, check_hook: list[Any]
) -> None:
    """Interleaving: the reverser's reversal of the increase correction passes S08's service
    check (``REVERSAL_CHECKS``, reading the record unlinked); the staff record is then linked to
    that same person on another connection, which commits; then the reversal inserts its
    document. No row lock orders the two: the reversal never locks the staff row, and the link
    takes only that row (``FOR NO KEY UPDATE``), so the link does not wait. What refuses is
    migration 0011's trigger on the reversal row, which reads the committed link when the row is
    inserted ("nobody reverses a document of their own pay"). Nothing is reversed; from then on
    the service refuses the same person (FORBIDDEN) and a third person still may."""
    world = committed_pay
    original, increase, person = _increase(world)
    linked: list[Runner] = []

    def link_meanwhile(ctx: CommandContext, original: PostedDocument) -> None:
        if original.pk == increase.posted_document_id and not linked:
            runner = Runner(_link(world, person))
            runner.start()
            runner.join(30)
            assert not runner.is_alive(), "the link waited for the reversal"
            linked.append(runner)

    reversal.register_reversal_check(link_meanwhile)
    check_hook.append(link_meanwhile)
    with pytest.raises(IntegrityError, match="own pay"):
        _reverse(person, world, increase.posted_document_id)
    assert linked and linked[0].error is None, linked and linked[0].error
    assert Employee.objects.get(pk=world.employee.pk).person_id == person.pk
    assert not PostedDocument.objects.filter(reversal_of_id=increase.posted_document_id).exists()
    with pytest.raises(ClinicError) as refused:
        _reverse(person, world, increase.posted_document_id)
    assert refused.value.code is ErrorCode.FORBIDDEN and "own pay" in refused.value.message
    third = make_person(f"syn-race-third-{random_tag(6)}", REVERSER, world.at)
    _reverse(third, world, increase.posted_document_id)
    assert accruals.figures(original).approved == 30_000


def test_a_link_in_flight_does_not_stop_a_reversal_that_reads_the_record_unlinked(
    committed_pay: PayWorld,
) -> None:
    """Interleaving: the link of the staff record to the reverser is made and held uncommitted;
    that person's reversal of the record's increase correction runs meanwhile. No lock orders
    them (the reversal reads the staff row without locking it, before and in the 0011 trigger,
    and sees it unlinked), so the reversal does not wait and succeeds, and the link then commits.
    The outcome is that of the serial order "reversal, then link": had the reversal waited for
    the link it would have read the link and been refused. The own-pay rule applies from the
    link's commit (D08-23); ``link_person`` does not look at what the person did to the record's
    pay before (only at open drafts), so the record ends linked to the person who reversed its
    increase. Reported as a G08-27 finding, not hidden here."""
    world = committed_pay
    original, increase, person = _increase(world)

    def reverse_increase() -> Any:
        return _reverse(person, world, increase.posted_document_id)

    race = hold_then_race(_link(world, person), reverse_increase)
    assert race.first.error is None, race.first.error
    assert not race.second_was_blocked  # nothing orders them (review P3-5)
    assert race.second.error is None, race.second.error
    assert Employee.objects.get(pk=world.employee.pk).person_id == person.pk
    done = PostedDocument.objects.get(reversal_of_id=increase.posted_document_id)
    assert done.posted_by_id == person.pk
    assert accruals.figures(original).approved == 30_000
