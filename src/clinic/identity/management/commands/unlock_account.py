"""Clear one person's sign-in pauses and lockout from the server console (break-glass).

Wrong passwords pause an account per source, and across sources that are not its known
devices (the sign-in throttle, D01-23); wrong second-step codes lock the account itself. This
clears the account's own counters and lock. A paused client *address* is not cleared (it
counts other names too): after its first pause it pauses again at every failure until a day
passes without one, so clear it with ``unlock_address``. The reason is mandatory and recorded
as a console event.
"""

from __future__ import annotations

from typing import Any

from django.core.management.base import BaseCommand, CommandError, CommandParser

from clinic.identity import services
from clinic.identity.models import User
from clinic.shared.errors import ClinicError


class Command(BaseCommand):
    help = __doc__

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("username")
        parser.add_argument("--reason", required=True)

    def handle(self, *args: Any, **options: Any) -> None:
        try:
            user = services.console_unlock(options["username"], reason=options["reason"])
        except User.DoesNotExist:
            raise CommandError("No such account.") from None
        except ClinicError as error:
            raise CommandError(error.message) from None
        self.stdout.write(
            f"Lockout cleared for {user.username}, with its sign-in pauses (a paused client "
            "address is not cleared; use unlock_address for that)."
        )
