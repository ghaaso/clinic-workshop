"""Create the first named account and its initial grants from the server console.

Used once on a new installation, for the person the clinic designates (typically with
user.manage and grant.restricted). Each grant is recorded as made from the console, with the
stated reason as its written exception, and a second person reviews it afterwards. Prints the
temporary password once when the account is new.
"""

from __future__ import annotations

from typing import Any

from django.core.management.base import BaseCommand, CommandError, CommandParser

from clinic.identity import services
from clinic.shared.errors import ClinicError


class Command(BaseCommand):
    help = __doc__

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("username")
        parser.add_argument("full_name")
        parser.add_argument("capabilities", nargs="+")
        parser.add_argument("--reason", required=True)

    def handle(self, *args: Any, **options: Any) -> None:
        try:
            user, temporary = services.console_bootstrap(
                options["username"],
                options["full_name"],
                options["capabilities"],
                reason=options["reason"],
            )
        except ClinicError as error:
            raise CommandError(error.message) from None
        granted = ", ".join(options["capabilities"])
        self.stdout.write(f"Account {user.username} ready with: {granted}")
        if temporary:
            self.stdout.write(f"Temporary password (shown once): {temporary}")
