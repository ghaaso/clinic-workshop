"""Regression tests for the S05 review round 1 findings (docs/tasks/s05-counts/evidence/
review-round-1.md): each failed before its fix."""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import timedelta
from decimal import Decimal

import pytest
from django.test import Client

from clinic.identity.models import User
from clinic.identity.testing import Clock
from clinic.inventory import ledger
from clinic.issuing.tests.test_issue_screens import signed_in
from clinic.operations.models import PostedDocument
from clinic.operations.reversal import reverse_document
from clinic.operations.testing import Line, build_world, context_for, make_poster, post_reference
from clinic.reconciliation import cases, periods
from clinic.reconciliation.models import DiscrepancyCase
from clinic.reconciliation.testing import CountWorld, day, local, make_person
from clinic.shared.errors import ClinicError, ErrorCode

pytestmark = pytest.mark.django_db

D = Decimal


def code_of(call: Callable[[], object]) -> ErrorCode:
    with pytest.raises(ClinicError) as raised:
        call()
    return raised.value.code


def test_r01_a_set_aside_count_is_never_applied(count_world: CountWorld) -> None:
    w = count_world
    w.receive(w.batch_a, "50")
    count = w.count({w.batch_a: "0"})  # a mistaken count
    periods.set_aside(w.ctx(w.reviewer).authority, count.pk, reason="SYN counted the wrong shelf")
    assert code_of(lambda: w.apply(count, user=w.second_reviewer)) is ErrorCode.INVALID_VALUE
    assert ledger.on_hand(w.batch_a, w.pharmacy) == D(50)


def test_r02_set_aside_and_boundary_assignment_exclude_each_other(
    period_world: CountWorld, frozen_clock: Clock
) -> None:
    w = period_world
    frozen_clock.current = day(10, 1)
    w.receive(w.batch_a, "10")
    w.count({w.batch_a: "10"})
    frozen_clock.current = day(10, 5)
    first = w.count({w.batch_a: "9"})
    second_line = w.bill(local(10, 5), "1")
    periods.assign_boundary(
        w.ctx(w.reviewer),
        key=uuid.uuid4(),
        bill_line_id=second_line.pk,
        count_id=first.pk,
        side="before",
    )
    refused = code_of(
        lambda: periods.set_aside(w.ctx(w.reviewer).authority, first.pk, reason="SYN")
    )
    assert refused is ErrorCode.INVALID_VALUE
    # The other order: a set-aside count takes no assignment.
    frozen_clock.current = day(10, 9)
    later = w.count({w.batch_a: "9"})
    periods.set_aside(w.ctx(w.reviewer).authority, later.pk, reason="SYN recount")
    late = w.bill(local(10, 9), "1")
    assert (
        code_of(
            lambda: periods.assign_boundary(
                w.ctx(w.reviewer),
                key=uuid.uuid4(),
                bill_line_id=late.pk,
                count_id=later.pk,
                side="before",
            )
        )
        is ErrorCode.INVALID_VALUE
    )


def test_r03_a_stale_opening_count_makes_the_period_incomplete(
    period_world: CountWorld, frozen_clock: Clock
) -> None:
    w = period_world
    frozen_clock.current = day(10, 1)
    w.receive(w.batch_a, "10")
    opening = w.count({w.batch_a: "8"})
    frozen_clock.advance(hours=1)
    # A paper receipt from before the opening count, entered after it.
    w.receive(w.batch_a, "2", occurred_at=day(10, 1) - timedelta(hours=1))
    frozen_clock.current = day(10, 8)
    closing = w.count({w.batch_a: "10"})
    rec = periods.compute(w.period(closing))
    assert any("opening count is stale" in reason for reason in rec.incomplete)
    assert rec.state == "incomplete"
    assert opening.pk == w.period(closing).opening_count_id


def test_r05_an_applied_full_capture_count_holds_its_bills(
    period_world: CountWorld, frozen_clock: Clock
) -> None:
    w = period_world
    w.set_mode("full_capture")
    frozen_clock.current = day(10, 1)
    w.receive(w.batch_a, "10")
    w.count({w.batch_a: "10"})
    frozen_clock.current = day(10, 7, 20)
    line = w.bill(local(10, 3), "1")
    frozen_clock.current = day(10, 8)
    closing = w.count({w.batch_a: "8"})
    w.apply(closing, user=w.reviewer)
    bill = line.bill.document_id
    refused = code_of(
        lambda: reverse_document(
            w.issue.stock.ctx(), key=uuid.uuid4(), document_id=bill, reason="SYN"
        )
    )
    assert refused is ErrorCode.DEPENDENT_POSTINGS
    assert not PostedDocument.objects.filter(reversal_of_id=bill).exists()


