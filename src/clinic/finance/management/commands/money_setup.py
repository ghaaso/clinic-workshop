"""Set up the money accounts of a fresh installation from the server console (D07-33).

    manage.py money_setup standard --as USERNAME --reason TEXT
    manage.py money_setup cash-account --code CODE --name NAME --kind till|bank
        [--pays-salaries] --as USERNAME --reason TEXT
    manage.py money_setup expense-account --code CODE --name NAME --as USERNAME --reason TEXT
    manage.py money_setup expense-category --code CODE --name NAME [--account CODE]
        --as USERNAME --reason TEXT
    manage.py money_setup list --as USERNAME

The command acts as the named person: the existing configuration services check that person's
own capabilities (``clinic.configure``; a salary-paying cash account also needs ``cash.full``),
so nothing here bypasses a capability. A privileged capability counts only if the person has
their second step enrolled (host access stands in for entering it), and a locked account or
one with a password change pending is refused, as the web would stop it first: a person made
by ``bootstrap_access`` signs in once, changes the password and enrols the second step before
running this. Every step is idempotent and prints what existed and what it created; the
services write their own audit events and the command one more with the reason and the
console's user name. On a host run it through ``clinic-manage`` (the web settings and the
runtime role are enough).
"""

from __future__ import annotations

from typing import Any

from django.core.management.base import BaseCommand, CommandError, CommandParser

from clinic.finance import setup
from clinic.identity.models import User, normalize_username
from clinic.identity.permissions import Authority
from clinic.shared import clock
from clinic.shared.errors import ClinicError


def acting(username: str) -> Authority:
    """The named person's authority, as far as the web would let them act: an active account,
    not locked, with no password change pending; the second step counts when it is enrolled
    (host access stands in for entering it). Refused otherwise."""
    user = User.objects.filter(username_key=normalize_username(username), is_active=True).first()
    if user is None:
        raise CommandError("No active account has that username.")
    now = clock.now()
    if user.locked_until is not None and user.locked_until > now:
        raise CommandError("That account is locked; unlock it first.")
    if user.must_change_password:
        raise CommandError("That person must change their password first.")
    return Authority(user, mfa_verified=user.mfa_enrolled, at=now)


class Command(BaseCommand):
    help = __doc__

    def add_arguments(self, parser: CommandParser) -> None:
        steps = parser.add_subparsers(dest="step", required=True)
        for name in ("standard", "cash-account", "expense-account", "expense-category", "list"):
            step = steps.add_parser(name)
            step.add_argument("--as", dest="username", required=True)
            if name != "list":
                step.add_argument("--reason", required=True)
            if name in ("cash-account", "expense-account", "expense-category"):
                step.add_argument("--code", required=True)
                step.add_argument("--name", required=True)
            if name == "cash-account":
                step.add_argument("--kind", required=True, choices=["till", "bank"])
                step.add_argument("--pays-salaries", action="store_true")
            if name == "expense-category":
                step.add_argument("--account", default="")

    def handle(self, *args: Any, **options: Any) -> None:
        authority = acting(options["username"])
        step = options["step"]
        try:
            if step == "list":
                for line in setup.listing(authority):
                    self.stdout.write(line)
                return
            if step == "standard":
                report = setup.standard(authority, reason=options["reason"])
            elif step == "cash-account":
                report = setup.cash_account(
                    authority,
                    code=options["code"],
                    name=options["name"],
                    kind=options["kind"],
                    pays_salaries=options["pays_salaries"],
                    reason=options["reason"],
                )
            elif step == "expense-account":
                report = setup.expense_account(
                    authority, code=options["code"], name=options["name"], reason=options["reason"]
                )
            else:
                report = setup.expense_category(
                    authority,
                    code=options["code"],
                    name=options["name"],
                    account_code=options["account"],
                    reason=options["reason"],
                )
        except ClinicError as error:
            raise CommandError(error.message) from None
        for line in report.existing:
            self.stdout.write(f"exists: {line}")
        for line in report.created:
            self.stdout.write(f"created: {line}")
        if not report.created:
            self.stdout.write("Nothing was created.")
        if report.problems:
            raise CommandError(" ".join(report.problems))
