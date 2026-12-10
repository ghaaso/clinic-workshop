"""S08 restriction (T12): no role without the payroll grants can read or infer a pay amount
through History, document detail, Operation status, reversal, the Money pages, aggregates, audit
events or error bodies; the salary account's balance and history need ``cash.full`` after S08's
postings (D08-14 closes the S07-noted History gap for them).

The amounts are distinctive (313.37 accrued, 324.68 after a correction, 123.45 paid) so that a
leak in any page body is caught by plain text search. The pay screens' own addresses are
attacked in ``test_pay_screens``. S08 has no search, job or file surface (no route, job type or
attachment is created): ``test_no_job_or_file_is_created`` keeps that true.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass

import pytest
from django.test import Client

from clinic.finance import cash, reports
from clinic.finance.models import CashClose, CashCloseReview
from clinic.finance.testing import make_person
from clinic.finance.tests.test_money_screens import signed_in
from clinic.identity.models import IdentityEvent
from clinic.identity.permissions import Authority
from clinic.identity.testing import Clock
from clinic.operations.models import AuditEvent, Job, OperationRecord, PostedDocument
from clinic.operations.reversal import reverse_document
from clinic.operations.testing import context_for, lcu, without_identifiers
from clinic.operations.visibility import can_view, split_visible, visible_documents
from clinic.people import accruals, payments
from clinic.people.models import PayPayment
from clinic.people.testing import PayWorld, accrue, correct, pay
from clinic.shared.errors import ClinicError, ErrorCode
from clinic.ui.forest import ROLE

pytestmark = pytest.mark.django_db

SECRETS = ("313.37", "31337", "324.68", "32468", "123.45", "12345", "11.31", "876.55", "87655")
ATTACKERS = ("counter", "finance_operator", "doctor_reviewer", "system_maintainer")
# Payroll reading without cash.full: sees accruals and corrections, never the salary account.
PAYROLL_READER = ["payroll.read", "audit.read", "report.finance"]
# Gate G08-19: every money page, the batch export and the catalogue search as well.
PAGES = (
    "/history/",
    "/money/",
    "/money/reconciliation/",
    "/money/expense/",
    "/money/receipt/",
    "/money/transfer/",
    "/money/cash-close/",
    "/money/pay/",
    "/people/",
    "/stock/batches/export.csv",
    "/stock/?q=SYN",
)


@dataclass(slots=True)
class Posted:
    accrual: PostedDocument
    correction: PostedDocument
    payment: PostedDocument
    keys: tuple[uuid.UUID, ...]


@pytest.fixture
def posted(pay_world: PayWorld) -> Posted:
    pay_world.fund(100_000)
    original = accrue(pay_world, 31_337)
    version = correct(pay_world, original, 32_468)
    outcome = pay(pay_world, original, 12_345)
    record = PayPayment.objects.get()
    assert original.posted_document is not None and version.posted_document is not None
    keys = tuple(
        OperationRecord.objects.filter(
            document__isnull=False, restricted=True, operation__startswith="people."
        ).values_list("pk", flat=True)
    )
    assert outcome.key in keys and len(keys) == 3
    return Posted(original.posted_document, version.posted_document, record.document, keys)


def _documents(posted: Posted) -> list[PostedDocument]:
    return [posted.accrual, posted.correction, posted.payment]


def _client(
    name: str, capabilities: object, world: PayWorld, password: str, clock: Clock
) -> Client:
    person = make_person(name, sorted(capabilities), world.at)  # type: ignore[call-overload]
    return signed_in(person, password, clock)


def _no_secret(body: bytes, *also: str) -> None:
    text = without_identifiers(body.decode())
    for secret in (*SECRETS, *also):
        assert secret not in text, secret


@pytest.mark.parametrize("role", ATTACKERS)
def test_no_role_without_payroll_sees_a_pay_document_anywhere(
    role: str, pay_world: PayWorld, posted: Posted, password: str, frozen_clock: Clock
) -> None:
    capabilities = ROLE[role].capabilities
    assert "payroll.read" not in capabilities
    authority = Authority(
        make_person(f"syn-{role}-svc", sorted(capabilities), pay_world.at),
        mfa_verified=True,
        at=pay_world.at,
    )
    numbers = [document.number for document in _documents(posted)]
    assert not visible_documents(authority).filter(number__in=numbers).exists()
    assert not any(can_view(authority, document) for document in _documents(posted))
    assert split_visible(authority, _documents(posted)) == ([], 3)
    client = _client(f"syn-{role}", capabilities, pay_world, password, frozen_clock)
    for page in PAGES:
        response = client.get(page)
        assert response.status_code in {200, 403}, (page, response.status_code)
        _no_secret(response.content, *numbers)
    for document in _documents(posted):
        response = client.get(f"/history/{document.pk}/")
        assert response.status_code == 403
        _no_secret(response.content, *numbers)
        missing = client.get(f"/history/{uuid.uuid4()}/")
        assert missing.content.replace(b"\n", b"") != b"" and missing.status_code == 403
    for key in posted.keys:
        screen = client.get(f"/operations/{key}/")
        assert screen.status_code == 200
        _no_secret(screen.content, *numbers)
        status = client.get(f"/operations/{key}/", HTTP_ACCEPT="application/json")
        assert status.json() == {"key": str(key), "state": "not_found"}


@pytest.mark.parametrize("role", ATTACKERS)
def test_no_role_without_payroll_can_reverse_or_probe_a_pay_document(
    role: str, pay_world: PayWorld, posted: Posted
) -> None:
    person = make_person(f"syn-{role}-rev", sorted(ROLE[role].capabilities), pay_world.at)
    for document in _documents(posted):
        with pytest.raises(ClinicError) as refused:
            reverse_document(
                context_for(person, pay_world.at),
                key=uuid.uuid4(),
                document_id=document.pk,
                reason="SYN probe",
            )
        assert refused.value.code is ErrorCode.FORBIDDEN
        unknown = ClinicError(ErrorCode.FORBIDDEN, refused.value.message)
        with pytest.raises(ClinicError) as missing:
            reverse_document(
                context_for(person, pay_world.at),
                key=uuid.uuid4(),
                document_id=uuid.uuid4(),
                reason="SYN probe",
            )
        assert (missing.value.code, missing.value.message) == (unknown.code, unknown.message)


def test_a_payroll_reader_without_cash_full_never_sees_the_salary_account(
    pay_world: PayWorld, posted: Posted, password: str, frozen_clock: Clock
) -> None:
    """D08-14: accruals and corrections are payroll records (payroll.read); the payment moved the
    salary-paying account, whose balance and history need cash.full (D07-12)."""
    authority = Authority(
        make_person("syn-pay-reader-svc", PAYROLL_READER, pay_world.at),
        mfa_verified=True,
        at=pay_world.at,
    )
    assert can_view(authority, posted.accrual) and can_view(authority, posted.correction)
    assert not can_view(authority, posted.payment)
    assert not visible_documents(authority).filter(pk=posted.payment.pk).exists()
    assert split_visible(authority, _documents(posted)) == ([posted.accrual, posted.correction], 1)
    assert not cash.may_see(authority, pay_world.salary)
    assert pay_world.salary not in reports.visible_cash_accounts(authority)
    client = _client("syn-pay-reader", PAYROLL_READER, pay_world, password, frozen_clock)
    history = client.get("/history/")
    assert history.status_code == 200
    assert posted.accrual.number.encode() in history.content
    _no_secret(history.content, posted.payment.number, "123.45", "876.55")
    detail = client.get(f"/history/{posted.payment.pk}/")
    assert detail.status_code == 403
    _no_secret(detail.content, posted.payment.number)
    accrual_page = client.get(f"/history/{posted.accrual.pk}/")
    assert accrual_page.status_code == 200
    shown_page = without_identifiers(accrual_page.content.decode())
    for hidden in (posted.payment.number, "123.45", "12345", "876.55"):
        assert hidden not in shown_page
    for page in ("/money/", "/money/reconciliation/"):
        _no_secret(client.get(page).content, "876.55")


def test_the_salary_account_history_needs_cash_full_after_pay_postings(
    pay_world: PayWorld, posted: Posted
) -> None:
    with_full = Authority(
        make_person("syn-pay-auditor", [*PAYROLL_READER, "cash.full"], pay_world.at),
        mfa_verified=True,
        at=pay_world.at,
    )
    assert all(can_view(with_full, document) for document in _documents(posted))
    assert cash.may_see(with_full, pay_world.salary)
    assert cash.recorded_balance(pay_world.salary) == 87_655


@pytest.mark.parametrize("viewer", ["cash-full-holder", "finance-reporter-without-cash-full"])
def test_the_money_aggregates_carry_no_pay_amount(
    viewer: str, pay_world: PayWorld, posted: Posted
) -> None:
    """The Money summary and the control reconciliation leave restricted accounts out for
    everyone; no all-expense total includes payroll expense. Run as a cash.full holder (the S07
    cashier, who sees the salary account and its 876.55 balance, but never a payroll account)
    and as a report.finance holder without cash.full (gate G08-19, G08-27), for whom the salary
    account's own row and balance are absent too."""
    if viewer == "cash-full-holder":
        authority = Authority(pay_world.cash.poster, mfa_verified=True, at=pay_world.at)
        assert authority.has("cash.full")
    else:
        authority = Authority(
            make_person("syn-finance-reporter", ["report.finance", "audit.read"], pay_world.at),
            mfa_verified=True,
            at=pay_world.at,
        )
        assert not authority.has("cash.full")
    day = pay_world.at.date()
    summary = reports.money_summary(authority, day.replace(day=1), day)
    shown_summary = without_identifiers(str(summary))
    assert "32468" not in shown_summary and "12345" not in shown_summary
    rows = reports.control_reconciliation(authority, day)
    assert all("payroll" not in str(row).lower() for row in rows)
    shown_rows = without_identifiers(str(rows))
    assert "32468" not in shown_rows and "12345" not in shown_rows
    salary = pay_world.salary.account
    if authority.has("cash.full"):
        # The salary account is the cashier's to see: its row is there, with its balance.
        assert salary.name in shown_rows and "87655" in shown_rows
    else:
        assert salary.name not in shown_rows and salary.name not in shown_summary
        assert "87655" not in shown_rows and "87655" not in shown_summary