def test_r07_whoever_entered_an_observation_does_not_apply_it(count_world: CountWorld) -> None:
    w = count_world
    w.receive(w.batch_a, "10")
    count = w.start(w.reviewer)
    w.observe(count, w.batch_a, "9", user=w.reviewer)
    w.save(count, user=w.counter)  # another person pressed Save
    # Changed expectation (kernel follow-up, G05-24): INVALID_VALUE before.
    assert code_of(lambda: w.apply(count, user=w.reviewer)) is ErrorCode.SEPARATION_REQUIRED
    w.apply(count, user=w.second_reviewer)
    assert ledger.on_hand(w.batch_a, w.pharmacy) == D(9)


def test_r08_evidence_must_concern_the_cases_medicine(
    count_world: CountWorld, frozen_clock: Clock
) -> None:
    w = count_world
    w.receive(w.batch_a, "10")
    w.count({w.batch_a: "9"})
    case = DiscrepancyCase.objects.get()
    other = build_world(make_poster("syn-poster-other", frozen_clock.now()), frozen_clock.now())
    unrelated = post_reference(
        context_for(other.poster), uuid.uuid4(), lines=[Line(other.batch_a, other.pharmacy, "5")]
    )
    authority = w.ctx(w.reviewer).authority
    refused = code_of(
        lambda: cases.record_cause(
            authority,
            case.pk,
            case.version,
            cause="unrecorded_movement",
            evidence_id=unrelated.document_id,
        )
    )
    assert refused is ErrorCode.INVALID_VALUE
    case.refresh_from_db()
    assert case.cause_status == "unknown"


def test_r09_recording_the_cash_explanation_keeps_a_supported_cause(
    count_world: CountWorld, password: str, frozen_clock: Clock
) -> None:
    w = count_world
    w.receive(w.batch_a, "10")
    w.count({w.batch_a: "9"})
    case = DiscrepancyCase.objects.get()
    frozen_clock.advance(minutes=5)
    late = w.receive(w.batch_a, "1", occurred_at=frozen_clock.now() - timedelta(minutes=30))
    evidence = PostedDocument.objects.get(pk=late.document_id)
    cases.record_cause(
        w.ctx(w.reviewer).authority,
        case.pk,
        case.version,
        cause="unrecorded_movement",
        evidence_id=evidence.pk,
    )
    case.refresh_from_db()
    assert case.cause_status == "supported"
    client = signed_in(w.reviewer, password, frozen_clock)
    html = client.get(f"/cases/{case.pk}/cause/").content.decode()
    assert evidence.number in html, "the evidence number is filled in"
    response = client.post(
        f"/cases/{case.pk}/cause/",
        {
            "version": str(case.version),
            "cause": "unrecorded_movement",
            "evidence": evidence.number,
            "cash_explanation": "not_collected",
            "note": "",
        },
    )
    assert response.status_code == 302, response.content.decode()[:2000]
    case.refresh_from_db()
    assert (case.cause_status, case.cash_explanation) == ("supported", "not_collected")


def test_r13_the_link_screen_needs_a_case_capability_too(
    count_world: CountWorld, password: str, frozen_clock: Clock
) -> None:
    w = count_world
    w.receive(w.batch_a, "10")
    w.count({w.batch_a: "9"})
    case = DiscrepancyCase.objects.get()
    clerk: User = make_person(
        "syn-reference-clerk", ["catalogue.read", "reference.record"], frozen_clock.now()
    )
    client: Client = signed_in(clerk, password, frozen_clock)
    assert client.get(f"/cases/{case.pk}/link/").status_code == 403
    assert client.post(f"/cases/{case.pk}/link/", {"version": "1"}).status_code == 403
    case.refresh_from_db()
    assert case.bill_track == "undecided"


def test_the_forest_names_exactly_what_the_link_screen_guard_needs(
    count_world: CountWorld, password: str, frozen_clock: Clock
) -> None:
    """G05-26 (UI-46): each alternative the forest names opens the screen, and a case capability
    without reference.record does not."""
    from clinic.ui.forest import NODE

    w = count_world
    w.receive(w.batch_a, "10")
    w.count({w.batch_a: "9"})
    case = DiscrepancyCase.objects.get()
    for number, alternative in enumerate(NODE["UI-46"].needs):
        holder: User = make_person(f"syn-link-holder{number}", [*alternative], frozen_clock.now())
        client: Client = signed_in(holder, password, frozen_clock)
        assert client.get(f"/cases/{case.pk}/link/").status_code == 200, alternative
    case_only: User = make_person(
        "syn-case-only", ["case.notify", "case.close"], frozen_clock.now()
    )
    assert (
        signed_in(case_only, password, frozen_clock).get(f"/cases/{case.pk}/link/").status_code
        == 403
    )
