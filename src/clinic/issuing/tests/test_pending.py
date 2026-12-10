"""The pending-reference queue, its four fixed reasons and the owner of a day's list (S04; T19).

An issue is pending while it carries one of the four reasons and no live bill link; only a bill
line linked to it clears it. Expected values are written out by hand. Everything is synthetic.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal

import pytest

from clinic.identity import services as identity
from clinic.identity.models import IdentityEvent, User
from clinic.identity.testing import Clock
from clinic.issuing import issues, pending, references
from clinic.issuing.models import IssueDraft, PendingOwner
from clinic.issuing.testing import IssueWorld, make_counter
from clinic.operations.kernel import Outcome
from clinic.operations.reversal import reverse_document
from clinic.shared.errors import ClinicError, ErrorCode

pytestmark = pytest.mark.django_db

DAY = date(2026, 11, 3)
LABELS = [
    "Bill to be written later",
    "Bill written by another person",
    "Non-sale use with purpose",
    "Unknown",
]


def issue_row(outcome: Outcome) -> IssueDraft:
    return IssueDraft.objects.get(posted_document_id=outcome.document_id)


def counts(day: date = DAY) -> dict[str, int]:
    return dict(pending.day_view(day).counts)


def person(name: str, capabilities: list[str], at: datetime) -> User:
    user, _ = identity.console_bootstrap(
        f"syn-{name}", f"SYN {name.title()}", capabilities, reason="synthetic S04 test", at=at
    )
    return user


def test_each_of_the_four_reasons_is_counted_under_its_label(issue_world: IssueWorld) -> None:
    w = issue_world
    w.receive(w.batch_a, "20")
    empty = pending.day_view(DAY)
    assert [label for label, _ in empty.counts] == LABELS
    assert [n for _, n in empty.counts] == [0, 0, 0, 0]
    assert empty.rows == [] and empty.oldest is None and empty.owner is None
    w.issue("1", pending="bill_later")
    w.issue("1", pending="bill_later")
    w.issue("1", pending="other_writer")
    w.issue("1", purpose="clinic_use", note="SYN clinic", pending="")
    w.issue("1", purpose="other_approved", note="SYN approved", pending="")
    w.issue("1", pending="unknown")
    view = pending.day_view(DAY)
    assert view.counts == [
        ("Bill to be written later", 2),
        ("Bill written by another person", 1),
        ("Non-sale use with purpose", 2),
        ("Unknown", 1),
    ]
    assert len(view.rows) == 6
    assert {row.pending_reason for row in view.rows} == {
        "bill_later",
        "other_writer",
        "non_sale",
        "unknown",
    }


def test_the_list_is_oldest_first_and_the_oldest_is_named(
    issue_world: IssueWorld, frozen_clock: Clock
) -> None:
    w = issue_world
    w.receive(w.batch_a, "20")
    first = issue_row(w.issue("1", pending="unknown"))
    frozen_clock.advance(hours=1)
    second = issue_row(w.issue("1", pending="bill_later"))
    frozen_clock.advance(hours=1)
    third = issue_row(w.issue("1", pending="other_writer"))
    view = pending.day_view(DAY)
    assert view.rows == [first, second, third]
    assert view.oldest == first


def test_a_linked_issue_leaves_the_list(full_capture: IssueWorld) -> None:
    w = full_capture
    w.receive(w.batch_a, "20")
    waiting = issue_row(w.issue("3", pending="bill_later"))
    other = issue_row(w.issue("1", pending="bill_later"))
    assert counts()["Bill to be written later"] == 2
    w.record(w.bill_entry(number="80", lines=[(w.item, "3")], for_issue=waiting))
    assert counts()["Bill to be written later"] == 1
    assert pending.day_view(DAY).rows == [other]
    # An issue that captured its bill at the counter was never pending.
    w.issue("1", book="SYN-BOOK-A", number="81")
    assert pending.day_view(DAY).rows == [other]


def test_a_period_bill_in_count_derived_mode_does_not_clear_a_pending_issue(
    issue_world: IssueWorld,
) -> None:
    w = issue_world
    w.receive(w.batch_a, "20")
    waiting = issue_row(w.issue("3", pending="bill_later"))
    w.record(w.bill_entry(number="82", lines=[(w.item, "3")]))
    assert pending.day_view(DAY).rows == [waiting]


def test_a_reversed_issue_leaves_the_list(issue_world: IssueWorld) -> None:
    w = issue_world
    w.receive(w.batch_a, "20")
    gone = w.issue("1", pending="unknown")
    kept = issue_row(w.issue("1", pending="unknown"))
    assert counts()["Unknown"] == 2
    reverse_document(
        w.stock.ctx(), key=uuid.uuid4(), document_id=gone.document_id, reason="SYN mistake"
    )
    assert counts()["Unknown"] == 1
    assert pending.day_view(DAY).rows == [kept]


def test_an_unknown_reference_stays_pending_across_days(
    issue_world: IssueWorld, frozen_clock: Clock
) -> None:
    w = issue_world
    w.receive(w.batch_a, "20")
    unknown = issue_row(w.issue("1", pending="unknown"))
    assert unknown.posted_document is not None
    posted_day = unknown.posted_document.posted_at.date()
    assert posted_day == DAY
    frozen_clock.advance(days=1)
    later = issue_row(w.issue("1", pending="bill_later"))
    next_day = date(2026, 11, 4)
    view = pending.day_view(next_day)
    assert view.rows == [unknown, later]  # still waiting, and the older one first
    assert view.oldest == unknown
    assert (next_day - posted_day).days == 1  # its age in days at that date
    assert view.counts[3] == ("Unknown", 1)
    # The earlier day's list shows what was pending when that day ended.
    assert pending.day_view(DAY).rows == [unknown]
    assert pending.day_view(date(2026, 11, 2)).rows == []
    # Days later, with no bill, it is still there.
    frozen_clock.advance(days=30)
    assert unknown in pending.day_view(date(2026, 12, 4)).rows
    assert pending.pending_issues().count() == 2


def test_the_pending_queue_holds_issues_not_drafts_or_abandoned_work(
    issue_world: IssueWorld,
) -> None:
    w = issue_world
    w.receive(w.batch_a, "20")
    draft = w.draft("1")
    abandoned = w.draft("1")
    issues.abandon(w.ctx().authority, abandoned.pk, abandoned.version, reason="SYN left")
    assert pending.pending_issues().count() == 0
    w.post(draft)
    assert pending.pending_issues().count() == 1
    assert Decimal(1) == IssueDraft.objects.get(posted_document__isnull=False).quantity_base


# --- the owner of a day's list ---


def test_a_person_takes_the_list_and_it_is_audited(issue_world: IssueWorld) -> None:
    w = issue_world
    row = pending.assign_owner(w.ctx().authority, DAY, w.counter, expected_version=0)
    assert (row.day, row.owner, row.assigned_by, row.version) == (DAY, w.counter, w.counter, 1)
    assert pending.day_view(DAY).owner == row
    event = IdentityEvent.objects.get(action="issuing.pending.owner")
    assert (event.actor, event.target_user, event.outcome) == (w.counter, w.counter, "ok")
    assert event.detail == {"day": "2026-11-03", "from": None}
    assert pending.day_view(date(2026, 11, 4)).owner is None  # another day has its own owner


def test_a_stale_expected_version_is_a_version_conflict(issue_world: IssueWorld) -> None:
    w = issue_world
    other = make_counter("syn-counter2", at=w.ctx().at)
    pending.assign_owner(w.ctx().authority, DAY, w.counter, expected_version=0)
    with pytest.raises(ClinicError) as raised:
        pending.assign_owner(w.ctx(user=other).authority, DAY, other, expected_version=0)
    assert raised.value.code is ErrorCode.VERSION_CONFLICT
    owner = PendingOwner.objects.get()
    assert (owner.owner, owner.version) == (w.counter, 1)
    assert IdentityEvent.objects.filter(action="issuing.pending.owner").count() == 1
    with pytest.raises(ClinicError) as ahead:
        pending.assign_owner(w.ctx().authority, DAY, w.counter, expected_version=5)
    assert ahead.value.code is ErrorCode.VERSION_CONFLICT


def test_the_list_can_be_handed_to_someone_else_at_the_version_seen(
    issue_world: IssueWorld,
) -> None:
    w = issue_world
    other = make_counter("syn-counter2", at=w.ctx().at)
    pending.assign_owner(w.ctx().authority, DAY, w.counter, expected_version=0)
    row = pending.assign_owner(w.ctx().authority, DAY, other, expected_version=1)
    assert (row.owner, row.assigned_by, row.version) == (other, w.counter, 2)
    assert PendingOwner.objects.count() == 1  # one owner per day
    handed = IdentityEvent.objects.filter(action="issuing.pending.owner").order_by("at", "id")
    assert handed.count() == 2
    last = handed.filter(target_user=other).get()
    assert last.detail == {"day": "2026-11-03", "from": str(w.counter.pk)}


def test_the_list_cannot_go_to_someone_who_neither_issues_nor_records_bills(
    issue_world: IssueWorld,
) -> None:
    w = issue_world
    viewer = person("viewer", ["catalogue.read", "stock.read"], w.ctx().at)
    with pytest.raises(ClinicError) as raised:
        pending.assign_owner(w.ctx().authority, DAY, viewer, expected_version=0)
    assert raised.value.code is ErrorCode.INVALID_VALUE
    assert not PendingOwner.objects.exists()
    assert not IdentityEvent.objects.filter(action="issuing.pending.owner").exists()


def test_taking_the_list_for_oneself_needs_issue_create_or_reference_record(
    issue_world: IssueWorld,
) -> None:
    w = issue_world
    viewer = person("viewer", ["catalogue.read", "stock.read"], w.ctx().at)
    with pytest.raises(ClinicError) as raised:
        pending.assign_owner(w.ctx(user=viewer).authority, DAY, viewer, expected_version=0)
    assert raised.value.code is ErrorCode.FORBIDDEN
    assert not PendingOwner.objects.exists()


def test_a_person_with_only_issue_create_may_take_the_list_but_not_assign_another(
    issue_world: IssueWorld,
) -> None:
    w = issue_world
    clerk = person("clerk", ["issue.create", "stock.read"], w.ctx().at)
    own = pending.assign_owner(w.ctx(user=clerk).authority, DAY, clerk, expected_version=0)
    assert own.owner == clerk
    with pytest.raises(ClinicError) as raised:
        pending.assign_owner(w.ctx(user=clerk).authority, DAY, w.counter, expected_version=1)
    assert raised.value.code is ErrorCode.FORBIDDEN
    assert PendingOwner.objects.get().owner == clerk
    # Someone holding reference.record may assign the clerk, who may work the list.
    other_day = date(2026, 11, 2)  # an earlier day: a future day has no list (S04 gate, G04-13)
    given = pending.assign_owner(w.ctx().authority, other_day, clerk, expected_version=0)
    assert (given.owner, given.assigned_by) == (clerk, w.counter)


def test_only_people_who_issue_or_record_bills_are_offered_as_owners(
    issue_world: IssueWorld,
) -> None:
    w = issue_world
    clerk = person("clerk", ["issue.create"], w.ctx().at)
    recorder = person("recorder", ["reference.record"], w.ctx().at)
    viewer = person("viewer", ["catalogue.read"], w.ctx().at)
    offered = pending.eligible_owners(w.ctx().at)
    assert {clerk, recorder, w.counter} <= set(offered)
    assert viewer not in offered
    assert w.stock.poster not in offered  # holds neither capability


def test_the_reference_registry_helper_agrees_with_the_queue(full_capture: IssueWorld) -> None:
    w = full_capture
    w.receive(w.batch_a, "20")
    waiting = issue_row(w.issue("3", pending="bill_later"))
    assert not references.is_linked(waiting) and waiting in pending.pending_issues()
    w.record(w.bill_entry(number="90", lines=[(w.item, "3")], for_issue=waiting))
    assert references.is_linked(waiting) and waiting not in pending.pending_issues()
