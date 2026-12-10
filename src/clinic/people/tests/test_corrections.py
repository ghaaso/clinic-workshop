"""S08 corrections (T11): a correction is a later version linked to the original that posts only
its difference; a reduction below what is already paid is refused (no automatic employee debt,
D08-12); an accrual or a version with dependent postings is not reversed silently.

Expected values are written out by hand and read back from the journal lines (``balance``).
"""

from __future__ import annotations

import uuid
from datetime import timedelta

import pytest
from django.db import IntegrityError, transaction

from clinic.finance.models import Settlement
from clinic.finance.testing import make_person
from clinic.operations.models import PostedDocument
from clinic.operations.reversal import reverse_document
from clinic.operations.testing import context_for, lcu, without_identifiers
from clinic.people import accruals
from clinic.people.models import PayAccrual
from clinic.people.testing import PayWorld, accrue, approve, balance, correct, pay
from clinic.shared.errors import ClinicError, ErrorCode

pytestmark = pytest.mark.django_db


def _refused(call: object) -> ClinicError:
    with pytest.raises(ClinicError) as refused:
        call()  # type: ignore[operator]
    return refused.value


def _reviewer(world: PayWorld, name: str) -> object:
    return make_person(
        name,
        ["payroll.read", "payroll.approve", "payroll.pay", "cash.full", "audit.read"],
        world.at,
    )


def _reverse(world: PayWorld, document: PostedDocument | None, name: str) -> None:
    assert document is not None
    reverse_document(
        context_for(_reviewer(world, name), world.at),  # type: ignore[arg-type]
        key=uuid.uuid4(),
        document_id=document.pk,
        reason="SYN posted in error",
    )


def test_an_increase_posts_only_the_difference(pay_world: PayWorld) -> None:
    original = accrue(pay_world, 30_000)
    version = correct(pay_world, original, 32_000)
    assert (version.version_no, version.corrects_id, version.previous_id) == (
        2,
        original.pk,
        original.pk,
    )
    assert (version.net_minor, version.delta_minor) == (32_000, 2_000)
    assert version.posted_document is not None
    assert version.posted_document.number.startswith("PCO-")
    assert version.posted_document.classification == "restricted"
    assert balance("payroll_expense") == 32_000  # never 62,000
    assert balance("payroll_payable") == -32_000
    figures = accruals.figures(original)
    assert (figures.approved, figures.due) == (32_000, 32_000)


def test_a_reduction_of_an_unpaid_accrual_returns_expense_and_payable(pay_world: PayWorld) -> None:
    original = accrue(pay_world, 30_000)
    version = correct(pay_world, original, 25_000)
    assert version.delta_minor == -5_000 and version.reduction_id is not None
    settlement = Settlement.objects.get(pk=version.reduction_id)
    assert (settlement.kind, settlement.restricted, settlement.amount_minor) == (
        "pay_reduction",
        True,
        5_000,
    )
    assert balance("payroll_expense") == 25_000 and balance("payroll_payable") == -25_000
    figures = accruals.figures(original)
    assert (figures.approved, figures.paid, figures.reduced, figures.due) == (
        25_000,
        0,
        5_000,
        25_000,
    )


def test_t11_correction_with_an_allocated_payment_is_controlled(pay_world: PayWorld) -> None:
    """Accrue 300, pay 200: a reduction to 250 leaves 50 due; a reduction to 150 is refused
    (it would make the employee owe 50); no deduction or employee debt is ever created."""
    pay_world.fund(100_000)
    original = accrue(pay_world, 30_000)
    pay(pay_world, original, 20_000)
    error = _refused(lambda: correct(pay_world, original, 15_000))
    assert error.code is ErrorCode.INVALID_VALUE
    for figure in ("150", "200", "300", "50.00"):
        assert figure not in without_identifiers(error.message)
    assert balance("payroll_expense") == 30_000 and balance("payroll_payable") == -10_000
    PayAccrual.objects.filter(corrects=original, status="draft").get()  # the draft stays a draft
    abandon_drafts(pay_world, original)
    correct(pay_world, original, 25_000)
    figures = accruals.figures(original)
    assert (figures.approved, figures.paid, figures.due) == (25_000, 20_000, 5_000)
    assert balance("payroll_expense") == 25_000 and balance("payroll_payable") == -5_000
    # Exactly down to what was paid is allowed: nothing due, nothing owed back.
    correct(pay_world, original, 20_000)
    figures = accruals.figures(original)
    assert (figures.approved, figures.due, figures.state) == (20_000, 0, "paid")
    assert balance("payroll_payable") == 0


