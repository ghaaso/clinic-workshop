"""The capability registry: every name a grant can carry, what it means and how it is guarded.

Source: the capability table in docs/technical-plan/contracts-and-permissions.md, the five
capabilities the notebook amendment proposes (PROPOSED 2026-11-01) and the S01 additions
listed in docs/application/s01-decision-record.md (PROPOSED). Roles ("bundles") are suggestions
only: no staff assignment is confirmed (Q-03), and a person may hold several bundles.

Levels
- ordinary: needs a grant;
- privileged: also needs MFA in the session, and the grant needs a reviewer other than its
  maker (or a documented exception);
- restricted: privileged, plus only a holder of ``grant.restricted`` may grant it, and it can
  never be delegated. These are payroll, financial approval and security-recovery powers.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType
from typing import Final


class Level(StrEnum):
    ORDINARY = "ordinary"
    PRIVILEGED = "privileged"
    RESTRICTED = "restricted"


@dataclass(frozen=True, slots=True)
class CapabilityDef:
    name: str
    level: Level
    description: str


def _c(name: str, level: Level, description: str) -> CapabilityDef:
    return CapabilityDef(name, level, description)


_O, _P, _R = Level.ORDINARY, Level.PRIVILEGED, Level.RESTRICTED

_DEFINITIONS: Final = (
    _c("catalogue.read", _O, "See the medicine catalogue: items, units, batches."),
    _c("catalogue.edit", _O, "Add and change items, unit conversions, batches (S01 addition)."),
    _c("stock.read", _O, "See stock levels and locations."),
    _c("issue.create", _O, "Start an issue of stock to a patient or for use."),
    _c("issue.post", _O, "Post an issue so it changes stock."),
    _c("receipt.create", _O, "Record a delivery check."),
    _c("receipt.post", _O, "Post an accepted receipt so it changes stock."),
    _c("purchase.request", _O, "Request a purchase."),
    _c("purchase.approve", _R, "Approve a purchase request (financial approval)."),
    _c("count.capture", _O, "Count stock and save observations."),
    _c("stock.adjust", _P, "Post a reviewed stock adjustment."),
    _c("stock.reverse", _P, "Reverse a posted stock document."),
    _c("case.close", _P, "Close a discrepancy case."),
    _c("supplier.read", _O, "See suppliers and their balances."),
    _c("invoice.post", _P, "Post a supplier invoice."),
    _c("credit.post", _P, "Post a supplier credit."),
    _c("money.pay", _P, "Pay a supplier or a non-payroll obligation."),
    _c("expense.post", _P, "Post an expense."),
    _c("money.receive", _P, "Record a cash receipt."),
    _c("cash.full", _R, "See the complete history of a cash account that may pay salaries."),
    _c("cash.close", _R, "Close a cash account at a cutoff."),
    _c("payroll.read", _R, "See pay records (restricted)."),
    _c("payroll.write", _R, "Change pay records (restricted)."),
    _c("payroll.approve", _R, "Approve a pay accrual (restricted)."),
    _c("payroll.pay", _R, "Record a pay payment (restricted)."),
    _c("report.stock", _O, "See stock reports."),
    _c("report.finance", _P, "See permitted finance reports (salary excluded)."),
    _c("data.export", _P, "Export data: batches, stock, finance within the viewer's scope."),
    _c("user.manage", _P, "Create people, assign and review ordinary and privileged access."),
    _c("grant.restricted", _R, "Grant, review or reset restricted powers (designated authority)."),
    _c("audit.read", _P, "Read the audit trail within the viewer's scope."),
    _c("clinic.configure", _P, "Change clinic settings and locations (S01 addition)."),
    _c("system.deploy", _R, "Deploy the application (infrastructure authority)."),
    _c("system.backup", _R, "Run and verify backups (infrastructure authority)."),
    _c("system.recover", _R, "Restore the system from backup (infrastructure authority)."),
    # PROPOSED 2026-11-01 (notebook amendment).
    _c("reconciliation.review", _P, "Review a period reconciliation and post count-derived usage."),
    _c("reference.record", _O, "Enter bill-book lines, ordinary or missing-medicine."),
    _c("case.notify", _O, "Record who was told about a case (in-app only)."),
    _c("receipt.verify", _O, "Verify and post another person's delivery check."),
    _c("order.line.update", _O, "Set an order line's not-supplied disposition."),
)

CAPABILITIES: Final = MappingProxyType({definition.name: definition for definition in _DEFINITIONS})

# Suggested bundles: the "Yes" cells of the contract's role table. "Optional", "separate grant"
# and "no by default" cells are not included. Applying a bundle creates one grant per name;
# privileged names still need review and MFA. Pay administrator and system maintainer have no
# default members: payroll and infrastructure powers are always separate explicit grants.
BUNDLES: Final = MappingProxyType(
    {
        "counter": (
            "catalogue.read",
            "stock.read",
            "issue.create",
            "issue.post",
            "reference.record",
            "report.stock",
        ),
        "stock_coordinator": (
            "catalogue.read",
            "catalogue.edit",
            "stock.read",
            "issue.create",
            "issue.post",
            "receipt.create",
            "receipt.post",
            "purchase.request",
            "count.capture",
            "order.line.update",
            "reference.record",
            "report.stock",
        ),
        "finance_operator": (
            "supplier.read",
            "invoice.post",
            "credit.post",
            "money.pay",
            "expense.post",
            "money.receive",
            "reference.record",
            "report.finance",
        ),
        "doctor_reviewer": (
            "catalogue.read",
            "stock.read",
            "count.capture",
            "supplier.read",
            "invoice.post",
            "credit.post",
            "report.stock",
            "report.finance",
            "audit.read",
        ),
    }
)


def is_known(name: str) -> bool:
    return name in CAPABILITIES


def level_of(name: str) -> Level:
    return CAPABILITIES[name].level


def needs_mfa(name: str) -> bool:
    """Privileged and restricted capabilities work only in an MFA-verified session."""
    return CAPABILITIES[name].level is not Level.ORDINARY


def needs_review(name: str) -> bool:
    """Their grants take effect only after a review (by someone else, or a documented exception)."""
    return CAPABILITIES[name].level is not Level.ORDINARY


def can_delegate(name: str) -> bool:
    return CAPABILITIES[name].level is not Level.RESTRICTED
