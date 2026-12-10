"""S08 pay accruals (T11, accrual side): drafts with components, approval that posts payroll
expense against payroll payable as a restricted document, unique source and period, maker and
approver separation, net never below zero, closed periods.

Expected values are written out by hand and checked against the posted journal lines
(``balance``), never against the services' own figures alone.
"""

from __future__ import annotations

import uuid
from datetime import date

import pytest
from django.db import IntegrityError, transaction

from clinic.finance.models import JournalLine
from clinic.finance.testing import make_person
from clinic.identity.permissions import Authority
from clinic.operations import periods
from clinic.operations.models import AuditEvent, OperationRecord, PostedDocument
from clinic.operations.reversal import reverse_document
from clinic.operations.testing import context_for, lcu, without_identifiers
from clinic.people import accruals, staff
from clinic.people.models import PayAccrual, PayComponent
from clinic.people.testing import PayWorld, accrue, approve, balance, draft_accrual
from clinic.shared.errors import ClinicError, ErrorCode

pytestmark = pytest.mark.django_db


def _code(call: object) -> ErrorCode:
    with pytest.raises(ClinicError) as refused:
        call()  # type: ignore[operator]
    return refused.value.code


def test_an_approved_accrual_posts_its_net_as_restricted_payroll_expense_and_payable(
    pay_world: PayWorld,
) -> None:
    accrual = accrue(pay_world, 28_000, components=(("addition", 3_000), ("reduction", 1_000)))
    # 280.00 + 30.00 - 10.00 = 300.00
    assert accrual.status == "posted" and accrual.net_minor == 30_000
    assert accrual.delta_minor == 30_000
    assert accrual.policy_version == accruals.POLICY_VERSION
    assert balance("payroll_expense") == 30_000
    assert balance("payroll_payable") == -30_000
    assert balance("payroll_payable", pay_world.employee.pk) == -30_000
    document = accrual.posted_document
    assert document is not None
    assert document.classification == "restricted" and document.number.startswith("PAC-")
    assert (document.created_by, document.posted_by) == (pay_world.maker, pay_world.approver)
    obligation = accrual.obligation
    assert obligation is not None
    assert (obligation.kind, obligation.amount_minor, obligation.restricted) == (
        "pay_accrual",
        30_000,
        True,
    )
    assert (obligation.counterparty_kind, obligation.counterparty_id) == (
        "employee",
        pay_world.employee.pk,
    )
    lines = JournalLine.objects.filter(journal__document=document)
    assert {line.account.restricted for line in lines} == {True}
    figures = accruals.figures(accrual)
    assert (figures.approved, figures.paid, figures.due, figures.state) == (
        30_000,
        0,
        30_000,
        "unpaid",
    )


def test_the_kernel_keeps_no_restricted_result_and_the_audit_carries_no_amount(
    pay_world: PayWorld,
) -> None:
    accrual = accrue(pay_world, 30_000)
    record = OperationRecord.objects.get(document=accrual.posted_document)
    assert record.restricted and record.result == {}
    for event in AuditEvent.objects.filter(document=accrual.posted_document):
        assert event.classification == "restricted"
        assert "30000" not in without_identifiers(str(event.change))
        assert "300" not in without_identifiers(event.reason)


def test_a_duplicate_source_or_a_second_accrual_for_the_period_is_refused(
    pay_world: PayWorld,
) -> None:
    accrue(pay_world, 30_000, source="SYN-PAYSHEET-OCT-A")
    authority = pay_world.authority(pay_world.maker)
    # Same source in another period: duplicate origin (T11).
    assert (
        _code(
            lambda: accruals.start_accrual(
                authority,
                period_id=pay_world.november.pk,
                base=lcu(30_000),
                source_reference="syn-paysheet-oct-a",
            )
        )
        is ErrorCode.INVALID_VALUE
    )
    # Same employee, period and type with a new source.
    assert (
        _code(
            lambda: accruals.start_accrual(
                authority,
                period_id=pay_world.october.pk,
                base=lcu(30_000),
                source_reference="SYN-PAYSHEET-OCT-B",
            )
        )
        is ErrorCode.INVALID_VALUE
    )
    # The database refuses both whatever the service does.
    for period, source in ((pay_world.november, "syn-paysheet-oct-a"), (pay_world.october, "x")):
        with pytest.raises(IntegrityError, match="one standing pay accrual"), transaction.atomic():
            PayAccrual.objects.create(
                employee=pay_world.employee,
                period=period,
                base_minor=1,
                currency_code="LCU",
                source_reference=source,
                source_key=source,
                created_by=pay_world.maker,
                created_at=pay_world.at,
                updated_at=pay_world.at,
            )