def test_pay_audit_events_are_restricted_and_carry_no_amount(posted: Posted) -> None:
    events = AuditEvent.objects.filter(action__startswith="people.")
    assert events.exists()
    assert set(events.values_list("classification", flat=True)) == {"restricted"}
    for event in events:
        _no_secret(f"{event.change} {event.reason}".encode())
    kernel = AuditEvent.objects.filter(document__in=_documents(posted))
    assert set(kernel.values_list("classification", flat=True)) == {"restricted"}
    for event in kernel:
        _no_secret(f"{event.change} {event.reason}".encode())
    records = OperationRecord.objects.filter(document__in=_documents(posted))
    assert records.count() == 3 and all(record.result == {} for record in records)


def test_no_job_or_file_is_created(posted: Posted) -> None:
    assert not Job.objects.exists()
    accrual = accruals.originals().get()
    assert accruals.figures(accrual).due == 32_468 - 12_345


def test_single_payments_need_cash_full_in_the_services(pay_world: PayWorld) -> None:
    """Gate G08-08: the gate on single payments sits in the services, not only in the views."""
    pay_world.fund(100_000)
    accrual = accrue(pay_world, 30_000)
    pay(pay_world, accrual, 10_000)
    reader = make_person("syn-reader-no-cash", ["payroll.read"], pay_world.at)
    authority = Authority(reader, mfa_verified=True, at=pay_world.at)
    with pytest.raises(ClinicError) as refused:
        payments.payment_history(authority, accrual)
    assert refused.value.code is ErrorCode.FORBIDDEN
    with pytest.raises(ClinicError) as refused:
        payments.recent_lines(authority)
    assert refused.value.code is ErrorCode.FORBIDDEN
    payer = pay_world.authority(pay_world.payer)
    assert len(payments.payment_history(payer, accrual)) == 1
    assert len(payments.recent_lines(payer)) == 1


