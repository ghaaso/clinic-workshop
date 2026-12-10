"""Clear one client address's sign-in pause from the server console (break-glass).

Twenty wrong sign-ins from one address, across any names, pause that address for everyone
there whose browser is not a known device of their account; after that first pause every
further failure from the address pauses it again, until a day passes without one. This clears
that address counter (an IPv6 address is counted per /64). It does not clear one person's
pause at that address: use ``unlock_account`` for that. The reason is mandatory and recorded
as a console event.
"""

from __future__ import annotations

from typing import Any

from django.core.management.base import BaseCommand, CommandError, CommandParser

from clinic.identity import services
from clinic.shared.errors import ClinicError


class Command(BaseCommand):
    help = __doc__

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("address")
        parser.add_argument("--reason", required=True)

    def handle(self, *args: Any, **options: Any) -> None:
        try:
            counted = services.console_unlock_address(options["address"], reason=options["reason"])
        except ClinicError as error:
            raise CommandError(error.message) from None
        self.stdout.write(f"Sign-in pause cleared for the address {counted}.")
