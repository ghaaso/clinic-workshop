"""Shared S05 test fixtures: a synthetic item with stock, a counter and two reviewers, and helpers
that count, observe and save the way the screens do. Import into a test module or conftest.

Every person, item, batch and bill here is synthetic (``SYN``). Expected values in tests are
written out by hand; nothing here computes a reconciliation.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

import pytest

from clinic.identity import services as identity
from clinic.identity.models import User
from clinic.identity.testing import Clock
from clinic.inventory.models import Batch, Location
from clinic.issuing import issues
from clinic.issuing.models import BillLine, IssueDraft, IssuingSettings
from clinic.issuing.testing import IssueWorld, build_issue_world
from clinic.operations.kernel import CommandContext, Outcome
from clinic.operations.testing import Line, context_for
from clinic.operations.testing import post_reference as _post_reference
from clinic.reconciliation import adjustments, counts
from clinic.reconciliation.models import Count, CountLine, ReconciliationPeriod

COUNTER_CAPABILITIES = ["catalogue.read", "stock.read", "count.capture"]
REVIEWER_CAPABILITIES = [
    "catalogue.read",
    "stock.read",
    "count.capture",
    "stock.adjust",
    "stock.reverse",
    "reconciliation.review",
    "case.notify",
    "case.close",
    "reference.record",
    "audit.read",
]


def make_person(username: str, capabilities: list[str], at: datetime) -> User:
    user, _ = identity.console_bootstrap(
        username,
        "SYN " + username.removeprefix("syn-").replace("-", " ").title(),
        capabilities,
        reason="synthetic S05 test",
        at=at,
    )
    return user


@dataclass(slots=True)
class CountWorld:
    issue: IssueWorld
    counter: User
    reviewer: User
    second_reviewer: User
    bills: int = 0

    @property
    def item(self) -> Any:
        return self.issue.item

    @property
    def batch_a(self) -> Batch:
        return self.issue.batch_a

    @property
    def batch_b(self) -> Batch:
        return self.issue.batch_b

    @property
    def pharmacy(self) -> Location:
        return self.issue.pharmacy

    @property
    def hold(self) -> Location:
        return self.issue.stock.hold

    @property
    def now(self) -> datetime:
        return self.issue.stock.ctx().at

    def ctx(self, user: User | None = None, at: datetime | None = None) -> CommandContext:
        return context_for(user or self.counter, at or self.now)

    def receive(
        self,
        batch: Batch,
        quantity: str,
        location: Location | None = None,
        *,
        occurred_at: datetime | None = None,
        kind: str = "receipt",
    ) -> Outcome:
        """A synthetic stock document through the S02 reference command (receipt, return or
        adjustment lines), as the purchasing and return commands post them."""
        return _post_reference(
            self.issue.stock.ctx(),
            uuid.uuid4(),
            lines=[Line(batch, location or self.pharmacy, quantity, kind=kind)],
            occurred_at=occurred_at,
        )

    def start(self, user: User | None = None, key: object | None = None) -> Count:
        return counts.start(self.ctx(user).authority, item=self.item, key=key or uuid.uuid4())

    def observe(
        self,
        count: Count,
        batch: Batch,
        observed: str | None,
        *,
        location: Location | None = None,
        method: str = "counted_by",
        name: str = "SYN Counter",
        user: User | None = None,
    ) -> CountLine:
        count.refresh_from_db()
        return counts.record_observation(
            self.ctx(user).authority,
            count.pk,
            count.version,
            batch=batch,
            location=location or self.pharmacy,
            observed=observed,
            method=method if observed not in (None, "") else "",
            observer_name=name if observed not in (None, "") else "",
        )

    def save(self, count: Count, *, user: User | None = None, key: object | None = None) -> Outcome:
        count.refresh_from_db()
        return counts.save(
            self.ctx(user), key=key or count.post_key, count_id=count.pk, version=count.version
        )

    def count(
        self,
        observed: dict[Batch, str | None],
        *,
        user: User | None = None,
        location: Location | None = None,
    ) -> Count:
        """Start, observe each batch and save, as one person (the counter by default)."""
        count = self.start(user)
        for batch, value in observed.items():
            self.observe(count, batch, value, user=user, location=location)
        self.save(count, user=user)
        count.refresh_from_db()
        return count

    def bill(self, bill_date: date, quantity: str, *, bill_type: str = "ordinary") -> BillLine:
        """One synthetic bill-book entry with one line of the item, recorded by the S04
        counter; returns its line."""
        self.bills += 1
        draft = self.issue.bill_entry(
            number=f"SYN-{self.bills:04d}",
            bill_date=bill_date,
            bill_type=bill_type,
            lines=[(self.item, quantity)],
        )
        outcome = self.issue.record(draft)
        return BillLine.objects.get(bill__document_id=outcome.document_id)

    def set_mode(self, mode: str) -> None:
        """The clinic default mode (the S02 poster holds ``clinic.configure``)."""
        row = IssuingSettings.objects.first()
        version = row.version if row is not None else 1
        issues.set_default_mode(self.issue.stock.ctx().authority, mode, expected_version=version)

    def apply(self, count: Count, *, user: User | None = None) -> Outcome:
        return adjustments.apply_count(
            self.ctx(user or self.reviewer), key=uuid.uuid4(), count_id=count.pk
        )

    def period(self, count: Count) -> ReconciliationPeriod:
        return ReconciliationPeriod.objects.get(closing_count=count)

    def abandon_refused_issues(self) -> None:
        """Abandon the item's unposted issue drafts (an issue refused by a count's gate keeps
        its draft, which holds back applying that count: gate G05-01)."""
        for draft in IssueDraft.objects.filter(item=self.item, status="draft"):
            issues.abandon(
                context_for(draft.created_by, self.now).authority,
                draft.pk,
                draft.version,
                reason="SYN refused by the count's gate",
            )


def build_count_world(at: datetime) -> CountWorld:
    issue = build_issue_world(at)
    return CountWorld(
        issue=issue,
        counter=make_person("syn-count-clerk", COUNTER_CAPABILITIES, at),
        reviewer=make_person("syn-reviewer-a", REVIEWER_CAPABILITIES, at),
        second_reviewer=make_person("syn-reviewer-b", REVIEWER_CAPABILITIES, at),
    )


@pytest.fixture
def count_world(frozen_clock: Clock) -> CountWorld:
    return build_count_world(frozen_clock.now())


@pytest.fixture
def period_world(frozen_clock: Clock) -> CountWorld:
    """The same world built on 1 September 2026, so periods in September and October run
    with every grant already effective."""
    frozen_clock.current = day(9, 1)
    return build_count_world(frozen_clock.now())


def day(month: int, dom: int, hour: int = 9) -> datetime:
    """A synthetic instant in 2026 (UTC, the development time zone)."""
    from datetime import UTC

    return datetime(2026, month, dom, hour, 0, tzinfo=UTC)


def local(month: int, dom: int) -> date:
    return date(2026, month, dom)