def test_an_abandoned_draft_frees_its_source_and_period(pay_world: PayWorld) -> None:
    draft = draft_accrual(pay_world, 30_000, source="SYN-PAYSHEET-AB")
    accruals.abandon(
        pay_world.authority(pay_world.maker), draft.pk, draft.version, reason="SYN wrong sheet"
    )
    again = accrue(pay_world, 30_000, source="SYN-PAYSHEET-AB")
    assert again.status == "posted"


def test_the_maker_never_approves_and_only_the_maker_edits_the_draft(pay_world: PayWorld) -> None:
    draft = draft_accrual(pay_world, 30_000)
    both = make_person(
        "syn-pay-both", ["payroll.read", "payroll.write", "payroll.approve"], pay_world.at
    )
    own = accruals.start_accrual(
        Authority(both, mfa_verified=True, at=pay_world.at),
        period_id=pay_world.november.pk,
        base=lcu(10_000),
        source_reference="SYN-PAYSHEET-NOV",
    )
    assert (
        _code(
            lambda: accruals.approve(
                context_for(both, pay_world.at), key=uuid.uuid4(), accrual_id=own.pk, version=1
            )
        )
        is ErrorCode.FORBIDDEN
    )
    assert own.status == "draft"
    # Someone else's draft cannot be edited, so an approver cannot change what they approve.
    assert (
        _code(
            lambda: accruals.add_component(
                Authority(both, mfa_verified=True, at=pay_world.at),
                draft.pk,
                draft.version,
                kind="addition",
                amount=lcu(100),
                label="SYN extra",
                reason="SYN reason",
            )
        )
        is ErrorCode.FORBIDDEN
    )
    approve(pay_world, draft)


def test_the_database_refuses_an_approval_by_the_maker(pay_world: PayWorld) -> None:
    """The guard holds even if a code path skipped the service check: the posted document's
    poster must differ from the draft's creator."""
    draft = draft_accrual(pay_world, 30_000)
    document = PostedDocument.objects.create(
        number="PAC-T00001",
        doc_type="people.pay_accrual",
        classification="restricted",
        source_kind="people.pay_accrual",
        source_id=draft.pk,
        occurred_at=pay_world.at,
        posting_date=pay_world.at.date(),
        posted_at=pay_world.at,
        created_by=pay_world.maker,
        posted_by=pay_world.maker,
        policy_version="x",
        operation_key=uuid.uuid4(),
    )
    with pytest.raises(IntegrityError, match="other than its maker"), transaction.atomic():
        PayAccrual.objects.filter(pk=draft.pk).update(
            status="posted",
            posted_document=document,
            net_minor=30_000,
            delta_minor=30_000,
            policy_version="x",
        )


def test_nobody_prepares_or_approves_their_own_pay_record(pay_world: PayWorld) -> None:
    linked = staff.create_employee(
        pay_world.authority(),
        staff_code="SYN-EMP-SELF",
        label="SYN Staff Self",
        person_id=pay_world.approver.pk,
    )
    period = staff.add_period(
        pay_world.authority(),
        employee_id=linked.pk,
        start=date(2026, 10, 1),
        end=date(2026, 10, 31),
    )
    draft = draft_accrual(pay_world, 10_000, period=period)
    assert _code(lambda: approve(pay_world, draft)) is ErrorCode.FORBIDDEN
    maker_record = staff.create_employee(
        pay_world.authority(),
        staff_code="SYN-EMP-MAKER",
        label="SYN Staff Maker",
        person_id=pay_world.maker.pk,
    )
    maker_period = staff.add_period(
        pay_world.authority(),
        employee_id=maker_record.pk,
        start=date(2026, 10, 1),
        end=date(2026, 10, 31),
    )
    assert _code(lambda: draft_accrual(pay_world, 10_000, period=maker_period)) is (
        ErrorCode.FORBIDDEN
    )


