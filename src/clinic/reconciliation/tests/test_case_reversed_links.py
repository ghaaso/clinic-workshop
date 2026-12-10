"""A case's bill and cash links whose documents were reversed show as reversed, not as linked
(G05-23, S05 proposal 14, D05-33). Display only: the recorded tracks, the closure rules and
the links themselves are unchanged.

Synthetic throughout (LCU/2). A missing-medicine bill or a cash record never proves theft,
loss, liability or resolution, and reversing one says nothing about a payer either.
"""

from __future__ import annotations

import uuid

import pytest

from clinic.finance import cash
from clinic.finance.testing import build_cash_world
from clinic.identity.testing import Clock
from clinic.issuing.tests.test_issue_screens import signed_in
from clinic.operations.models import PostedDocument
from clinic.operations.reversal import reverse_document
from clinic.operations.testing import lcu
from clinic.reconciliation import cases
from clinic.reconciliation.models import CaseCashLink, DiscrepancyCase
from clinic.reconciliation.testing import CountWorld, day, local

pytestmark = pytest.mark.django_db


def _case(w: CountWorld, clock: Clock) -> DiscrepancyCase:
    clock.current = day(10, 1)
    w.receive(w.batch_a, "20")
    clock.advance(minutes=5)
    w.count({w.batch_a: "19"})
    return DiscrepancyCase.objects.get()


def _fresh(case: DiscrepancyCase) -> DiscrepancyCase:
    case.refresh_from_db()
    return case


def _page(w: CountWorld, case: DiscrepancyCase, password: str, clock: Clock) -> str:
    response = signed_in(w.reviewer, password, clock).get(f"/cases/{case.pk}/")
    assert response.status_code == 200
    return response.content.decode()


def test_a_reversed_missing_medicine_bill_shows_as_reversed_on_the_case(
    period_world: CountWorld, frozen_clock: Clock, password: str
) -> None:
    w = period_world
    case = _case(w, frozen_clock)
    frozen_clock.advance(hours=1)
    missing = w.bill(local(10, 1), "1", bill_type="missing_medicine")
    authority = w.ctx(w.reviewer).authority
    cases.link_bill(authority, case.pk, case.version, bill_line_id=missing.pk)
    case = _fresh(case)
    assert cases.bill_track(case) == "Missing-medicine bill linked"
    reverse_document(
        w.issue.stock.ctx(), key=uuid.uuid4(), document_id=missing.bill.document_id,
        reason="SYN entered against the wrong book",
    )  # fmt: skip
    case = _fresh(case)
    assert case.bill_track == "linked"  # the recorded track is unchanged: display only
    assert cases.bill_track(case) == "Missing-medicine bill linked, since reversed"
    assert "Missing-medicine bill linked, since reversed" in _page(w, case, password, frozen_clock)


def test_a_reversed_cash_record_shows_as_reversed_and_a_standing_one_as_linked(
    period_world: CountWorld, frozen_clock: Clock, password: str
) -> None:
    w = period_world
    case = _case(w, frozen_clock)
    money = build_cash_world(frozen_clock.now())
    receipts = [
        cash.receive_cash(
            money.ctx(),
            key=uuid.uuid4(),
            cash_account_id=money.till.pk,
            amount=lcu(500),
            reference_source="bill_book",
            reference=f"SYN-BB-CASE-{n}",
        )
        for n in (1, 2)
    ]
    # Linked as S05's link_cash links it (the reviewer here holds no finance capability, so
    # the rows are written directly; the display is what is under test).
    first = PostedDocument.objects.get(pk=receipts[0].document_id)
    CaseCashLink.objects.create(
        case=case, document=first, linked_by=w.reviewer, linked_at=frozen_clock.now()
    )
    assert cases.cash_track(case) == "Cash record linked"
    reverse_document(money.ctx(), key=uuid.uuid4(), document_id=first.pk, reason="SYN mistake")
    assert cases.cash_track(case) == "Linked cash record since reversed"
    cases.report_cash(w.ctx(w.reviewer).authority, case.pk, case.version, explanation="unknown")
    case = _fresh(case)
    assert cases.cash_track(case).startswith("Linked cash record since reversed; reported: ")
    assert "Linked cash record since reversed" in _page(w, case, password, frozen_clock)
    # One standing record among the links: linked.
    second = PostedDocument.objects.get(pk=receipts[1].document_id)
    CaseCashLink.objects.create(
        case=case, document=second, linked_by=w.reviewer, linked_at=frozen_clock.now()
    )
    assert cases.cash_track(case) == "Cash record linked"
