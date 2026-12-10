"""Synthetic S09 test world: viewers who hold exactly the named capabilities, stock and money
posted on chosen dates through the S02 reference command, and a helper that reads a report the
way a request does (inside one snapshot, as the viewer).

Everything is invented (``syn-*`` people, ``SYN`` names, the synthetic LCU/2 currency). Expected
values in the tests are written out by hand from the inputs; nothing here computes a metric.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import pytest
from django.test import Client

from clinic.finance.testing import make_person
from clinic.identity.permissions import Authority
from clinic.identity.testing import Clock, enrol, sign_in_client
from clinic.inventory.models import Batch, Location
from clinic.operations.kernel import Outcome
from clinic.operations.testing import (
    Line,
    StockWorld,
    build_world,
    context_for,
    make_poster,
    post_reference,
    random_tag,
)
from clinic.reporting import registry
from clinic.reporting.envelope import Params, Report, parse_params


def day(month: int, dom: int, hour: int = 9) -> datetime:
    """A synthetic instant in 2026 (UTC, the development time zone)."""
    return datetime(2026, month, dom, hour, 0, tzinfo=UTC)


def local(month: int, dom: int) -> date:
    return date(2026, month, dom)


@pytest.fixture
def stock_world(frozen_clock: Clock) -> StockWorld:
    """One synthetic item with two batches, the pharmacy and HOLD, as the S02 harness builds it."""
    frozen_clock.current = day(11, 1)
    return build_world(make_poster(at=frozen_clock.now()), frozen_clock.now())


@pytest.fixture
def viewer(frozen_clock: Clock) -> Callable[..., Authority]:
    """``viewer("report.stock", ...)``: an Authority holding exactly those capabilities."""

    def make(*capabilities: str, name: str | None = None, at: datetime | None = None) -> Authority:
        username = name or f"syn-viewer-{random_tag(6)}"
        moment = at or frozen_clock.now()
        user = make_person(username, list(capabilities), moment)
        return Authority(user, mfa_verified=True, at=frozen_clock.now())

    return make


@pytest.fixture
def client_for(frozen_clock: Clock, password: str) -> Callable[..., Client]:
    """A signed-in browser client for a new synthetic person holding exactly these capabilities."""

    def make(*capabilities: str) -> Client:
        user = make_person(f"syn-client-{random_tag(6)}", list(capabilities), frozen_clock.now())
        user.set_password(password)
        user.must_change_password = False
        user.save()
        enrol(user, frozen_clock.now())
        return sign_in_client(user, password, frozen_clock)

    return make


def receive(
    world: StockWorld,
    quantity: str,
    *,
    at: datetime,
    batch: Batch | None = None,
    location: Location | None = None,
    unit_cost: str | None = None,
    kind: str = "receipt",
) -> Outcome:
    """A synthetic stock document posted on the local date of ``at``."""
    return post_reference(
        context_for(world.poster, at),
        uuid.uuid4(),
        lines=[
            Line(
                batch or world.batch_a,
                location or world.pharmacy,
                quantity,
                kind=kind,
                unit_cost=unit_cost,
            )
        ],
        posting_date=at.date(),
        occurred_at=at,
    )


def reverse(world: StockWorld, outcome: Outcome, *, at: datetime) -> Outcome:
    from clinic.operations.reversal import reverse_document

    assert outcome.document_id is not None
    return reverse_document(
        context_for(world.poster, at),
        key=uuid.uuid4(),
        document_id=outcome.document_id,
        reason="SYN entered twice",
    )


def read(
    authority: Authority,
    key: str,
    query: dict[str, str] | None = None,
    *,
    today: date | None = None,
) -> Report:
    """The report ``key`` for ``authority`` exactly as the page and the JSON route build it."""
    metric = registry.get(key)
    assert metric is not None, key
    params: Params = parse_params(query or {}, metric.params, today=today, allow_from=metric.flow)
    return registry.run(authority, metric, params)


def cells(report: Report, column: str) -> list[Any]:
    return [row.cells[column] for row in report.rows]


def qty(text: str) -> Decimal:
    return Decimal(text)
