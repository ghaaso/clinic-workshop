"""Synthetic-only seed naming rule (S00).

Seed and fixture data in this repository is invented. Every seed fixture file is named
``synthetic_<slug>.json`` and lives in a module's ``fixtures/`` directory; every human-readable
name or reference inside it starts with ``SYN-`` or ``SYN `` (for example ``SYN-A`` batch,
``SYN Supplier A``); amounts use the synthetic currency ``LCU``. Real clinic data never enters
fixtures, seeds, tests or prompts. See docs/application/conventions.md.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Final

from clinic.shared.errors import ClinicError, ErrorCode

SYNTHETIC_PREFIXES: Final = ("SYN-", "SYN ")
FIXTURE_FILE_PATTERN: Final = re.compile(r"synthetic_[a-z0-9]+(?:_[a-z0-9]+)*\.json")


def require_synthetic_label(value: str) -> str:
    """Return ``value`` if it carries the synthetic prefix, otherwise refuse it."""
    if not value.startswith(SYNTHETIC_PREFIXES):
        raise ClinicError(
            ErrorCode.INVALID_VALUE,
            "Seed names must start with 'SYN-' or 'SYN ' to mark them as synthetic.",
        )
    return value


def misnamed_fixture_files(package_root: Path) -> list[Path]:
    """Files under any ``fixtures/`` directory that break the synthetic naming rule."""
    return sorted(
        path
        for path in package_root.rglob("*")
        if path.is_file()
        and "fixtures" in path.relative_to(package_root).parts[:-1]
        and not FIXTURE_FILE_PATTERN.fullmatch(path.name)
    )


# Human-readable fields in a Django fixture record. Every value of these must carry the
# synthetic prefix; a fixture with a real-looking name is refused before anything is loaded.
LABEL_FIELDS: Final = frozenset(
    {
        "username",
        "full_name",
        "display_name",
        "sku",
        "lot",
        "clinic_name",
        "code",
        "name",
        "reference",
        "supplier_ref",
        "unit_label",
        "generic_name",
        "manufacturer",
        "category",
        "barcode",
    }
)


# Derived comparison-key columns and the text they must equal. A raw fixture load does not run
# the model's save(), so the keys come from the file; one that differs from its source text could
# defeat a unique constraint, so a mismatch is refused.
KEY_PAIRS: Final = {
    "sku_key": "sku",
    "name_key": "display_name",
    "strength_key": "strength_text",
    "form_key": "dosage_form",
    "lot_key": "lot",
    "code_key": "code",
    "unit_key": "unit_label",
}

# The derived key columns each loadable model has; all must be present in a fixture record.
MODEL_KEYS: Final = {
    "clinic_catalogue.item": ("sku_key", "name_key", "strength_key", "form_key"),
    "clinic_catalogue.unitconversion": ("unit_key",),
    "clinic_inventory.batch": ("lot_key",),
    "clinic_inventory.location": ("code_key",),
}

# Models a seed fixture may carry. Identity rows (accounts, grants, events), sessions and the
# auth tables are never loaded from a file: they come only from the audited services and console.
ALLOWED_FIXTURE_APPS: Final = ("clinic_catalogue", "clinic_inventory", "clinic_operations")


def check_fixture_records(records: object, *, source: str) -> None:
    """Refuse a Django fixture (a list of ``{"model", "fields"}`` records) that is not entirely
    synthetic: only catalogue, inventory and operations models; every label a string starting
    with the synthetic prefix; derived key columns equal to the normalized source text.
    Raises ClinicError naming the first offending record."""
    from clinic.shared.text import normalize_text

    if not isinstance(records, list):
        raise ClinicError(ErrorCode.INVALID_VALUE, f"{source}: a fixture is a list of records.")
    for number, record in enumerate(records, start=1):
        if not isinstance(record, dict) or not isinstance(record.get("fields"), dict):
            raise ClinicError(ErrorCode.INVALID_VALUE, f"{source}: record {number} has no fields.")
        model = record.get("model")
        if not isinstance(model, str) or model.split(".")[0] not in ALLOWED_FIXTURE_APPS:
            raise ClinicError(
                ErrorCode.INVALID_VALUE,
                f"{source}: record {number} is a {model!r} row; only catalogue, inventory and "
                "operations rows may be loaded from a file.",
            )
        fields: dict[str, object] = record["fields"]
        for name, value in fields.items():
            if name in LABEL_FIELDS:
                if not isinstance(value, str):
                    raise ClinicError(
                        ErrorCode.INVALID_VALUE,
                        f"{source}: record {number} field {name!r} must be text.",
                    )
                if value:
                    try:
                        require_synthetic_label(value)
                    except ClinicError:
                        raise ClinicError(
                            ErrorCode.INVALID_VALUE,
                            f"{source}: record {number} field {name!r} is not marked synthetic "
                            "(it must start with 'SYN-' or 'SYN ').",
                        ) from None
        # A raw fixture load does not run save(), so every derived key column of the model must
        # be present and equal to the normalized source text; an omitted key would load as ""
        # and slip past the uniqueness and ambiguity checks.
        for key_field in MODEL_KEYS.get(model.lower(), ()):
            source_field = KEY_PAIRS[key_field]
            source_text = fields.get(source_field, "")
            if key_field not in fields:
                raise ClinicError(
                    ErrorCode.INVALID_VALUE,
                    f"{source}: record {number} must carry {key_field!r} "
                    f"(the normalized {source_field!r}).",
                )
            if not isinstance(fields[key_field], str) or not isinstance(source_text, str):
                raise ClinicError(
                    ErrorCode.INVALID_VALUE,
                    f"{source}: record {number} field {key_field!r} must be text.",
                )
            if fields[key_field] != normalize_text(source_text):
                raise ClinicError(
                    ErrorCode.INVALID_VALUE,
                    f"{source}: record {number} field {key_field!r} does not match "
                    f"{source_field!r} (derived columns are checked, not trusted).",
                )
