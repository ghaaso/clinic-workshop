"""Variance cases: auto-open, independent tracks, Notified sends nothing, the case-to-bill link
and the closure guard (S05; T07 with REC-01 and REC-06).

Synthetic throughout. A missing-medicine bill or a reported cash outcome never proves theft,
loss, liability or resolution, and no field here could say so.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from decimal import Decimal

import pytest
from django.core import mail
from django.db import IntegrityError, ProgrammingError, transaction

from clinic.finance.models import CashReceipt, Journal, Obligation
from clinic.identity.testing import Clock
from clinic.operations.models import Job
from clinic.reconciliation import cases, periods
from clinic.reconciliation.models import CaseEvent, Count, DiscrepancyCase
from clinic.reconciliation.testing import CountWorld, day, local
from clinic.shared.errors import ClinicError, ErrorCode

pytestmark = pytest.mark.django_db
D = Decimal


def code_of(call: Callable[[], object]) -> ErrorCode:
    with pytest.raises(ClinicError) as raised:
        call()
    return raised.value.code


def rec01(w: CountWorld, clock: Clock) -> Count:
    """REC-01, count-derived: O 20 plus receipts 17, six bill lines, closing count 30."""
    clock.current = day(10, 1)
    w.receive(w.batch_a, "20")
    clock.advance(minutes=5)
    w.count({w.batch_a: "20"})
    clock.current = day(10, 2)
    w.receive(w.batch_a, "17")
    clock.current = day(10, 7, 20)
    for dom in range(2, 8):
        w.bill(local(10, dom), "1")
    clock.current = day(10, 8)
    return w.count({w.batch_a: "30"})


def fresh(case: DiscrepancyCase) -> DiscrepancyCase:
    case.refresh_from_db()
    return case


def test_rec01_opens_one_case_for_the_unmatched_quantity(
    period_world: CountWorld, frozen_clock: Clock
) -> None:
    w = period_world
    count = rec01(w, frozen_clock)
    case = DiscrepancyCase.objects.get()
    assert (case.source, case.period_id, case.outcome) == ("period", w.period(count).pk,
                                                           "unbilled_usage")  # fmt: skip
    assert case.quantity == D(1)
    assert (case.cause, case.cause_status, case.bill_track, case.cash_explanation) == (
        "unknown",
        "unknown",
        "undecided",
        "",
    )
    assert case.number == "CASE-0001"
    assert [event.kind for event in case.events.all()] == ["opened"]
    # Posting the usage opens no second case.
    periods.post_usage(w.ctx(w.reviewer), key=uuid.uuid4(), period_id=w.period(count).pk)
    assert DiscrepancyCase.objects.count() == 1
    assert cases.quantity_track(fresh(case)) == "Difference posted; cause unresolved"


def test_agreeing_periods_open_no_case(period_world: CountWorld, frozen_clock: Clock) -> None:
    w = period_world
    frozen_clock.current = day(10, 1)
    w.receive(w.batch_a, "29")
    frozen_clock.advance(minutes=5)
    w.count({w.batch_a: "29"})
    frozen_clock.current = day(10, 7, 20)
    w.bill(local(10, 4), "9")
    frozen_clock.current = day(10, 8)
    w.count({w.batch_a: "20"})
    assert not DiscrepancyCase.objects.exists()


def test_a_first_count_difference_opens_a_count_case(count_world: CountWorld) -> None:
    w = count_world
    w.receive(w.batch_a, "10")
    count = w.count({w.batch_a: "9"})
    case = DiscrepancyCase.objects.get()
    assert (case.source, case.count_id, case.period_id, case.quantity) == (
        "count",
        count.pk,
        None,
        D(1),  # one short: positive, as a period case's shortfall
    )


def test_notified_records_who_was_told_and_sends_nothing(
    period_world: CountWorld, frozen_clock: Clock
) -> None:
    w = period_world
    rec01(w, frozen_clock)
    case = DiscrepancyCase.objects.get()
    jobs = Job.objects.count()
    authority = w.ctx(w.reviewer).authority
    assert (
        code_of(lambda: cases.notify(authority, case.pk, case.version, recipients=" ", note=""))
        is ErrorCode.INVALID_VALUE
    )
    event = cases.notify(
        authority, case.pk, case.version, recipients="SYN Stock Coordinator", note="SYN told"
    )
    assert (event.kind, event.recipients) == ("notified", "SYN Stock Coordinator")
    assert mail.outbox == []  # no e-mail
    assert Job.objects.count() == jobs  # nothing queued to send
    # case.notify is needed.
    clerk = w.ctx(w.counter).authority
    assert (
        code_of(
            lambda: cases.notify(clerk, case.pk, fresh(case).version, recipients="SYN", note="")
        )
        is ErrorCode.FORBIDDEN
    )


def test_rec06_missing_medicine_bill_links_but_never_resolves(
    period_world: CountWorld, frozen_clock: Clock
) -> None:
    w = period_world
    first = rec01(w, frozen_clock)
    periods.post_usage(w.ctx(w.reviewer), key=uuid.uuid4(), period_id=w.period(first).pk)
    case = DiscrepancyCase.objects.get()
    # The next period: O 30, C 25, five ordinary lines plus one missing-medicine line.
    frozen_clock.current = day(10, 14, 20)
    for dom in range(9, 14):
        w.bill(local(10, dom), "1")
    missing = w.bill(local(10, 9), "1", bill_type="missing_medicine")
    frozen_clock.current = day(10, 15)
    nxt = w.count({w.batch_a: "25"})
    rec = periods.compute(w.period(nxt))
    assert (rec.figures.usage, rec.figures.billed, rec.outcome) == (D(5), D(5), "agree")
    assert DiscrepancyCase.objects.count() == 1  # the agreeing period opens none
    authority = w.ctx(w.reviewer).authority
    before = (Journal.objects.count(), Obligation.objects.count(), CashReceipt.objects.count())
    cases.link_bill(authority, case.pk, case.version, bill_line_id=missing.pk)
    case = fresh(case)
    assert (case.bill_track, cases.cash_track(case)) == ("linked", "Unknown")
    assert (Journal.objects.count(), Obligation.objects.count(), CashReceipt.objects.count()) == (
        before
    )
    # An ordinary line is never linked to a case, and a line is linked once.
    ordinary = w.bill(local(10, 14), "1")
    assert (
        code_of(lambda: cases.link_bill(authority, case.pk, case.version, bill_line_id=ordinary.pk))
        is ErrorCode.INVALID_VALUE
    )
    assert (
        code_of(lambda: cases.link_bill(authority, case.pk, case.version, bill_line_id=missing.pk))
        is ErrorCode.BILL_LINE_ASSIGNED
    )
    cases.report_cash(authority, case.pk, case.version, explanation="unknown")
    case = fresh(case)
    closer = w.ctx(w.second_reviewer).authority
    # RESOLVED is blocked: the cause is not supported, whatever the bill or cash shows.
    assert (
        code_of(lambda: cases.close(closer, case.pk, case.version, outcome="resolved"))
        is ErrorCode.INVALID_VALUE
    )
    # The missing-medicine bill is not evidence of a cause either.
    assert code_of(
        lambda: cases.record_cause(
            authority, case.pk, case.version, cause="bill_not_written",
            evidence_id=missing.bill.document_id,
        )
    ) is ErrorCode.INVALID_VALUE  # fmt: skip
    assert (
        code_of(lambda: cases.close(closer, case.pk, case.version, outcome="closed_unexplained"))
        is ErrorCode.INVALID_VALUE
    )  # a reason is required
    cases.close(
        closer, case.pk, case.version, outcome="closed_unexplained",
        reason="SYN no evidence of the cause",
    )  # fmt: skip
    case = fresh(case)
    assert (case.status, case.closed_by_id) == ("closed_unexplained", w.second_reviewer.pk)
    assert (
        code_of(lambda: cases.notify(authority, case.pk, case.version, recipients="SYN", note=""))
        is ErrorCode.INVALID_VALUE
    )  # closed


def test_resolved_needs_a_supported_cause_with_evidence(
    period_world: CountWorld, frozen_clock: Clock
) -> None:
    w = period_world
    rec01(w, frozen_clock)
    case = DiscrepancyCase.objects.get()
    authority = w.ctx(w.reviewer).authority
    cases.record_cause(authority, case.pk, case.version, cause="bill_not_written")
    case = fresh(case)
    assert case.cause_status == "reported"
    cases.set_bill_track(authority, case.pk, case.version, track="none")
    case = fresh(case)
    cases.report_cash(authority, case.pk, case.version, explanation="not_collected")
    case = fresh(case)
    closer = w.ctx(w.second_reviewer).authority
    assert (
        code_of(lambda: cases.close(closer, case.pk, case.version, outcome="resolved"))
        is ErrorCode.INVALID_VALUE
    )
    # Evidence: an ordinary bill dated in the period, found later (a posted, visible document).
    evidence = w.bill(local(10, 6), "1")
    cases.record_cause(
        authority, case.pk, case.version, cause="bill_missing_or_misdated",
        evidence_id=evidence.bill.document_id,
    )  # fmt: skip
    case = fresh(case)
    assert case.cause_status == "supported"
    cases.close(closer, case.pk, case.version, outcome="resolved")
    assert fresh(case).status == "resolved"
    # The closure guard holds in the database too.
    with pytest.raises((IntegrityError, ProgrammingError)), transaction.atomic():
        DiscrepancyCase.objects.filter(pk=case.pk).update(cause_status="reported")


def test_closing_needs_every_track_and_case_close(
    period_world: CountWorld, frozen_clock: Clock
) -> None:
    w = period_world
    rec01(w, frozen_clock)
    case = DiscrepancyCase.objects.get()
    authority = w.ctx(w.reviewer).authority
    assert code_of(
        lambda: cases.close(authority, case.pk, case.version, outcome="closed_unexplained",
                            reason="SYN")
    ) is ErrorCode.INVALID_VALUE  # fmt: skip
    clerk = w.ctx(w.counter).authority
    assert code_of(
        lambda: cases.close(clerk, case.pk, case.version, outcome="closed_unexplained",
                            reason="SYN")
    ) is ErrorCode.FORBIDDEN  # fmt: skip
    assert (
        code_of(
            lambda: cases.set_bill_track(authority, case.pk, case.version, track="not_prepared")
        )
        is ErrorCode.INVALID_VALUE
    )  # a reason is required
    cases.set_bill_track(
        authority, case.pk, case.version, track="not_prepared", note="SYN patient not traced"
    )
    assert (
        code_of(lambda: cases.set_bill_track(authority, case.pk, case.version, track="none"))
        is ErrorCode.VERSION_CONFLICT
    )  # the version moved on


def test_case_events_are_append_only(period_world: CountWorld, frozen_clock: Clock) -> None:
    w = period_world
    rec01(w, frozen_clock)
    for change in (
        lambda: CaseEvent.objects.update(note="SYN"),
        lambda: CaseEvent.objects.all().delete(),
        lambda: DiscrepancyCase.objects.all().delete(),
    ):
        with pytest.raises((IntegrityError, ProgrammingError)), transaction.atomic():
            change()


def test_no_blame_or_payer_vocabulary() -> None:
    """The lists and fields name no theft, loss, liability, payer, deduction or staff fault."""
    from clinic.reconciliation import models

    words = " ".join(
        [label for _, label in models.CAUSES + models.CASH_EXPLANATIONS + models.BILL_TRACKS]
        + [name for name, _ in models.CAUSES + models.CASH_EXPLANATIONS]
        + [field.name for field in DiscrepancyCase._meta.get_fields()]
    ).lower()
    for word in ("theft", "stolen", "loss", "liab", "payer", "deduct", "salary", "fault", "blame"):
        assert word not in words