def test_the_net_never_goes_below_zero_and_a_zero_net_accrues_nothing(
    pay_world: PayWorld,
) -> None:
    below = draft_accrual(pay_world, 1_000, components=(("reduction", 1_500),))
    assert _code(lambda: approve(pay_world, below)) is ErrorCode.INVALID_VALUE
    accruals.abandon(pay_world.authority(), below.pk, below.version, reason="SYN redo")
    zero = draft_accrual(pay_world, 1_000, components=(("reduction", 1_000),))
    assert _code(lambda: approve(pay_world, zero)) is ErrorCode.INVALID_VALUE
    assert balance("payroll_expense") == 0


def test_components_need_a_reason_and_freeze_once_approved(pay_world: PayWorld) -> None:
    authority = pay_world.authority(pay_world.maker)
    draft = draft_accrual(pay_world, 30_000)
    assert (
        _code(
            lambda: accruals.add_component(
                authority,
                draft.pk,
                draft.version,
                kind="addition",
                amount=lcu(100),
                label="SYN line",
                reason="  ",
            )
        )
        is ErrorCode.INVALID_VALUE
    )
    assert (
        _code(
            lambda: accruals.add_component(
                authority,
                draft.pk,
                draft.version,
                kind="deduction",
                amount=lcu(100),
                label="SYN line",
                reason="SYN reason",
            )
        )
        is ErrorCode.INVALID_VALUE
    )
    accruals.add_component(
        authority,
        draft.pk,
        draft.version,
        kind="addition",
        amount=lcu(500),
        label="SYN line",
        reason="SYN reason",
    )
    draft.refresh_from_db()
    accruals.remove_component(authority, draft.pk, draft.version, line_no=1)
    draft.refresh_from_db()
    accruals.add_component(
        authority,
        draft.pk,
        draft.version,
        kind="addition",
        amount=lcu(700),
        label="SYN line",
        reason="SYN reason",
    )
    approve(pay_world, draft)
    draft.refresh_from_db()
    assert draft.net_minor == 30_700
    with (
        pytest.raises(IntegrityError, match="only while their accrual is a draft"),
        transaction.atomic(),
    ):
        PayComponent.objects.create(
            accrual=draft, line_no=9, kind="addition", label="SYN late", amount_minor=1, reason="x"
        )
    with (
        pytest.raises(IntegrityError, match="only while their accrual is a draft"),
        transaction.atomic(),
    ):
        PayComponent.objects.filter(accrual=draft).delete()
    with pytest.raises(IntegrityError, match="does not change"), transaction.atomic():
        PayAccrual.objects.filter(pk=draft.pk).update(base_minor=1)


def test_an_approval_refuses_a_draft_that_changed_since_it_was_seen(pay_world: PayWorld) -> None:
    draft = draft_accrual(pay_world, 30_000)
    seen = draft.version
    accruals.add_component(
        pay_world.authority(pay_world.maker),
        draft.pk,
        seen,
        kind="addition",
        amount=lcu(9_000),
        label="SYN line",
        reason="SYN reason",
    )
    refused = _code(
        lambda: accruals.approve(
            pay_world.ctx(pay_world.approver), key=uuid.uuid4(), accrual_id=draft.pk, version=seen
        )
    )
    assert refused is ErrorCode.VERSION_CONFLICT


def test_the_same_key_replays_and_a_second_approval_finds_it_posted(pay_world: PayWorld) -> None:
    draft = draft_accrual(pay_world, 30_000)
    key = uuid.uuid4()
    first = approve(pay_world, draft, key=key)
    assert accruals.approve(
        pay_world.ctx(pay_world.approver), key=key, accrual_id=draft.pk, version=draft.version
    ).replayed
    assert _code(lambda: approve(pay_world, draft)) is ErrorCode.VERSION_CONFLICT
    assert first.document_number.startswith("PAC-")
    assert balance("payroll_expense") == 30_000


