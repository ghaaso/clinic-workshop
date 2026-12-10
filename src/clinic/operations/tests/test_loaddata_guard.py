"""loaddata refuses non-synthetic fixtures (G00-09), and the shared record check."""

import json
from pathlib import Path

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from clinic.inventory.models import Location
from clinic.shared.errors import ClinicError
from clinic.shared.synthetic import check_fixture_records

pytestmark = pytest.mark.django_db(databases=["default", "migrator"])


def _write(directory: Path, name: str, records: object) -> str:
    path = directory / name
    path.write_text(json.dumps(records), encoding="utf-8")
    return str(path)


def _location(code: str, name: str) -> dict[str, object]:
    return {
        "model": "clinic_inventory.location",
        "pk": "11111111-1111-1111-1111-111111111111",
        "fields": {"code": code, "name": name, "kind": "usable", "is_active": True,
                   "code_key": code.casefold(), "created_at": "2026-01-01T00:00:00Z"},
    }  # fmt: skip


def test_a_fixture_with_a_real_looking_label_is_refused_before_anything_loads(
    scratch_dir: Path,
) -> None:
    path = _write(scratch_dir, "synthetic_real.json", [_location("PHARMACY", "Main Pharmacy")])
    with pytest.raises(CommandError, match="not marked synthetic"):
        call_command("loaddata", path, verbosity=0)
    assert not Location.objects.filter(kind="usable").exists()


def test_a_misnamed_fixture_file_is_refused(scratch_dir: Path) -> None:
    path = _write(scratch_dir, "locations.json", [_location("SYN-P", "SYN Pharmacy")])
    with pytest.raises(CommandError, match=r"synthetic_<slug>.json"):
        call_command("loaddata", path, verbosity=0)


def test_a_synthetic_fixture_loads(scratch_dir: Path) -> None:
    path = _write(scratch_dir, "synthetic_ok.json", [_location("SYN-P", "SYN Pharmacy")])
    # Only the migrator alias may write schema-owned data (the router), so fixtures load there.
    call_command("loaddata", path, database="migrator", verbosity=0)
    assert Location.objects.using("migrator").filter(code="SYN-P").exists()


def test_record_check_names_the_offending_field() -> None:
    ok = {
        "model": "clinic_catalogue.item",
        "fields": {"sku": "SYN-1", "sku_key": "syn-1", "display_name": "SYN A", "name_key": "syn a",
                   "strength_text": "5 mg", "strength_key": "5 mg", "form_key": ""},
    }  # fmt: skip
    check_fixture_records([ok], source="x")
    with pytest.raises(ClinicError, match="'sku'"):
        check_fixture_records(
            [{"model": "clinic_catalogue.item", "fields": {"sku": "A-1"}}], source="x"
        )
    for bad in ("nope", {"model": "clinic_catalogue.item"}, [1]):
        with pytest.raises(ClinicError):
            check_fixture_records(bad, source="x")