def abandon_drafts(world: PayWorld, original: PayAccrual) -> None:
    for draft in PayAccrual.objects.filter(corrects=original, status="draft"):
        accruals.abandon(world.authority(world.maker), draft.pk, draft.version, reason="SYN redo")


def test_a_correction_prepared_from_an_older_version_is_refused(pay_world: PayWorld) -> None:
    original = accrue(pay_world, 30_000)
    stale = accruals.start_correction(
        pay_world.authority(pay_world.maker),
        accrual_id=original.pk,
        base=lcu(31_000),
        reason="SYN agreed raise",
    )
    # A second correction while one is being prepared is refused at the start.
    assert (
        _refused(
            lambda: accruals.start_correction(
                pay_world.authority(pay_world.maker),
                accrual_id=original.pk,
                base=lcu(33_000),
                reason="SYN other",
            )
        ).code
        is ErrorCode.INVALID_VALUE
    )
    approve(pay_world, stale)
    stale.refresh_from_db()
    assert stale.status == "posted"
    assert accruals.figures(original).approved == 31_000
    # A draft prepared from version 2 is refused once version 2 no longer stands.
    later = accruals.start_correction(
        pay_world.authority(pay_world.maker),
        accrual_id=original.pk,
        base=lcu(35_000),
        reason="SYN agreed raise",
    )
    assert later.previous_id == stale.pk
    _reverse(pay_world, stale.posted_document, "syn-rev-stale")
    assert _refused(lambda: approve(pay_world, later)).code is ErrorCode.VERSION_CONFLICT
    assert balance("payroll_expense") == 30_000


def test_a_zero_difference_is_not_posted(pay_world: PayWorld) -> None:
    original = accrue(pay_world, 30_000)
    error = _refused(lambda: correct(pay_world, original, 30_000))
    assert error.code is ErrorCode.INVALID_VALUE


def test_a_correction_keeps_the_components_and_the_maker_rules(pay_world: PayWorld) -> None:
    original = accrue(pay_world, 28_000, components=(("addition", 2_000),))
    draft = accruals.start_correction(
        pay_world.authority(pay_world.maker),
        accrual_id=original.pk,
        base=lcu(29_000),
        reason="SYN agreed raise",
    )
    assert [(c.kind, c.amount_minor) for c in draft.components.all()] == [("addition", 2_000)]
    # The maker cannot approve the correction either.
    assert (
        _refused(
            lambda: accruals.approve(
                pay_world.ctx(pay_world.maker),
                key=uuid.uuid4(),
                accrual_id=draft.pk,
                version=draft.version,
            )
        ).code
        is ErrorCode.FORBIDDEN
    )
    approve(pay_world, draft)
    assert accruals.figures(original).approved == 31_000
    assert balance("payroll_expense") == 31_000


def test_the_original_is_not_reversed_while_a_correction_stands(pay_world: PayWorld) -> None:
    original = accrue(pay_world, 30_000)
    correct(pay_world, original, 32_000)
    with pytest.raises(ClinicError) as refused:
        _reverse(pay_world, original.posted_document, "syn-rev-a")
    assert refused.value.code is ErrorCode.DEPENDENT_POSTINGS
    assert balance("payroll_expense") == 32_000


def test_reversing_the_latest_correction_restores_the_previous_version(pay_world: PayWorld) -> None:
    original = accrue(pay_world, 30_000)
    reduced = correct(pay_world, original, 25_000)
    _reverse(pay_world, reduced.posted_document, "syn-rev-b")
    figures = accruals.figures(original)
    assert (figures.approved, figures.reduced, figures.due) == (30_000, 0, 30_000)
    assert balance("payroll_expense") == 30_000 and balance("payroll_payable") == -30_000
    # A later correction takes the next number; the reversed version keeps its own.
    again = correct(pay_world, original, 31_000)
    assert again.version_no == 3 and again.previous_id == original.pk
    assert balance("payroll_expense") == 31_000


def test_an_increase_with_payment_allocated_to_it_is_not_reversed(pay_world: PayWorld) -> None:
    pay_world.fund(100_000)
    original = accrue(pay_world, 30_000)
    increase = correct(pay_world, original, 32_000)
    pay(pay_world, original, 32_000)  # oldest first: 300 to v1, 20 to v2
    with pytest.raises(ClinicError) as refused:
        _reverse(pay_world, increase.posted_document, "syn-rev-c")
    assert refused.value.code is ErrorCode.DEPENDENT_POSTINGS
    assert accruals.figures(original).due == 0


