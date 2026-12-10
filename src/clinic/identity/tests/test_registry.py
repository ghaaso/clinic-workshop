"""The capability registry, its seeded table and the contract's capability list."""

import pytest

from clinic.identity import capabilities as registry
from clinic.identity.models import Capability

pytestmark = pytest.mark.django_db

# Capability names transcribed by hand from the contracts' capability table (and the notebook
# amendment), independent of the registry code.
CONTRACT_NAMES = {
    "catalogue.read", "stock.read", "issue.create", "issue.post", "receipt.create",
    "receipt.post", "purchase.request", "purchase.approve", "count.capture", "stock.adjust",
    "stock.reverse", "case.close", "supplier.read", "invoice.post", "credit.post",
    "money.pay", "expense.post", "money.receive", "cash.full", "cash.close",
    "payroll.read", "payroll.write", "payroll.approve", "payroll.pay", "report.stock",
    "report.finance", "data.export", "user.manage", "audit.read",
    "reconciliation.review", "reference.record", "case.notify", "receipt.verify",
    "order.line.update",
}  # fmt: skip


def test_every_contract_capability_is_registered() -> None:
    assert CONTRACT_NAMES <= set(registry.CAPABILITIES)


def test_the_s01_additions_are_exactly_the_proposed_ones() -> None:
    extra = set(registry.CAPABILITIES) - CONTRACT_NAMES
    assert extra == {
        "catalogue.edit", "grant.restricted", "clinic.configure",
        "system.deploy", "system.backup", "system.recover",
    }  # fmt: skip


def test_the_seeded_table_equals_the_registry() -> None:
    rows = {row.name: (row.level, row.description) for row in Capability.objects.all()}
    expected = {
        name: (definition.level.value, definition.description)
        for name, definition in registry.CAPABILITIES.items()
    }
    assert rows == expected


def test_no_account_or_grant_is_seeded() -> None:
    from clinic.identity.models import CapabilityGrant, User

    assert User.objects.count() == 0
    assert CapabilityGrant.objects.count() == 0


@pytest.mark.parametrize(
    "name",
    ["payroll.read", "payroll.write", "payroll.approve", "payroll.pay", "purchase.approve",
     "cash.full", "cash.close", "grant.restricted", "system.recover"],
)  # fmt: skip
def test_payroll_financial_approval_and_recovery_are_restricted_and_not_delegable(
    name: str,
) -> None:
    assert registry.level_of(name) is registry.Level.RESTRICTED
    assert not registry.can_delegate(name)


def test_ordinary_names_need_neither_mfa_nor_review() -> None:
    for name in ("catalogue.read", "stock.read", "issue.post", "receipt.post", "count.capture"):
        assert not registry.needs_mfa(name)
        assert not registry.needs_review(name)


def test_stock_corrections_and_user_management_are_privileged() -> None:
    for name in ("stock.adjust", "stock.reverse", "case.close", "user.manage", "data.export"):
        assert registry.needs_mfa(name)
        assert registry.needs_review(name)


def test_bundles_use_only_registered_names_and_never_payroll_or_restricted() -> None:
    for bundle, names in registry.BUNDLES.items():
        assert set(names) <= set(registry.CAPABILITIES), bundle
        for name in names:
            assert registry.level_of(name) is not registry.Level.RESTRICTED, (bundle, name)
            assert not name.startswith("payroll."), (bundle, name)


def test_the_counter_bundle_cannot_correct_stock_or_see_money() -> None:
    counter = set(registry.BUNDLES["counter"])
    assert counter.isdisjoint({"stock.adjust", "stock.reverse", "money.pay", "report.finance"})
    assert {"catalogue.read", "stock.read", "issue.create", "issue.post"} <= counter
