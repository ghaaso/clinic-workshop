"""The narrow journal, obligations and allocations (T10, T13 as far as S02 reaches).

Amounts are minor units of the synthetic LCU/2 currency, written out by hand.
"""

from __future__ import annotations

import uuid

import pytest
from django.test import override_settings

from clinic.finance import ledger
from clinic.finance.ledger import Entry
from clinic.finance.models import Allocation, Journal, JournalLine
from clinic.identity.models import User
from clinic.identity.permissions import Authority
from clinic.operations.models import AuditEvent, DocumentDependency, PostedDocument
from clinic.operations.testing import (
    SYN_MONEY,
    SYN_PAY,
    Apply,
    Created,
    Owe,
    Pay,
    StockWorld,
    lcu,
    post_reference,
)
from clinic.shared.errors import ClinicError, ErrorCode
from clinic.shared.money import Currency, Money

pytestmark = pytest.mark.django_db


def _money(world: StockWorld, entries: list[Entry], **kwargs: object) -> PostedDocument:
    outcome = post_reference(
        world.ctx(),
        uuid.uuid4(),
        doc_type=kwargs.pop("doc_type", SYN_MONEY),  # type: ignore[arg-type]
        capability="invoice.post",
        entries=entries,
        **kwargs,  # type: ignore[arg-type]
    )
    return PostedDocument.objects.get(pk=outcome.document_id)


def test_a_balanced_journal_posts_its_lines_on_the_documents_date(world: StockWorld) -> None:
    document = _money(
        world,
        [
            Entry(world.purchases, debit=lcu(12_550)),
            Entry(world.payable, credit=lcu(10_000)),
            Entry(world.cash, credit=lcu(2_550)),
        ],
    )
    journal = Journal.objects.get(document=document)
    assert (journal.purpose, journal.revision, journal.currency_code) == ("syn", 1, "LCU")
    assert journal.posting_date == document.posting_date
    lines = JournalLine.objects.filter(journal=journal).order_by("line_no")
    assert [(line.account_id, line.debit_minor, line.credit_minor) for line in lines] == [
        (world.purchases.pk, 12_550, 0),
        (world.payable.pk, 0, 10_000),
        (world.cash.pk, 0, 2_550),
    ]


@pytest.mark.parametrize(
    "entries",
    [
        pytest.param(lambda w: [Entry(w.cash, debit=lcu(100))], id="one-line"),
        pytest.param(
            lambda w: [Entry(w.cash, debit=lcu(100)), Entry(w.payable, credit=lcu(99))],
            id="unbalanced",
        ),
        pytest.param(
            lambda w: [
                Entry(w.cash, debit=lcu(100), credit=lcu(100)),
                Entry(w.payable, credit=lcu(100)),
            ],
            id="both-sides",
        ),
        pytest.param(
            lambda w: [Entry(w.cash, debit=lcu(0)), Entry(w.payable, credit=lcu(0))], id="zero"
        ),
    ],
)
def test_a_malformed_journal_is_refused_and_nothing_posts(
    world: StockWorld, entries: object
) -> None:
    with pytest.raises(ClinicError) as raised:
        _money(world, entries(world))  # type: ignore[operator]
    assert raised.value.code is ErrorCode.INVALID_VALUE
    assert not PostedDocument.objects.exists()


def test_an_amount_in_another_currency_is_refused_without_conversion(world: StockWorld) -> None:
    foreign = Money(100, Currency("PKR", 2))
    with pytest.raises(ClinicError) as raised:
        _money(world, [Entry(world.cash, debit=foreign), Entry(world.payable, credit=foreign)])
    assert raised.value.code is ErrorCode.CURRENCY_MISMATCH
    assert not Journal.objects.exists()


def test_a_ledger_whose_stored_currency_differs_from_the_settings_refuses_every_posting(
    world: StockWorld,
) -> None:
    with (
        override_settings(CLINIC_CURRENCY=Currency("PKR", 2)),
        pytest.raises(ClinicError) as raised,
    ):
        _money(world, [Entry(world.cash, debit=lcu(5)), Entry(world.payable, credit=lcu(5))])
    assert raised.value.code is ErrorCode.CURRENCY_MISMATCH
    assert "nothing was posted" in raised.value.message


