"""Period controls (T13 as far as S02 reaches): a backdated source never rewrites a closed period.

The frozen clock stands at 2026-11-03 09:00 UTC, so the business date is 2026-11-03.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime

import pytest
from django.db import IntegrityError, transaction

from clinic.identity.models import User
from clinic.identity.permissions import Authority
from clinic.operations import periods
from clinic.operations.models import AuditEvent, PeriodClose, PeriodControl, PostedDocument
from clinic.operations.testing import Line, StockWorld, post_reference
from clinic.shared.errors import ClinicError, ErrorCode

pytestmark = pytest.mark.django_db


def _authority(world: StockWorld) -> Authority:
    return Authority(world.poster, mfa_verified=True, at=world.ctx().at)


def _receipt(world: StockWorld, **kwargs: object) -> PostedDocument:
    outcome = post_reference(
        world.ctx(),
        uuid.uuid4(),
        lines=[Line(world.batch_a, world.pharmacy, "1")],
        **kwargs,  # type: ignore[arg-type]
    )
    return PostedDocument.objects.get(pk=outcome.document_id)


def test_closing_a_period_moves_the_boundary_forward_with_a_record_and_audit(
    world: StockWorld,
) -> None:
    assert periods.closed_through() is None
    record = periods.close_period(
        _authority(world), through=date(2026, 10, 31), reason=" Month  end "
    )
    assert (record.closed_through, record.previous, record.reason) == (
        date(2026, 10, 31),
        None,
        "Month end",
    )
    second = periods.close_period(_authority(world), through=date(2026, 11, 1), reason="Day")
    assert second.previous == date(2026, 10, 31)
    assert periods.closed_through() == date(2026, 11, 1)
    assert PeriodClose.objects.count() == 2
    assert AuditEvent.objects.filter(action="operations.period.close").count() == 2


@pytest.mark.parametrize(
    ("through", "reason", "code"),
    [
        (date(2026, 11, 3), "Today", ErrorCode.INVALID_VALUE),
        (date(2026, 10, 31), "Same again", ErrorCode.PERIOD_CLOSED),
        (date(2026, 10, 1), "Earlier", ErrorCode.PERIOD_CLOSED),
        (date(2026, 11, 2), "   ", ErrorCode.INVALID_VALUE),
    ],
)
def test_a_period_is_never_reopened_and_never_closed_through_today(
    world: StockWorld, through: date, reason: str, code: ErrorCode
) -> None:
    periods.close_period(_authority(world), through=date(2026, 10, 31), reason="Month end")
    with pytest.raises(ClinicError) as raised:
        periods.close_period(_authority(world), through=through, reason=reason)
    assert raised.value.code is code
    assert periods.closed_through() == date(2026, 10, 31)


def test_closing_needs_the_close_capability(world: StockWorld) -> None:
    clerk = User.objects.create_user("syn-clerk", "SYN Clerk", "SYN-password-x1")
    with pytest.raises(ClinicError) as raised:
        periods.close_period(
            Authority(clerk, mfa_verified=True, at=world.ctx().at),
            through=date(2026, 10, 31),
            reason="x",
        )
    assert raised.value.code is ErrorCode.FORBIDDEN
    assert periods.closed_through() is None


def test_a_backdated_event_posts_today_but_never_into_the_closed_period(world: StockWorld) -> None:
    periods.close_period(_authority(world), through=date(2026, 11, 1), reason="Closed")
    late = _receipt(world, occurred_at=datetime(2026, 10, 15, 10, 0, tzinfo=UTC))
    assert (late.occurred_at.date(), late.posting_date) == (date(2026, 10, 15), date(2026, 11, 3))
    assert _receipt(world, posting_date=date(2026, 11, 2)).posting_date == date(2026, 11, 2)
    with pytest.raises(ClinicError) as raised:
        _receipt(world, posting_date=date(2026, 11, 1))
    assert raised.value.code is ErrorCode.PERIOD_CLOSED
    assert dict(raised.value.field_errors) == {"posting_date": ("Use a date after 2026-11-01.",)}
    with pytest.raises(ClinicError) as future:
        _receipt(world, posting_date=date(2026, 11, 4))
    assert future.value.code is ErrorCode.INVALID_VALUE


def test_the_database_refuses_a_document_dated_in_a_closed_period_and_a_reopening(
    world: StockWorld,
) -> None:
    document = _receipt(world, posting_date=date(2026, 10, 30))
    periods.close_period(_authority(world), through=date(2026, 10, 31), reason="Closed")
    document.pk = uuid.uuid4()
    document.number = "SYS-999999"
    document.source_id = uuid.uuid4()
    with pytest.raises(IntegrityError, match="closed"), transaction.atomic():
        document.save(force_insert=True)
    with pytest.raises(IntegrityError, match="never reopened"), transaction.atomic():
        PeriodControl.objects.update(closed_through=date(2026, 10, 1))
