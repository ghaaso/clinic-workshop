"""Who may read and change pay records (S08; contracts, "Capability model" and the payroll
protection paragraph).

Every pay record, amount, journal line, audit payload and error detail is restricted to holders
of ``payroll.read``. Changing a record also needs the action's own capability: ``payroll.write``
for staff records, periods and drafts, ``payroll.approve`` to approve (which posts), and
``payroll.pay`` to record a payment (plus ``cash.full`` for the salary-paying account, D07-11).
A refusal says nothing about whether the record exists: a person without ``payroll.read`` gets
the same FORBIDDEN for every pay address, and a holder asking for an unknown record gets the same
answer as for a record that does not exist (``NOT_FOUND``, rendered as a 404 by the views).
"""

from __future__ import annotations

from typing import Final

from clinic.identity.permissions import Authority
from clinic.shared.errors import ClinicError, ErrorCode

READ: Final = "payroll.read"
WRITE: Final = "payroll.write"
APPROVE: Final = "payroll.approve"
PAY: Final = "payroll.pay"

NOT_VISIBLE: Final = "You cannot perform or view this."


def not_found() -> ClinicError:
    """The one refusal for a pay record that is missing or not yours to see."""
    return ClinicError(ErrorCode.FORBIDDEN, NOT_VISIBLE)


def require(authority: Authority, *names: str) -> None:
    """``payroll.read`` and every capability named (deny by default)."""
    authority.require(READ, *names)


def may_read(authority: Authority) -> bool:
    return authority.authenticated and authority.has(READ)
