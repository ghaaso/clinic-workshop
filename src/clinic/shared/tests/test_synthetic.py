from pathlib import Path

import pytest

from clinic.shared.errors import ClinicError
from clinic.shared.synthetic import misnamed_fixture_files, require_synthetic_label

PACKAGE_ROOT = Path(__file__).resolve().parents[2]


def test_labels_need_the_synthetic_prefix() -> None:
    assert require_synthetic_label("SYN-A") == "SYN-A"
    assert require_synthetic_label("SYN Supplier A") == "SYN Supplier A"
    for value in ("Supplier A", "syn-a", "SYNA"):
        with pytest.raises(ClinicError):
            require_synthetic_label(value)


def test_rule_detects_misnamed_fixtures(scratch_dir: Path) -> None:
    (scratch_dir / "catalogue" / "fixtures").mkdir(parents=True)
    (scratch_dir / "catalogue" / "fixtures" / "synthetic_items.json").write_text("[]")
    (scratch_dir / "catalogue" / "fixtures" / "items.json").write_text("[]")
    assert [path.name for path in misnamed_fixture_files(scratch_dir)] == ["items.json"]


def test_repository_fixtures_follow_the_rule() -> None:
    assert misnamed_fixture_files(PACKAGE_ROOT) == []
