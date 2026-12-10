"""Remove expired staged uploads and orphan files under the documents root (S11, F-S11-3).

The entry point a timer runs (deploy/vm/files/clinic-cleanup.timer). It prints one line, then one
line per problem it had to skip (a link at the root or a directory, a directory or file the
operating system refused), and exits non-zero if there were any, so a failed run shows in the
service's state. It reads no argument and removes nothing but what documents.services.cleanup_report
decides: no attached file, no link, no name that is not a storage key in its own directory.
"""

from __future__ import annotations

from typing import Any

from django.core.management.base import BaseCommand, CommandError

from clinic.documents import services
from clinic.shared import clock


class Command(BaseCommand):
    help = "Remove expired staged uploads and orphan files (never an attached file or a link)."

    def handle(self, *args: Any, **options: Any) -> None:
        report = services.cleanup_report(clock.now())
        self.stdout.write(
            f"documents cleanup removed {report.removed} file(s); {len(report.problems)} problem(s)"
        )
        for problem in report.problems:
            self.stderr.write(f"problem: {problem}")
        if report.problems:
            raise CommandError("documents cleanup finished with problems (see above)")
