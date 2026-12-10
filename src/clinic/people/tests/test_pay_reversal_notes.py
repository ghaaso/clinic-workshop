"""PE-06: S08's two notes beside the reversal form on Document detail (UI-61), registered with
the kernel's ``REVERSAL_NOTES`` (G08-24) by the app's ``ready()``.

An original accrual's reversal frees its source and period for a new accrual (D08-07); a
reduction's reversal raises what is due (D08-09). Each note is one plain sentence with no figure,
shows only beside the reversal form of its own type, only to a person who may see the document
and holds its reverse capability, and never once the document is reversed. A person without the
pay grants gets neither the page nor the note. Every digit search runs on ``without_identifiers``.
"""

from __future__ import annotations

import re
import uuid

import pytest
from django.db import connection, transaction
from django.test import Client

from clinic.finance.testing import make_person
from clinic.finance.tests.test_money_screens import signed_in
from clinic.identity.permissions import Authority
from clinic.identity.testing import Clock
from clinic.operations import reversal
from clinic.operations.models import PostedDocument
from clinic.operations.reversal import reversal_notes, reverse_document
from clinic.operations.testing import context_for, random_tag, without_identifiers
from clinic.people.accruals import PAY_ACCRUAL, PAY_CORRECTION
from clinic.people.models import PayAccrual
from clinic.people.reversals import (
    ORIGINAL_NOTE,
    REDUCTION_NOTE,
    original_accrual_note,
    reduction_note,
)
from clinic.people.testing import PayWorld, accrue, correct
from clinic.ui.forest import ROLE

pytestmark = pytest.mark.django_db

NOTES = (ORIGINAL_NOTE, REDUCTION_NOTE)
# A third holder of the approval permission: may see and reverse a pay accrual (D08-08).
REVERSER = ["payroll.read", "payroll.approve", "audit.read"]
# May see pay documents but not reverse them.
READER = ["payroll.read", "audit.read"]
ATTACKERS = ("counter", "finance_operator", "doctor_reviewer", "system_maintainer")


def _client(capabilities: list[str], world: PayWorld, password: str, clock: Clock) -> Client:
    user = make_person(f"syn-pay-notes-{random_tag()}", capabilities, world.at)
    return signed_in(user, password, clock)


def _document(version: PayAccrual) -> PostedDocument:
    assert version.posted_document_id is not None
    return PostedDocument.objects.get(pk=version.posted_document_id)


def _shown(body: bytes) -> list[str]:
    text = body.decode()
    return [note for note in NOTES for _ in range(text.count(note))]


def _chain(world: PayWorld) -> tuple[PayAccrual, PayAccrual, PayAccrual]:
    """An original accrual, a reduction of it and a later raising correction."""
    world.fund(100_000)
    original = accrue(world, 30_000)
    reduction = correct(world, original, 25_000)
    increase = correct(world, original, 28_000)
    assert reduction.delta_minor is not None and reduction.delta_minor < 0
    assert increase.delta_minor is not None and increase.delta_minor > 0
    return original, reduction, increase


def test_people_registers_one_note_for_each_pay_type() -> None:
    assert original_accrual_note in reversal.REVERSAL_NOTES[PAY_ACCRUAL.code]
    assert reduction_note in reversal.REVERSAL_NOTES[PAY_CORRECTION.code]
    for note in NOTES:
        assert not re.search(r"\d", note), "a note carries no figure"


def test_each_note_shows_beside_the_reversal_form_of_its_own_type_only(
    pay_world: PayWorld, password: str, frozen_clock: Clock
) -> None:
    original, reduction, increase = _chain(pay_world)
    reverser = _client(REVERSER, pay_world, password, frozen_clock)
    expected = {original: [ORIGINAL_NOTE], reduction: [REDUCTION_NOTE], increase: []}
    for version, notes in expected.items():
        page = reverser.get(f"/history/{version.posted_document_id}/")
        assert page.status_code == 200
        assert 'name="reason"' in page.content.decode(), "the reversal form is shown"
        assert _shown(page.content) == notes, version.version_no
    # The service answers the same with the viewer's Authority, and no note holds a digit.
    authority = Authority(
        make_person(f"syn-pay-notes-svc-{random_tag()}", REVERSER, pay_world.at),
        mfa_verified=True,
        at=pay_world.at,
    )
    for version, notes in expected.items():
        found = reversal_notes(authority, _document(version))
        assert found == notes
        assert not re.search(r"\d", without_identifiers(" ".join(found)))


