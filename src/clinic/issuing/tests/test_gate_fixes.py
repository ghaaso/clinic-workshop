"""Fixes from the S04 root gate, round 1 (G04-01, G04-07 to G04-11, G04-13), service and
database level. The races (G04-02 to G04-04) are in the race modules and the screens (G04-05,
G04-06) in ``test_issue_visibility.py``."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.db import IntegrityError, transaction
from django.test import Client

from clinic.catalogue import services as catalogue
from clinic.catalogue.models import Item, UnitConversion
from clinic.identity import services as identity
from clinic.identity.permissions import Authority
from clinic.identity.testing import Clock
from clinic.issuing import issues, pending, references
from clinic.issuing.models import BillLine, BillReference, IssueBillLink, IssueDraft
from clinic.issuing.testing import IssueWorld
from clinic.issuing.tests.test_issue_screens import page, signed_in, step1, step2
from clinic.operations.kernel import force_deferred_checks
from clinic.operations.testing import context_for, random_tag
from clinic.shared.errors import ClinicError, ErrorCode

pytestmark = pytest.mark.django_db

BOOK = "SYN-BOOK-G"


def _code(call: object) -> ErrorCode | None:
    try:
        call()  # type: ignore[operator]
    except ClinicError as error:
        return error.code
    return None


def _new_item(w: IssueWorld) -> Item:
    """A medicine with a pack and no batch or receipt yet: its units are not frozen."""
    return catalogue.create_item(
        w.stock.ctx().authority,
        sku=f"SYN-{random_tag(8)}",
        display_name=f"SYN Cetirizine {random_tag(6)}",
        strength_text="10 mg",
        dosage_form="tablet",
        base_unit="tablet",
        quantum="1",
        pack_label="strip",
        units_per_pack="10",
        effective_from=date(2026, 1, 1),
    )


# --- G04-01: a recorded bill line freezes what it was worked out under ------------------------


def test_recording_a_bill_line_freezes_the_items_units_and_the_pack_version(
    issue_world: IssueWorld,
) -> None:
    w = issue_world
    plain, packed = _new_item(w), _new_item(w)
    strip = packed.conversions.get(unit_label="strip")
    assert plain.units_frozen_at is None and strip.frozen_at is None
    entry = w.bill_entry(number="G1", lines=[(plain, "3")])
    entry.refresh_from_db()
    draft = references.add_entry_line(
        w.ctx().authority, entry.pk, entry.version, item=packed, conversion=strip,
        quantity="1",
    ).draft  # fmt: skip
    w.record(draft)
    plain.refresh_from_db()
    strip.refresh_from_db()
    assert plain.units_frozen_at is not None
    assert strip.frozen_at is not None
    assert Item.objects.get(pk=packed.pk).units_frozen_at is not None
    assert BillLine.objects.get(item=packed).quantity == Decimal(10)
    with pytest.raises(ClinicError):
        catalogue.update_item_units(
            w.stock.ctx().authority, plain, base_unit="capsule", quantum="1",
            expected_version=plain.version,
        )  # fmt: skip


def test_a_bill_line_entered_before_an_item_change_is_not_recorded(
    issue_world: IssueWorld,
) -> None:
    w = issue_world
    item = _new_item(w)
    entry = w.bill_entry(number="G2", lines=[(item, "2")])
    catalogue.update_item_identity(
        w.stock.ctx().authority, item, sku=item.sku, display_name=item.display_name + " X",
        strength_text=item.strength_text, dosage_form=item.dosage_form,
        expected_version=item.version,
    )  # fmt: skip
    assert _code(lambda: w.record(entry)) is ErrorCode.VERSION_CONFLICT
    assert not BillReference.objects.exists()
    assert Item.objects.get(pk=item.pk).units_frozen_at is None


# --- G04-07: the database refuses a second link for an issue, or a part of its quantity --------


def test_a_second_live_link_or_a_partial_link_for_one_issue_is_refused_at_commit(
    full_capture: IssueWorld,
) -> None:
    w = full_capture
    w.receive(w.batch_a, "9")
    w.record(w.bill_entry(book=BOOK, number="G3", lines=[(w.item, "5")]))
    line = BillLine.objects.get()
    outcome = w.issue("2", book=BOOK, number="G3")
    linked = IssueDraft.objects.get(posted_document_id=outcome.document_id)
    waiting = IssueDraft.objects.get(posted_document_id=w.issue("1").document_id)
    document = waiting.posted_document
    assert document is not None
    for issue, quantity, message in [
        (linked, Decimal(2), "already has a live bill link"),
        (waiting, Decimal(2), "whole quantity of its issue"),
    ]:
        with transaction.atomic():
            IssueBillLink.objects.create(
                issue=issue, bill_line=line, quantity=quantity, document=document
            )
            with pytest.raises(IntegrityError, match=message):
                force_deferred_checks()
            transaction.set_rollback(True)
    assert IssueBillLink.objects.count() == 1


# --- G04-08: a partly linked line keeps its remainder for S05 ---------------------------------


def test_a_partly_linked_line_stays_listed_with_its_unlinked_remainder(
    full_capture: IssueWorld,
) -> None:
    w = full_capture
    w.receive(w.batch_a, "30")
    w.record(w.bill_entry(book=BOOK, number="G4", lines=[(w.item, "20")]))
    w.issue("10", book=BOOK, number="G4")
    line = references.unlinked_period_lines().get()
    assert line.unlinked == Decimal(10)  # type: ignore[attr-defined]
    w.issue("10", book=BOOK, number="G4")
    assert not references.unlinked_period_lines().exists()


# --- G04-09: a count-derived period line is never captured by an issue -------------------------


def test_an_issue_cannot_capture_a_bill_entered_as_a_count_derived_period_line(
    issue_world: IssueWorld,
) -> None:
    w = issue_world
    w.receive(w.batch_a, "9")
    w.record(w.bill_entry(book=BOOK, number="G5", lines=[(w.item, "5")]))
    issues.set_default_mode(w.stock.ctx().authority, "full_capture", expected_version=1)
    assert _code(lambda: w.issue("2", book=BOOK, number="G5")) is ErrorCode.INVALID_VALUE
    assert not IssueBillLink.objects.exists()
    assert references.unlinked_period_lines().count() == 1


# --- G04-11: only the pack version in effect today -------------------------------------------


def test_a_superseded_or_future_pack_version_is_refused(issue_world: IssueWorld) -> None:
    w = issue_world
    authority = w.ctx().authority
    old = w.item.conversions.get(unit_label="strip")
    catalogue.add_pack_version(
        w.stock.ctx().authority, w.item, pack_label="strip", units_per_pack="12",
        effective_from=date(2026, 11, 1),
    )  # fmt: skip
    future = catalogue.add_pack_version(
        w.stock.ctx().authority, w.item, pack_label="box", units_per_pack="100",
        effective_from=date(2027, 1, 1),
    )  # fmt: skip
    for conversion in (old, future):
        code = _code(
            lambda c=conversion: issues.start(authority, item=w.item, conversion=c, quantity="1")
        )
        assert code is ErrorCode.INVALID_VALUE, conversion
    current = UnitConversion.objects.get(item=w.item, unit_label="strip", version=old.version + 1)
    assert (
        issues.start(authority, item=w.item, conversion=current, quantity="1").quantity_base == 12
    )


def test_a_draft_or_bill_line_in_a_superseded_pack_version_is_not_posted(
    issue_world: IssueWorld,
) -> None:
    """Round 2, Y3: a new pack version leaves the item's version unchanged, so posting and
    recording check the pack itself again under the item lock."""
    w = issue_world
    w.receive(w.batch_a, "50")
    draft = w.draft("1", pack="strip")
    entry = w.bill_entry(number="G6", lines=[])
    entry.refresh_from_db()
    old = w.item.conversions.get(unit_label="strip")
    entry = references.add_entry_line(
        w.ctx().authority, entry.pk, entry.version, item=w.item, conversion=old, quantity="1"
    ).draft
    catalogue.add_pack_version(
        w.stock.ctx().authority, w.item, pack_label="strip", units_per_pack="12",
        effective_from=date(2026, 11, 1),
    )  # fmt: skip
    assert _code(lambda: w.post(draft)) is ErrorCode.VERSION_CONFLICT
    assert _code(lambda: w.record(entry)) is ErrorCode.VERSION_CONFLICT
    assert not BillReference.objects.exists()
    assert IssueDraft.objects.get(pk=draft.pk).status == "draft"
    assert UnitConversion.objects.get(pk=old.pk).frozen_at is None


# --- G04-10: a changed resubmission after the commit is reported as not recorded ---------------


def test_a_changed_post_after_the_commit_says_it_was_not_recorded(
    issue_world: IssueWorld, password: str, frozen_clock: Clock
) -> None:
    w = issue_world
    w.receive(w.batch_a, "5")
    client: Client = signed_in(w.counter, password, frozen_clock)
    draft = step1(client, w, "1")
    draft.refresh_from_db()
    version = draft.version  # the version the browser's form carries
    assert step2(client, draft, frozen_clock).status_code == 302
    # The same details from the same form (a lost response): a replay.
    again = step2(client, draft, frozen_clock, version=str(version))
    assert again["Location"] == f"/issue/{draft.pk}/posted/"
    changed = client.post(f"/issue/{draft.pk}/reference/", {
        "version": str(version), "kind": "unknown", "use_note": "",
        "occurred_at": f"{frozen_clock.now():%Y-%m-%d %H:%M}", "action": "post"})  # fmt: skip
    assert changed["Location"] == f"/issue/{draft.pk}/posted/?not_recorded=1"
    html = page(client, changed["Location"], "issue_result")
    assert "What you just sent was not recorded" in html
    draft.refresh_from_db()
    assert draft.pending_reason == "bill_later"
    assert IssueDraft.objects.filter(status="posted").count() == 1


def test_a_resent_post_that_cannot_reach_the_command_shows_the_posted_issue(
    issue_world: IssueWorld, password: str, frozen_clock: Clock
) -> None:
    """Round 2, Y4: an invalid form, or a poster who has lost ``issue.post``, resending Post
    for an issue already posted lands on the posted issue, not on an editable step 2 or 403."""
    w = issue_world
    w.receive(w.batch_a, "5")
    client: Client = signed_in(w.counter, password, frozen_clock)
    draft = step1(client, w, "1")
    draft.refresh_from_db()
    version = draft.version
    assert step2(client, draft, frozen_clock).status_code == 302
    invalid = client.post(f"/issue/{draft.pk}/reference/", {
        "version": str(version), "kind": "", "action": "post"})  # fmt: skip
    assert invalid["Location"] == f"/issue/{draft.pk}/posted/?not_recorded=1"
    held = Authority.has
    without_post = lambda self, *names: "issue.post" not in names and held(self, *names)  # noqa: E731
    with patch.object(Authority, "has", without_post):
        lost = step2(client, draft, frozen_clock, version=str(version))
    assert lost["Location"] == f"/issue/{draft.pk}/posted/"
    assert IssueDraft.objects.filter(status="posted").count() == 1


# --- G04-13: the pending list's owner ---------------------------------------------------------


def test_a_future_day_has_no_list_and_taking_another_persons_list_needs_reference_record(
    issue_world: IssueWorld, frozen_clock: Clock
) -> None:
    w = issue_world
    today = frozen_clock.now().date()
    me = w.ctx().authority
    assert (
        _code(
            lambda: pending.assign_owner(
                me, today + timedelta(days=1), w.counter, expected_version=0
            )
        )
        is ErrorCode.INVALID_VALUE
    )
    pending.assign_owner(me, today, w.counter, expected_version=0)
    clerk, _ = identity.console_bootstrap(
        "syn-issuer", "SYN Issuer", ["stock.read", "issue.create"], reason="synthetic S04 test",
        at=frozen_clock.now(),
    )  # fmt: skip
    theirs = context_for(clerk, frozen_clock.now()).authority
    assert (
        _code(lambda: pending.assign_owner(theirs, today, clerk, expected_version=1))
        is ErrorCode.FORBIDDEN
    )
    assert pending.assign_owner(me, today, w.counter, expected_version=1).owner_id == w.counter.pk