def test_a_fully_reversed_accrual_reads_as_reversed(pay_world: PayWorld) -> None:
    original = accrue(pay_world, 30_000)
    _reverse(pay_world, original.posted_document, "syn-rev-d")
    figures = accruals.figures(original)
    assert (figures.approved, figures.due, figures.state) == (0, 0, "reversed")
    error = _refused(
        lambda: accruals.start_correction(
            pay_world.authority(pay_world.maker),
            accrual_id=original.pk,
            base=lcu(1_000),
            reason="SYN",
        )
    )
    assert error.code is ErrorCode.INVALID_VALUE


def test_the_database_refuses_a_correction_whose_figures_do_not_match(pay_world: PayWorld) -> None:
    """Whatever the service does, a posted correction's difference is its net less the net it
    replaces, and an increase owes exactly that difference."""
    original = accrue(pay_world, 30_000)
    draft = accruals.start_correction(
        pay_world.authority(pay_world.maker),
        accrual_id=original.pk,
        base=lcu(32_000),
        reason="SYN agreed raise",
    )
    document = PostedDocument.objects.create(
        number="PCO-T00001",
        doc_type="people.pay_correction",
        classification="restricted",
        source_kind="people.pay_correction",
        source_id=draft.pk,
        occurred_at=pay_world.at,
        posting_date=pay_world.at.date(),
        posted_at=pay_world.at,
        created_by=pay_world.maker,
        posted_by=pay_world.approver,
        policy_version="x",
        operation_key=uuid.uuid4(),
    )
    for delta in (32_000, 2_000):  # the full net again, then the right difference without debt
        with pytest.raises(IntegrityError, match="difference"), transaction.atomic():
            PayAccrual.objects.filter(pk=draft.pk).update(
                status="posted",
                posted_document=document,
                net_minor=32_000,
                delta_minor=delta,
                policy_version="x",
            )


def test_the_database_refuses_a_correction_on_a_reversed_version(pay_world: PayWorld) -> None:
    """Migration 0008 (review round 1, finding 1): whatever the service does, a posted
    correction replaces the latest standing version of its chain."""
    original = accrue(pay_world, 30_000)
    v2 = correct(pay_world, original, 35_000)
    draft = accruals.start_correction(
        pay_world.authority(pay_world.maker),
        accrual_id=original.pk,
        base=lcu(45_000),
        reason="SYN agreed raise",
    )
    _reverse(pay_world, v2.posted_document, "syn-rev-v2")
    document = PostedDocument.objects.create(
        number="PCO-T00002",
        doc_type="people.pay_correction",
        classification="restricted",
        source_kind="people.pay_correction",
        source_id=draft.pk,
        occurred_at=pay_world.at,
        posting_date=pay_world.at.date(),
        posted_at=pay_world.at,
        created_by=pay_world.maker,
        posted_by=pay_world.approver,
        policy_version="x",
        operation_key=uuid.uuid4(),
    )
    with pytest.raises(IntegrityError, match="latest standing version"), transaction.atomic():
        PayAccrual.objects.filter(pk=draft.pk).update(
            status="posted",
            posted_document=document,
            net_minor=45_000,
            delta_minor=10_000,
            policy_version="x",
        )
    assert _refused(lambda: approve(pay_world, draft)).code is ErrorCode.VERSION_CONFLICT


def test_a_correction_is_never_posted_before_the_version_it_replaces(pay_world: PayWorld) -> None:
    """Gate G08-09: a reduction dated before its accrual would give the earlier day negative
    payroll expense."""
    original = accrue(pay_world, 30_000)
    draft = accruals.start_correction(
        pay_world.authority(pay_world.maker),
        accrual_id=original.pk,
        base=lcu(20_000),
        reason="SYN agreed fix",
    )
    error = _refused(
        lambda: accruals.approve(
            pay_world.ctx(pay_world.approver),
            key=uuid.uuid4(),
            accrual_id=draft.pk,
            version=draft.version,
            posting_date=pay_world.at.date() - timedelta(days=1),
        )
    )
    assert error.code is ErrorCode.INVALID_VALUE and "posting_date" in error.field_errors
    assert balance("payroll_expense") == 30_000


def test_the_dependency_foreign_keys_are_checked_at_commit() -> None:
    """Gate G08-22: the race reasoning (D08-19) assumes the dependency row's foreign keys are
    deferred, so ``depends_on`` takes no lock on the version it names while the command runs."""
    from django.db import connection

    from clinic.operations.models import DocumentDependency

    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT condeferrable, condeferred FROM pg_constraint "
            "WHERE conrelid = %s::regclass AND contype = 'f'",
            [DocumentDependency._meta.db_table],
        )
        rows = cursor.fetchall()
    assert rows and all(row == (True, True) for row in rows), rows
