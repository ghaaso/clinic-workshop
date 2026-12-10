"""Shared S04 test fixtures: a synthetic counter person, stock received through the S02 harness,
and helpers that enter and post an issue the way the screens do. Import into a conftest."""

from __future__ import annotations

import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

import pytest

from clinic.identity import services as identity
from clinic.identity.models import User
from clinic.identity.testing import Clock
from clinic.inventory.models import Batch, Location
from clinic.issuing import issues, references
from clinic.issuing.models import IssueDraft
from clinic.operations import faults
from clinic.operations.kernel import CommandContext, Outcome
from clinic.operations.testing import (
    Line,
    Race,
    Runner,
    StockWorld,
    build_world,
    context_for,
    make_poster,
    race_when,
)
from clinic.operations.testing import post_reference as _post_reference

COUNTER_CAPABILITIES = [
    "catalogue.read",
    "stock.read",
    "issue.create",
    "issue.post",
    "reference.record",
    "report.stock",
]


def make_counter(username: str = "syn-counter", at: datetime | None = None) -> User:
    """A synthetic person holding the counter bundle (console grants, as in the S02 harness)."""
    user, _ = identity.console_bootstrap(
        username,
        "SYN " + username.removeprefix("syn-").title(),
        COUNTER_CAPABILITIES,
        reason="synthetic S04 test",
        at=at,
    )
    return user


@dataclass(slots=True)
class IssueWorld:
    stock: StockWorld
    counter: User

    @property
    def item(self) -> Any:
        return self.stock.item

    @property
    def batch_a(self) -> Batch:
        """Expires 2027-06-30: first out."""
        return self.stock.batch_a

    @property
    def batch_b(self) -> Batch:
        """Expires 2027-12-31."""
        return self.stock.batch_b

    @property
    def pharmacy(self) -> Location:
        return self.stock.pharmacy

    def ctx(self, at: datetime | None = None, user: User | None = None) -> CommandContext:
        return context_for(user or self.counter, at or self.stock.ctx().at)

    def receive(self, batch: Batch, quantity: str, location: Location | None = None) -> Outcome:
        """Stock in through the S02 reference command (a synthetic receipt document)."""
        return _post_reference(
            self.stock.ctx(),
            uuid.uuid4(),
            lines=[Line(batch, location or self.pharmacy, quantity)],
        )

    def draft(
        self,
        quantity: str,
        *,
        batch: Batch | None = None,
        reason: str = "",
        user: User | None = None,
        pack: str | None = None,
    ) -> IssueDraft:
        ctx = self.ctx(user=user)
        conversion = self.item.conversions.get(unit_label=pack) if pack else None
        return issues.start(
            ctx.authority,
            item=self.item,
            conversion=conversion,
            quantity=quantity,
            batch=batch,
            override_reason=reason,
        )

    def post(
        self,
        draft: IssueDraft,
        *,
        key: object | None = None,
        version: int | None = None,
        purpose: str = "dispense",
        note: str = "",
        pending: str = "bill_later",
        book: str = "",
        number: str = "",
        user: User | None = None,
        at: datetime | None = None,
    ) -> Outcome:
        return issues.post(
            self.ctx(at=at, user=user),
            key=key or draft.post_key,
            draft_id=draft.pk,
            version=draft.version if version is None else version,
            purpose=purpose,
            purpose_note=note,
            bill_book=book,
            bill_number=number,
            pending_reason="" if (book or number) else pending,
        )

    def issue(self, quantity: str, **options: Any) -> Outcome:
        draft_options = {k: options.pop(k) for k in ("batch", "reason", "pack") if k in options}
        if "user" in options:
            draft_options["user"] = options["user"]
        return self.post(self.draft(quantity, **draft_options), **options)

    def bill_entry(
        self,
        *,
        book: str = "SYN-BOOK-A",
        number: str = "SYN-0001",
        page: str = "1",
        bill_date: date = date(2026, 11, 3),
        bill_type: str = "ordinary",
        lines: list[tuple[Any, str]] | None = None,
        for_issue: IssueDraft | None = None,
        user: User | None = None,
    ) -> Any:
        """A bill-book entry saved through its three steps (not recorded yet)."""
        authority = self.ctx(user=user).authority
        draft = references.start_entry(
            authority, source_type="bill_book", book=book, page=page, number=number,
            for_issue=for_issue,
        )  # fmt: skip
        draft = references.set_details(
            authority, draft.pk, draft.version, bill_date=bill_date, bill_type=bill_type
        )
        for item, quantity in lines if lines is not None else [(self.item, "2")]:
            references.add_entry_line(
                authority, draft.pk, draft.version, item=item, conversion=None, quantity=quantity
            )
            draft.refresh_from_db()
        return draft

    def record(self, draft: Any, *, key: object | None = None, user: User | None = None) -> Outcome:
        draft.refresh_from_db()
        return references.record(
            self.ctx(user=user), key=key or draft.post_key, draft_id=draft.pk, version=draft.version
        )


def build_issue_world(at: datetime) -> IssueWorld:
    stock = build_world(make_poster(at=at), at)
    return IssueWorld(stock=stock, counter=make_counter(at=at))


@pytest.fixture
def issue_world(frozen_clock: Clock) -> IssueWorld:
    return build_issue_world(frozen_clock.now())


@pytest.fixture
def full_capture(issue_world: IssueWorld) -> IssueWorld:
    """The clinic default mode set to full capture by a configurer (the poster holds
    ``clinic.configure`` in the S02 harness)."""
    issues.set_default_mode(issue_world.stock.ctx().authority, "full_capture", expected_version=1)
    return issue_world


def pause_then_race(
    first: Callable[[], Any], second: Callable[[], Any], *, at: str, wait: float = 0.6
) -> Race:
    """Like S02's ``hold_then_race``, but the first call stops inside its body, at checkpoint
    ``at``, before the kernel forces its deferred foreign-key checks; so the second call meets
    only the locks the first took explicitly up to there, not the FOR KEY SHARE locks those
    checks take on referenced rows. The first call then finishes and commits."""
    holding, release = threading.Event(), threading.Event()

    def hook(reached: str) -> None:
        if reached == at and not holding.is_set():
            holding.set()
            if not release.wait(30):
                raise TimeoutError("The test never released the first call.")

    def paused() -> Any:
        with faults.inject(hook):
            return first()

    return race_when(holding, release, Runner(paused), second, wait=wait, what=at)
