"""Reset one person's password from the server console (audited break-glass recovery).

The only way to reset the password of someone who holds or ever held restricted powers. Prints
a one-time temporary password; the person must choose their own at next sign-in. Their sessions
end and any lockout is cleared. The reason is mandatory and recorded as a console event.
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
            user, temporary = services.console_reset_password(
                options["username"], reason=options["reason"]
            )
        except User.DoesNotExist:
            raise CommandError("No such account.") from None
        except ClinicError as error:
            raise CommandError(error.message) from None
        self.stdout.write(f"Password reset for {user.username}; their sessions have ended.")
        self.stdout.write(f"Temporary password (shown once): {temporary}")