def test_a_closed_period_refuses_the_approval(pay_world: PayWorld) -> None:
    closer = make_person("syn-closer", ["cash.close"], pay_world.at)
    periods.close_period(
        Authority(closer, mfa_verified=True, at=pay_world.at),
        through=date(2026, 11, 2),
        reason="SYN month end",
    )
    draft = draft_accrual(pay_world, 30_000)
    refused = _code(
        lambda: accruals.approve(
            pay_world.ctx(pay_world.approver),
            key=uuid.uuid4(),
            accrual_id=draft.pk,
            version=draft.version,
            posting_date=date(2026, 11, 1),
        )
    )
    assert refused is ErrorCode.PERIOD_CLOSED
    assert balance("payroll_expense") == 0


def test_a_period_that_has_not_started_is_not_accrued(pay_world: PayWorld) -> None:
    december = staff.add_period(
        pay_world.authority(),
        employee_id=pay_world.employee.pk,
        start=date(2026, 12, 1),
        end=date(2026, 12, 31),
    )
    draft = draft_accrual(pay_world, 30_000, period=december)
    assert _code(lambda: approve(pay_world, draft)) is ErrorCode.INVALID_VALUE


@pytest.mark.parametrize(
    "capabilities",
    [
        ["payroll.approve"],
        ["payroll.read", "payroll.write"],
        ["payroll.read", "cash.full", "audit.read", "report.finance", "user.manage"],
    ],
)
def test_approval_needs_payroll_approve_and_read(
    pay_world: PayWorld, capabilities: list[str]
) -> None:
    draft = draft_accrual(pay_world, 30_000)
    person = make_person(f"syn-try-{len(capabilities)}", capabilities, pay_world.at)
    refused = _code(
        lambda: accruals.approve(
            context_for(person, pay_world.at),
            key=uuid.uuid4(),
            accrual_id=draft.pk,
            version=draft.version,
        )
    )
    assert refused is ErrorCode.FORBIDDEN
    denied = AuditEvent.objects.filter(action=accruals.APPROVE_OPERATION, outcome="denied")
    assert denied.count() == 1 and denied.get().classification == "restricted"


def test_an_unpaid_accrual_reverses_to_nothing_through_the_generic_reversal(
    pay_world: PayWorld,
) -> None:
    accrual = accrue(pay_world, 30_000)
    reviewer = make_person(
        "syn-pay-reviewer", ["payroll.read", "payroll.approve", "audit.read"], pay_world.at
    )
    assert accrual.posted_document is not None
    reverse_document(
        context_for(reviewer, pay_world.at),
        key=uuid.uuid4(),
        document_id=accrual.posted_document.pk,
        reason="SYN accrued for the wrong person",
    )
    assert balance("payroll_expense") == 0 and balance("payroll_payable") == 0
    figures = accruals.figures(accrual)
    assert (figures.approved, figures.due, figures.state) == (0, 0, "reversed")
    # A fully reversed accrual frees its source and period (D08-07, gate G08-01): it is redone
    # as a new accrual, not corrected.
    with pytest.raises(ClinicError):
        accruals.start_correction(
            pay_world.authority(pay_world.maker),
            accrual_id=accrual.pk,
            base=lcu(31_000),
            reason="SYN redo",
        )
    redo = accrue(pay_world, 31_000, source=accrual.source_reference)
    assert redo.period_id == accrual.period_id and redo.pk != accrual.pk
    assert balance("payroll_expense") == 31_000
    assert accruals.figures(redo).approved == 31_000


def test_the_payroll_accounts_must_be_configured_once_and_restricted(pay_world: PayWorld) -> None:
    made = accruals.configure_payroll_accounts(pay_world.cash.ctx().authority)
    assert {a.category for a in made.values()} == {"payroll_expense", "payroll_payable"}
    assert all(a.restricted for a in made.values())
    nobody = make_person("syn-no-config", ["payroll.read"], pay_world.at)
    with pytest.raises(ClinicError):
        accruals.configure_payroll_accounts(Authority(nobody, mfa_verified=True, at=pay_world.at))