def test_a_person_who_may_see_but_not_reverse_gets_no_note(
    pay_world: PayWorld, password: str, frozen_clock: Clock
) -> None:
    original, reduction, _ = _chain(pay_world)
    reader = _client(READER, pay_world, password, frozen_clock)
    for version in (original, reduction):
        page = reader.get(f"/history/{version.posted_document_id}/")
        assert page.status_code == 200
        assert 'name="reason"' not in page.content.decode()
        assert _shown(page.content) == []


@pytest.mark.parametrize(
    "capabilities",
    [
        *(sorted(ROLE[role].capabilities | {"audit.read"}) for role in ATTACKERS),
        # The reverse capability and History without payroll.read: the type is restricted.
        ["payroll.approve", "audit.read"],
        ["payroll.approve", "audit.read", "cash.full", "report.finance"],
    ],
)
def test_without_the_pay_grants_neither_the_page_nor_the_note_shows(
    capabilities: list[str], pay_world: PayWorld, password: str, frozen_clock: Clock
) -> None:
    original, reduction, _ = _chain(pay_world)
    assert "payroll.read" not in capabilities
    client = _client(capabilities, pay_world, password, frozen_clock)
    authority = Authority(
        make_person(f"syn-pay-notes-no-{random_tag()}", capabilities, pay_world.at),
        mfa_verified=True,
        at=pay_world.at,
    )
    for version in (original, reduction):
        page = client.get(f"/history/{version.posted_document_id}/")
        assert page.status_code in {302, 403}, page.status_code
        assert _shown(page.content) == []
        body = without_identifiers(page.content.decode())
        assert _document(version).number not in body
        # Asked directly (no caller does), the notes still say nothing without payroll.read.
        assert original_accrual_note(authority, _document(version)) is None
        assert reduction_note(authority, _document(version)) is None


def test_a_reversed_document_shows_no_note(
    pay_world: PayWorld, password: str, frozen_clock: Clock
) -> None:
    pay_world.fund(100_000)
    original = accrue(pay_world, 30_000)
    reduction = correct(pay_world, original, 25_000)
    reverser_user = make_person(f"syn-pay-notes-rev-{random_tag()}", REVERSER, pay_world.at)
    reverse_document(
        context_for(reverser_user, pay_world.at),
        key=uuid.uuid4(),
        document_id=_document(reduction).pk,
        reason="SYN reduction entered in error",
    )
    page = signed_in(reverser_user, password, frozen_clock).get(
        f"/history/{reduction.posted_document_id}/"
    )
    assert page.status_code == 200
    assert 'name="reason"' not in page.content.decode()
    assert _shown(page.content) == []


def test_a_note_whose_query_fails_leaves_the_page_transaction_working(
    pay_world: PayWorld, password: str, frozen_clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """KG-03 (the kernel's ``reversal_notes``, delegated with PE-06): a note whose query raises a
    database error inside an outer atomic block is skipped in its own savepoint, so the page's
    later queries still run and the other notes still show."""
    pay_world.fund(100_000)
    original = accrue(pay_world, 30_000)

    def failing(authority: Authority, document: PostedDocument) -> str | None:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1 / 0")
        return "SYN never shown"

    monkeypatch.setitem(reversal.REVERSAL_NOTES, PAY_ACCRUAL.code, [failing, original_accrual_note])
    authority = Authority(
        make_person(f"syn-pay-notes-db-{random_tag()}", REVERSER, pay_world.at),
        mfa_verified=True,
        at=pay_world.at,
    )
    with transaction.atomic():
        assert reversal_notes(authority, _document(original)) == [ORIGINAL_NOTE]
        assert PostedDocument.objects.filter(pk=_document(original).pk).exists()
    page = _client(REVERSER, pay_world, password, frozen_clock).get(
        f"/history/{original.posted_document_id}/"
    )
    assert page.status_code == 200
    assert _shown(page.content) == [ORIGINAL_NOTE]
    assert 'name="reason"' in page.content.decode()