def test_closes_of_a_salary_account_are_hidden_without_cash_full(pay_world: PayWorld) -> None:
    """Gate G08-16: a close and its review of a salary-paying account carry no journal line on
    it; they are hidden from an auditor with report.finance but without cash.full, as the
    account's other documents are."""
    pay_world.fund(10_000)
    closed = cash.record_cash_close(
        pay_world.cash.ctx(),
        key=uuid.uuid4(),
        cash_account_id=pay_world.salary.pk,
        cutoff_date=pay_world.at.date(),
        counted=lcu(10_000),
        evidence="SYN-SHEET-CLOSE",
    )
    close = CashClose.objects.get(cash_account=pay_world.salary)
    cash.review_cash_close(pay_world.cash.reviewer_ctx(), key=uuid.uuid4(), close_id=close.pk)
    review = CashCloseReview.objects.get(close=close)
    auditor = Authority(
        make_person("syn-close-auditor", ["audit.read", "report.finance"], pay_world.at),
        mfa_verified=True,
        at=pay_world.at,
    )
    for document in (close.document, review.document):
        assert not can_view(auditor, document), document.doc_type
        assert not visible_documents(auditor).filter(pk=document.pk).exists()
    with_full = Authority(
        make_person(
            "syn-close-auditor-full", ["audit.read", "report.finance", "cash.full"], pay_world.at
        ),
        mfa_verified=True,
        at=pay_world.at,
    )
    assert can_view(with_full, close.document) and can_view(with_full, review.document)
    assert closed.document_number


