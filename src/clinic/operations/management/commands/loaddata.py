"""loaddata that refuses anything not synthetic (gate findings G00-09 and S01 review J3).

Django's loaddata resolves labels in many ways (stdin, names searched in every fixtures folder
and the working directory, any format or compression, database-specific names). Rather than
mirror them, this wrapper accepts exactly one form: the path of an existing
``synthetic_<slug>.json`` file, which is resolved to an absolute path (so Django loads that very
file and nothing else). Every human-readable label inside must carry the synthetic prefix; the
check runs before anything is loaded. Real clinic data never enters through fixtures; openings and
imports use S10's staged import.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from django.apps import apps
from django.core.management.base import CommandError
from django.core.management.commands import loaddata

from clinic.shared.errors import ClinicError
from clinic.shared.synthetic import FIXTURE_FILE_PATTERN, check_fixture_records


def _refuse_existing_rows(path: Path, database: str) -> None:
    """Fixtures insert, never update: a record whose primary key already exists would replace
    the stored row in place (for example clearing an item's freeze marker), so it is refused."""
    for number, record in enumerate(json.loads(path.read_text(encoding="utf-8")), start=1):
        if "pk" not in record:
            continue
        model = apps.get_model(record["model"])
        if model._base_manager.using(database).filter(pk=record["pk"]).exists():
            raise CommandError(
                f"{path.name}: record {number} has a primary key that already exists in "
                f"{record['model']}; fixtures insert new rows and never overwrite."
            )


class Command(loaddata.Command):
    def handle(self, *fixture_labels: str, **options: Any) -> None:
        resolved: list[str] = []
        for label in fixture_labels:
            path = Path(label)
            if label == "-" or not path.is_file():
                raise CommandError(
                    f"{label}: give the path of an existing synthetic_<slug>.json file "
                    "(no stdin, no fixture names)."
                )
            path = path.resolve()
            if path.suffix != ".json" or not FIXTURE_FILE_PATTERN.fullmatch(path.name):
                raise CommandError(f"{path.name}: fixtures are named synthetic_<slug>.json.")
            try:
                check_fixture_records(
                    json.loads(path.read_text(encoding="utf-8")), source=path.name
                )
            except (ClinicError, ValueError) as error:
                raise CommandError(getattr(error, "message", str(error))) from None
            _refuse_existing_rows(path, options.get("database") or "default")
            resolved.append(str(path))
        if options.get("format") not in (None, "json"):
            raise CommandError("Only JSON fixtures are accepted.")
        super().handle(*resolved, **options)
