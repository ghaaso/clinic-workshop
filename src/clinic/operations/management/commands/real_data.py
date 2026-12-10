"""Show, authorize or revoke real data in one scope, from the server console only (D11-18).

    manage.py real_data status
    manage.py real_data on opening-imports --by "NAME" --reason "TEXT"
    manage.py real_data off staff-records --by "NAME" --reason "TEXT"

Scopes: ``opening-imports`` (real opening files in the importer, S10) and ``staff-records``
(real staff codes and labels, S08). Each is authorized on its own; turning one on never opens
the other. Every change records who authorized it (``--by``, the owner or the person the owner
designated), why (``--reason``), when, and the console's user name, as a row of the
authorization and an audit event. ``on`` and ``off`` need the migrator connection, which only
the host's migration settings have: the production web process cannot run them. ``off``
deletes and hides nothing already stored; from then on new real data in that scope is refused
again.
"""

from __future__ import annotations

from typing import Any

from django.core.management.base import BaseCommand, CommandError, CommandParser

from clinic.operations import realdata
from clinic.shared.errors import ClinicError

SCOPES = {"opening-imports": realdata.OPENING_IMPORTS, "staff-records": realdata.STAFF_RECORDS}


class Command(BaseCommand):
    help = __doc__

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("action", choices=["status", "on", "off"])
        parser.add_argument("scope", nargs="?", choices=sorted(SCOPES))
        parser.add_argument("--by", default="", help="The person who authorizes the change.")
        parser.add_argument("--reason", default="", help="Why (mandatory for on and off).")

    def handle(self, *args: Any, **options: Any) -> None:
        action = options["action"]
        if action == "status":
            if options["scope"] or options["by"] or options["reason"]:
                raise CommandError("status takes no scope, --by or --reason.")
            self._status()
            return
        if not options["scope"]:
            raise CommandError(f"Name the scope: {' or '.join(sorted(SCOPES))}.")
        if not options["by"].strip() or not options["reason"].strip():
            raise CommandError("Both --by (who authorizes) and --reason are required.")
        try:
            row = realdata.change(
                SCOPES[options["scope"]],
                on=action == "on",
                authorized_by=options["by"],
                reason=options["reason"],
            )
        except ClinicError as error:
            raise CommandError(error.message) from None
        label = realdata.SCOPE_LABELS[row.scope]
        if row.state == "on":
            self.stdout.write(
                f"Real data authorized in {label} at {row.at.isoformat()} by {row.authorized_by}. "
                "The other scope is unchanged."
            )
        else:
            self.stdout.write(
                f"Real data revoked in {label} at {row.at.isoformat()} by {row.authorized_by}. "
                "Nothing stored was deleted or hidden; new real data in this scope is refused."
            )

    def _status(self) -> None:
        for state in realdata.states():
            latest = state.latest
            if latest is None:
                self.stdout.write(f"{state.label}: off (never authorized)")
                continue
            self.stdout.write(
                f"{state.label}: {latest.state} since {latest.at.isoformat()}, by "
                f"{latest.authorized_by}: {latest.reason}"
            )
