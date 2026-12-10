#!/usr/bin/env python
"""Django management entry point. The settings module must be chosen explicitly (D00-15).

There is no default: without ``--settings`` or DJANGO_SETTINGS_MODULE this exits with status
2, so a production shell or migration can never fall back to development settings.
"""

import os
import sys
from pathlib import Path

SETTINGS_MODULES = (
    "clinic.settings.dev",
    "clinic.settings.test",
    "clinic.settings.production",
    "clinic.settings.production_migrate",
)


def settings_chosen(argv: list[str]) -> bool:
    if os.environ.get("DJANGO_SETTINGS_MODULE", "").strip():
        return True
    return any(arg == "--settings" or arg.startswith("--settings=") for arg in argv[1:])


if __name__ == "__main__":
    if not settings_chosen(sys.argv):
        sys.stderr.write(
            "manage.py: choose the settings explicitly with --settings=<module> or "
            "DJANGO_SETTINGS_MODULE; one of: " + ", ".join(SETTINGS_MODULES) + "\n"
        )
        sys.exit(2)
    sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))
    from django.core.management import execute_from_command_line

    execute_from_command_line(sys.argv)
