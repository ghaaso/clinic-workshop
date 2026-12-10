"""Refused: there is no superuser. Access comes from capability grants; the first account is
created with bootstrap_access (audited)."""

from __future__ import annotations

from typing import Any

from django.core.management.base import BaseCommand, CommandError, CommandParser


class Command(BaseCommand):
    help = "Not available; use bootstrap_access."

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("--username", default=None)
        parser.add_argument("--noinput", "--no-input", action="store_true")
        parser.add_argument("--database", default=None)

    def handle(self, *args: Any, **options: Any) -> None:
        raise CommandError(
            "There is no superuser account. Use: manage.py bootstrap_access <username> "
            '"<Full name>" <capabilities...> --reason "..."'
        )