def test_operation_status_after_losing_payroll_access_shows_no_amount(
    pay_world: PayWorld, password: str, frozen_clock: Clock, designated: object
) -> None:
    """Gate G08-19: the probe uses a key the person posted (the actor filter finds it) before
    their payroll grants were revoked. The status says the operation was posted under its
    number, which they already knew; it shows no amount and no longer opens the document."""
    from clinic.identity import services
    from clinic.identity.models import CapabilityGrant
    from clinic.people.testing import draft_accrual

    approver = make_person(
        "syn-leaving-approver", ["payroll.read", "payroll.approve"], pay_world.at
    )
    draft = draft_accrual(pay_world, 31_337)
    key = uuid.uuid4()
    accruals.approve(
        context_for(approver, pay_world.at), key=key, accrual_id=draft.pk, version=draft.version
    )
    owner = Authority(designated, mfa_verified=True, at=pay_world.at)  # type: ignore[arg-type]
    for grant in CapabilityGrant.objects.filter(user=approver, revoked_at__isnull=True):
        services.revoke_grant(owner, grant, reason="SYN left the payroll team")
    client = signed_in(approver, password, frozen_clock)
    screen = client.get(f"/operations/{key}/")
    assert screen.status_code == 200
    _no_secret(screen.content)
    body = client.get(f"/operations/{key}/", HTTP_ACCEPT="application/json").json()
    assert body["state"] == "posted"
    _no_secret(str(body).encode())
    draft.refresh_from_db()
    assert draft.posted_document is not None
    assert client.get(f"/history/{draft.posted_document.pk}/").status_code == 403


def test_refusals_to_a_payroll_holder_state_no_amount(pay_world: PayWorld) -> None:
    """Gate G08-19: beyond the over-due case, the refusals a holder meets on the pay forms
    carry no figure in their message, fields or next action."""
    import re
    from datetime import timedelta

    from clinic.people.testing import approve, draft_accrual

    pay_world.fund(5_000)
    paid = accrue(pay_world, 31_337)
    pay(pay_world, paid, 1_234)
    below = draft_accrual(
        pay_world, 1_000, period=pay_world.november, components=(("reduction", 1_500),)
    )
    reduction = accruals.start_correction(
        pay_world.authority(pay_world.maker), accrual_id=paid.pk, base=lcu(500), reason="SYN fix"
    )

    def payment(minor: int, **options: object) -> object:
        return payments.record_payment(
            pay_world.ctx(pay_world.payer),
            key=uuid.uuid4(),
            employee_id=paid.employee_id,
            cash_account_id=pay_world.salary.pk,
            allocations=[(paid.pk, lcu(minor))],
            **options,  # type: ignore[arg-type]
        )

    calls: list[Callable[[], object]] = [
        lambda: approve(pay_world, below),  # net below zero
        lambda: approve(pay_world, reduction),  # below what was paid
        lambda: payment(99_999),  # over the amount due
        lambda: payment(4_000),  # more than the salary account holds
        lambda: payment(100, posting_date=pay_world.at.date() - timedelta(days=1)),
        lambda: accruals.start_correction(
            pay_world.authority(pay_world.maker),
            accrual_id=paid.pk,
            base=lcu(31_337),
            reason="SYN same",
        ),
    ]
    figure = re.compile(r"\d[\d,]*\.\d{2}|\d{3,}")
    for call in calls:
        with pytest.raises(ClinicError) as refused:
            call()
        error = refused.value
        text = f"{error.message} {error.field_errors} {error.suggested_next_action}"
        # The synthetic account name and code end in a random hex tag that may hold digits.
        for label in (pay_world.salary.account.name, pay_world.salary.account.code):
            text = text.replace(label, "SYN-ACCOUNT")
        assert not figure.search(text), text


def test_a_denied_pay_address_records_the_same_event_whether_or_not_it_exists(
    pay_world: PayWorld, posted: Posted, password: str, frozen_clock: Clock
) -> None:
    """Gate G08-19, decision: the access.denied event keeps the request path (S02's identity
    decorator records it for every refused route). The refusal comes before any lookup, so a
    record id in the path says nothing about whether the record exists, and the event carries
    no amount. Kept, and recorded in the S08 task record."""
    client = _client(
        "syn-denied-probe", ROLE["counter"].capabilities, pay_world, password, frozen_clock
    )
    accrual = accruals.originals().get()
    for target in (accrual.pk, uuid.uuid4()):
        assert client.get(f"/pay/accruals/{target}/").status_code == 403
    events = list(
        IdentityEvent.objects.filter(
            action="access.denied", detail__path__startswith="/pay/accruals/"
        )
    )
    assert len(events) == 2
    assert {event.outcome for event in events} == {"denied"}
    assert len({str(sorted(event.detail)) for event in events}) == 1
    for event in events:
        _no_secret(f"{event.detail} {event.capability}".encode())
