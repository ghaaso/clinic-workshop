"""Print every grant and cover of one person: who made it, who confirmed it, why, its state."""

from __future__ import annotations

from typing import Any

from django.core.management.base import BaseCommand, CommandError, CommandParser

from clinic.identity import services
from clinic.identity.models import User, normalize_username


class Command(BaseCommand):
    help = __doc__

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("username")

    def handle(self, *args: Any, **options: Any) -> None:
        user = User.objects.filter(username_key=normalize_username(options["username"])).first()
        if user is None:
            raise CommandError("No such account.")
        self.stdout.write(f"{user.full_name} ({user.username}) active={user.is_active}")
        for row in services.explain_access(user):
            self.stdout.write(
                f"- {row['capability']} [{row['level']}] {row['state']}: {row['reason']} "
                f"(made by {row['made_by']}; confirmed by {row['reviewed_by'] or '-'}; "
                f"{row['from']:%Y-%m-%d %H:%M} to {row['until'] or 'no end'})"
            )