def test_restricted_accounts_and_obligations_need_a_restricted_document(
    world: StockWorld,
) -> None:
    authority = Authority(world.poster, mfa_verified=True, at=world.ctx().at)
    wages = ledger.create_account(
        authority, code="SYN-WAGES", name="SYN Wages", category="payroll_expense", restricted=True
    )
    with pytest.raises(ClinicError, match="restricted document"):
        _money(world, [Entry(wages, debit=lcu(5)), Entry(world.cash, credit=lcu(5))])
    document = _money(
        world, [Entry(wages, debit=lcu(5)), Entry(world.cash, credit=lcu(5))], doc_type=SYN_PAY
    )
    assert document.classification == "restricted"


def test_creating_an_account_needs_clinic_configure_and_is_audited(world: StockWorld) -> None:
    clerk = User.objects.create_user("syn-clerk", "SYN Clerk", "SYN-password-x1")
    at = world.ctx().at
    with pytest.raises(ClinicError) as raised:
        ledger.create_account(
            Authority(clerk, mfa_verified=True, at=at), code="X", name="X", category="cash"
        )
    assert raised.value.code is ErrorCode.FORBIDDEN
    authority = Authority(world.poster, mfa_verified=True, at=at)
    with pytest.raises(ClinicError, match="already used"):
        ledger.create_account(authority, code=world.cash.code, name="Again", category="cash")
    with pytest.raises(ClinicError, match="categories"):
        ledger.create_account(authority, code="SYN-NEW", name="New", category="bank_fee")
    assert AuditEvent.objects.filter(action="finance.account.create").count() == 3


def _invoice_and_payment(world: StockWorld, supplier: uuid.UUID) -> Created:
    created = Created()
    post_reference(
        world.ctx(),
        uuid.uuid4(),
        doc_type=SYN_MONEY,
        capability="invoice.post",
        owe=[Owe(supplier, lcu(5_000)), Owe(supplier, lcu(1_000))],
        pay=[Pay(supplier, lcu(4_000))],
        created=created,
    )
    return created


def test_allocations_never_exceed_what_is_due_or_what_is_unallocated(world: StockWorld) -> None:
    supplier = uuid.uuid4()
    created = _invoice_and_payment(world, supplier)
    big, small = created.obligations
    payment = created.settlements[0]
    post_reference(
        world.ctx(),
        uuid.uuid4(),
        doc_type=SYN_MONEY,
        capability="invoice.post",
        apply=[Apply(payment, [(big, lcu(3_000)), (small, lcu(1_000))])],
    )
    assert (ledger.allocated_to(big), ledger.allocated_to(small)) == (3_000, 1_000)
    assert ledger.allocated_from(payment) == 4_000
    for target, amount in ((small, 1), (big, 1)):
        with pytest.raises(ClinicError) as raised:
            post_reference(
                world.ctx(),
                uuid.uuid4(),
                doc_type=SYN_MONEY,
                capability="invoice.post",
                apply=[Apply(payment, [(target, lcu(amount))])],
            )
        assert raised.value.code is ErrorCode.ALLOCATION_EXCEEDS_DUE
    assert Allocation.objects.count() == 2


def test_an_allocation_joins_only_one_counterpartys_documents(world: StockWorld) -> None:
    created = _invoice_and_payment(world, uuid.uuid4())
    other = _invoice_and_payment(world, uuid.uuid4())
    with pytest.raises(ClinicError, match="same counterparty"):
        post_reference(
            world.ctx(),
            uuid.uuid4(),
            doc_type=SYN_MONEY,
            capability="invoice.post",
            apply=[Apply(created.settlements[0], [(other.obligations[0], lcu(10))])],
        )
    assert not Allocation.objects.exists()


def test_an_allocating_document_depends_on_the_obligation_and_the_settlement(
    world: StockWorld,
) -> None:
    supplier = uuid.uuid4()
    invoice = _invoice_and_payment(world, supplier)
    payment = Created()
    post_reference(
        world.ctx(),
        uuid.uuid4(),
        doc_type=SYN_MONEY,
        capability="invoice.post",
        pay=[Pay(supplier, lcu(500))],
        created=payment,
    )
    outcome = post_reference(
        world.ctx(),
        uuid.uuid4(),
        doc_type=SYN_MONEY,
        capability="invoice.post",
        apply=[Apply(payment.settlements[0], [(invoice.obligations[1], lcu(500))])],
    )
    edges = DocumentDependency.objects.filter(dependent_id=outcome.document_id)
    assert sorted(edges.values_list("kind", "depends_on_id")) == sorted(
        [
            ("allocates_from", payment.settlements[0].document_id),
            ("allocates_to", invoice.obligations[1].document_id),
        ]
    )
