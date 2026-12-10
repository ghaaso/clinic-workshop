"""Refused: Django's changepassword writes no audit event and leaves the lockout and the
forced password change as they are. Use reset_password, which is audited (gate finding G01-03)."""

from __future__ import annotations

from typing import Any

from django.core.management.base import BaseCommand, CommandError, CommandParser


class Command(BaseCommand):
    help = "Not available; use reset_password."

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("username", nargs="?")
        parser.add_argument("--database", default=None)

    def handle(self, *args: Any, **options: Any) -> None:
        raise CommandError(
            "changepassword is disabled because it leaves no audit trail. Use: "
            'manage.py reset_password <username> --reason "..."'
        )
