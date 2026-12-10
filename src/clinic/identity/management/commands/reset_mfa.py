"""Reset one person's MFA from the server console (break-glass recovery).

For when nobody in the clinic holds the authority to do it in the application. Their sessions
end, recovery codes are cleared, and privileged access stays inert until they enrol again. The
reason (how the person was identified) is mandatory and recorded as a console event.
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
            user = services.console_reset_mfa(options["username"], reason=options["reason"])
        except User.DoesNotExist:
            raise CommandError("No such account.") from None
        except ClinicError as error:
            raise CommandError(error.message) from None
        self.stdout.write(f"MFA reset for {user.username}; their sessions have ended.")
