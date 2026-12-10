"""Regression tests for the root's gate round 1 on S01 (catalogue findings G01-02, 04-07, 12,
15-19). Identity findings are in identity/tests/test_gate_round1.py."""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable
from datetime import date
from pathlib import Path
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import IntegrityError, transaction

from clinic.catalogue import mapping
from clinic.catalogue import services as catalogue
from clinic.catalogue.models import Item, UnitConversion
from clinic.identity import services as identity
from clinic.identity.models import User
from clinic.identity.permissions import Authority
from clinic.identity.testing import sign_in_client
from clinic.inventory.models import Batch, Location
from clinic.settings.environment import _check_currency, _check_secret_key
from clinic.shared.errors import ClinicError, ErrorCode
from clinic.shared.quantity import Quantity
from clinic.shared.synthetic import check_fixture_records
from clinic.ui.templatetags.ui_tags import count_fields

pytestmark = pytest.mark.django_db(databases=["default", "migrator"])


def _write(directory: Path, records: list[dict[str, object]]) -> str:
    path = directory / "synthetic_probe.json"
    path.write_text(json.dumps(records), encoding="utf-8")
    return str(path)


# --- G01-02 and G01-07: what a fixture may carry -----------------------------------------------


@pytest.mark.parametrize(
    "model",
    [
        "clinic_identity.capabilitygrant",
        "clinic_identity.user",
        "clinic_identity.identityevent",
        "auth.user",
        "sessions.session",
    ],
)
def test_g01_02_identity_and_auth_rows_never_load_from_a_file(
    scratch_dir: Path, model: str
) -> None:
    record: dict[str, object] = {
        "model": model,
        "pk": "11111111-1111-1111-1111-111111111111",
        "fields": {},
    }
    with pytest.raises(CommandError, match="only catalogue, inventory and operations"):
        call_command("loaddata", _write(scratch_dir, [record]), database="migrator", verbosity=0)
    assert not User.objects.using("migrator").exists()


@pytest.mark.parametrize("value", [["Main Street Pharmacy Paracetamol"], 4711, None, {"a": "b"}])
def test_g01_07_labels_must_be_text(value: object) -> None:
    for field in ("display_name", "clinic_name", "sku"):
        with pytest.raises(ClinicError, match="must be text"):
            check_fixture_records(
                [{"model": "clinic_catalogue.item", "fields": {field: value}}], source="x"
            )


def test_g01_07_derived_keys_must_equal_the_normalized_source_text() -> None:
    def record(**fields: object) -> list[dict[str, object]]:
        return [{"model": "clinic_catalogue.item", "fields": fields}]

    full = {
        "sku": "SYN-1", "sku_key": "syn-1", "display_name": "SYN A", "name_key": "syn a",
        "strength_text": "5 mg", "strength_key": "5 mg", "dosage_form": "tablet",
        "form_key": "tablet",
    }  # fmt: skip
    check_fixture_records(record(**full), source="x")
    with pytest.raises(ClinicError, match="name_key"):
        check_fixture_records(record(**{**full, "name_key": "real pharmacy"}), source="x")
    with pytest.raises(ClinicError, match="sku_key"):
        check_fixture_records(record(**{**full, "sku_key": "not-derived"}), source="x")
    with pytest.raises(ClinicError, match="must be text"):
        check_fixture_records(record(**{**full, "name_key": ["x"]}), source="x")


def test_g01_07_a_fixture_with_a_forged_key_does_not_load(scratch_dir: Path) -> None:
    record: dict[str, object] = {
        "model": "clinic_catalogue.item",
        "pk": "33333333-3333-3333-3333-333333333333",
        "fields": {"sku": "SYN-F", "sku_key": "syn-f", "display_name": "SYN A",
                   "name_key": "a real pharmacy product"},
    }  # fmt: skip
    with pytest.raises(CommandError, match="name_key"):
        call_command("loaddata", _write(scratch_dir, [record]), database="migrator", verbosity=0)
    assert not Item.objects.using("migrator").exists()


# --- G01-04: the form keeps the version the person loaded --------------------------------------


def test_g01_04_after_a_conflict_the_form_still_carries_the_loaded_version(
    editor: Authority, password: str, paracetamol: Item
) -> None:
    person = editor.user
    assert person is not None
    client = sign_in_client(person, password)
    stale = paracetamol.version
    catalogue.update_item_details(
        editor,
        paracetamol,
        generic_name="a",
        manufacturer="b",
        category="c",
        expected_version=stale,
    )
    url = f"/stock/items/{paracetamol.pk}/details/"
    body = {"generic_name": "mine", "manufacturer": "", "category": ""}
    first = client.post(url, {**body, "version": str(stale)})
    assert first.status_code == 200 and b"Someone else changed this item" in first.content
    token = re.search(r'name="version" value="(\d+)"', first.content.decode())
    assert token is not None and token.group(1) == str(stale)  # not the fresh row's version
    again = client.post(url, {**body, "version": token.group(1)})  # a second click
    assert again.status_code == 200 and b"Someone else changed this item" in again.content
    paracetamol.refresh_from_db()
    assert paracetamol.generic_name == "a"  # the other editor's change survived


# --- G01-05: pack sizes are checked against the stored item --------------------------------------


def test_g01_05_a_pack_is_validated_against_the_stored_smallest_step(
    editor: Authority, paracetamol: Item
) -> None:
    stale = Item.objects.get(pk=paracetamol.pk)  # still believes the smallest step is 1
    catalogue.update_item_units(
        editor, paracetamol, base_unit="tablet", quantum="5", expected_version=paracetamol.version
    )
    with pytest.raises(ClinicError) as excinfo:  # 2 tablets per pair is not a whole 5-step
        catalogue.add_pack_version(
            editor, stale, pack_label="pair", units_per_pack="2", effective_from=date(2026, 1, 1)
        )
    assert excinfo.value.code is ErrorCode.UNIT_PRECISION
    assert not paracetamol.conversions.filter(unit_key="pair").exists()


def test_g01_05_a_duplicate_pack_insert_is_a_typed_error_not_a_server_error(
    editor: Authority, paracetamol: Item
) -> None:
    with (
        patch.object(UnitConversion.objects, "create", side_effect=IntegrityError("duplicate")),
        pytest.raises(ClinicError) as excinfo,
    ):
        catalogue.add_pack_version(
            editor, paracetamol, pack_label="blister", units_per_pack="7",
            effective_from=date(2026, 1, 1),
        )  # fmt: skip
    assert excinfo.value.code is ErrorCode.INVALID_VALUE


# --- G01-06: no unbounded text reaches a Fraction or Decimal -----------------------------------


@pytest.mark.serial
def test_g01_06_over_long_ratio_and_quantity_text_is_refused_quickly(paracetamol: Item) -> None:
    started = time.perf_counter()
    for text in ("1" * 400_000, "1/" + "9" * 400_000, "9" * 65):
        with pytest.raises(ClinicError):
            catalogue.parse_ratio(text)
    with pytest.raises(ClinicError):
        Quantity.of("9" * 400_000, "tablet")
    strip = paracetamol.conversions.get(unit_key="strip")
    with pytest.raises(ClinicError):
        catalogue.to_base_quantity(paracetamol, strip, "1" * 400_000)
    assert time.perf_counter() - started < 1.0


@pytest.mark.serial
def test_g01_06_absurd_decimal_exponents_do_not_build_huge_fractions(paracetamol: Item) -> None:
    from decimal import Decimal

    strip = paracetamol.conversions.get(unit_key="strip")
    started = time.perf_counter()
    with pytest.raises(ClinicError) as huge:
        catalogue.to_base_quantity(paracetamol, strip, Decimal("1E+999999"))
    with pytest.raises(ClinicError) as tiny:
        catalogue.to_base_quantity(paracetamol, strip, Decimal("1E-999999"))
    assert huge.value.code is ErrorCode.VALUE_OUT_OF_RANGE
    assert tiny.value.code is ErrorCode.UNIT_PRECISION
    assert time.perf_counter() - started < 1.0


def test_g01_06_the_forms_bound_their_ratio_and_quantity_inputs(
    editor: Authority, password: str, paracetamol: Item
) -> None:
    person = editor.user
    assert person is not None
    client = sign_in_client(person, password)
    response = client.post(
        f"/stock/items/{paracetamol.pk}/packs/new/",
        {"pack_label": "huge", "units_per_pack": "1" * 5000, "effective_from": "2026-01-01"},
    )
    assert response.status_code == 200
    assert b"at most 40 characters" in response.content
    assert not paracetamol.conversions.filter(unit_key="huge").exists()


# --- G01-12: configuration checks -------------------------------------------------------------


def test_g01_12_a_repeated_block_is_not_a_secret_key() -> None:
    block = "abcdefghijklmnop"
    for key in (block * 4, "Zq9x" * 16):
        problems: list[str] = []
        _check_secret_key(key, problems)
        assert problems and "repeated block" in problems[0]
    problems = []
    _check_secret_key("k3P9-zQ7w_Lm2Xc8VbN5-tR4yH6uJ1eA0sD3fG7hK9jL2zXcV5bN8mQ", problems)
    assert problems == []


def test_g01_12_x_codes_that_are_not_national_money_are_refused() -> None:
    for code in ("XSU", "XUA", "XBT", "XAU", "XDR", "XTS"):
        problems: list[str] = []
        assert _check_currency(code, "2", problems) is None and problems, code
    for code in ("XOF", "XAF", "XCD", "XPF"):
        problems = []
        assert _check_currency(code, "0", problems) is not None and not problems, code


# --- G01-15 and G01-16: model and database guards -------------------------------------------


def test_g01_15_a_partial_save_cannot_unfreeze_an_item_or_a_pack(
    editor: Authority, paracetamol: Item
) -> None:
    catalogue.freeze_item_units(paracetamol)
    paracetamol.units_frozen_at = None
    paracetamol.save(update_fields=["units_frozen_at"])
    assert Item.objects.get(pk=paracetamol.pk).units_frozen_at is not None
    pack = paracetamol.conversions.get(unit_key="strip")
    catalogue.freeze_conversion(pack)
    pack.frozen_at = None
    pack.save(update_fields=["frozen_at"])
    assert UnitConversion.objects.get(pk=pack.pk).frozen_at is not None


@pytest.mark.parametrize(
    "row",
    [
        {
            "expiry_precision": "Month",
            "expiry_date": date(2027, 1, 15),
            "provenance_status": "verified",
        },
        {
            "expiry_precision": "",
            "expiry_date": date(2027, 1, 15),
            "provenance_status": "unverified",
        },
        {
            "expiry_precision": "day",
            "expiry_date": date(2027, 1, 15),
            "provenance_status": "Verified",
        },
        {"expiry_precision": "day", "expiry_date": date(2027, 1, 15), "provenance_status": ""},
    ],
)
def test_g01_16_the_database_refuses_unknown_precision_and_status_values(
    paracetamol: Item, row: dict[str, object]
) -> None:
    with pytest.raises(IntegrityError), transaction.atomic():
        Batch.objects.create(item=paracetamol, lot="SYN-V", **row)


def test_g01_16_the_database_refuses_an_unknown_location_kind() -> None:
    with pytest.raises(IntegrityError), transaction.atomic():
        Location.objects.create(code="SYN-X", name="SYN X", kind="annex")


# --- G01-17: the field counter reads attributes, not values ----------------------------------


def test_g01_17_a_value_that_mentions_type_hidden_does_not_hide_a_field() -> None:
    html = (
        '<input name="a" value="a type=hidden">'
        "<input name='b' value='x type=\"hidden\"'>"
        '<input data-x="y" type="text" name="c">'
        '<input name="d" type = "hidden"><input name="e" type=submit>'
    )
    assert count_fields(html) == 3


# --- G01-18: the mapping check applies the item rules ----------------------------------------


def test_g01_18_mapping_refuses_what_create_item_refuses() -> None:
    header = ",".join(mapping.COLUMNS)

    def row(n: int, sku: str, label: str, size: str, unit: str = "tablet") -> str:
        return f"{n},SYN {n},,,,{sku},SYN {n},,,{unit},1,{label},{size},none,,new,,SYN R,"

    sheet = "\n".join(
        [
            header,
            row(1, "SYN-1", "", "10"),  # a pack size without a pack name
            row(2, "SYN-2", "tablet", "10"),  # the pack name equals the stock unit
            row(3, "SYN-3", "x" * 40, "10"),  # a pack name over 32 characters
            row(4, "SYN-4" + "a" * 70, "", ""),  # an item code too long once normalized
            "5,SYN 5,,,,,,,,,,,,,,same_as,SYN-1,SYN R,",  # same_as a refused row
            row(6, "SYN-6", "strip", "10"),  # fine
        ]
    )
    reports = {r.source_row: r for r in mapping.check_rows(sheet)}
    assert [reports[str(n)].ok for n in range(1, 7)] == [False, False, False, False, False, True]
    assert any("same_as_sku names no existing item" in p for p in reports["5"].problems)


# --- G01-19: editing needs reading ------------------------------------------------------------


def test_g01_19_a_holder_of_edit_without_read_cannot_open_the_edit_screens(
    designated: User,
    make_user: Callable[..., User],
    authority_for: Callable[..., Authority],
    password: str,
    paracetamol: Item,
) -> None:
    person = make_user("editor-only")
    identity.grant_capability(
        authority_for(designated), grantee=person, capability="catalogue.edit", reason="x"
    )
    client = sign_in_client(person, password)
    for path in (
        "/stock/items/new/",
        f"/stock/items/{paracetamol.pk}/edit/identity/",
        f"/stock/items/{paracetamol.pk}/edit/units/",
        f"/stock/items/{paracetamol.pk}/details/",
        f"/stock/items/{paracetamol.pk}/packs/new/",
        f"/stock/items/{paracetamol.pk}/batches/new/",
    ):
        response = client.get(path)
        assert response.status_code == 403, path
        assert b"Paracetamol" not in response.content


# --- V2, V3, V4, V6 (root gate round 2) ----------------------------------------------------------


@pytest.mark.parametrize(
    ("model", "fields", "missing"),
    [
        ("clinic_catalogue.item", {"sku": "SYN-1", "display_name": "SYN A"}, "sku_key"),
        (
            "clinic_catalogue.item",
            {"sku": "SYN-1", "sku_key": "syn-1", "display_name": "SYN A", "name_key": "syn a",
             "strength_key": "", "form_key": ""},
            None,
        ),
        ("clinic_inventory.batch", {"lot": "SYN-L"}, "lot_key"),
        ("clinic_inventory.location", {"code": "SYN-P", "name": "SYN P"}, "code_key"),
        ("clinic_catalogue.unitconversion", {"unit_label": "SYN strip"}, "unit_key"),
    ],
)  # fmt: skip
def test_v2_a_record_must_carry_every_derived_key_column(
    model: str, fields: dict[str, object], missing: str | None
) -> None:
    records = [{"model": model, "fields": fields}]
    if missing is None:
        check_fixture_records(records, source="x")
    else:
        with pytest.raises(ClinicError, match=missing):
            check_fixture_records(records, source="x")


def test_v2_an_item_without_its_keys_does_not_load_and_so_cannot_hide_a_duplicate(
    scratch_dir: Path, editor: Authority
) -> None:
    record: dict[str, object] = {
        "model": "clinic_catalogue.item",
        "pk": "44444444-4444-4444-4444-444444444444",
        "fields": {"sku": "SYN-1", "display_name": "SYN A", "base_unit": "tablet"},
    }
    with pytest.raises(CommandError, match="sku_key"):
        call_command("loaddata", _write(scratch_dir, [record]), database="migrator", verbosity=0)
    assert not Item.objects.using("migrator").exists()


def test_v3_a_fixture_never_overwrites_an_existing_row(scratch_dir: Path) -> None:
    # Created through the migrator connection, the one loaddata uses, so it is visible there.
    existing = Item.objects.using("migrator").create(
        sku="SYN-0001", display_name="SYN Paracetamol", strength_text="500 mg",
        dosage_form="tablet", base_unit="tablet",
    )  # fmt: skip
    Item.objects.using("migrator").filter(pk=existing.pk).update(
        units_frozen_at=existing.created_at
    )
    record: dict[str, object] = {
        "model": "clinic_catalogue.item",
        "pk": str(existing.pk),
        "fields": {
            "sku": "SYN-0001", "sku_key": "syn-0001", "display_name": "SYN Paracetamol",
            "name_key": "syn paracetamol", "strength_text": "500 mg", "strength_key": "500 mg",
            "dosage_form": "tablet", "form_key": "tablet", "base_unit": "capsule",
            "quantum": "1", "units_frozen_at": None, "version": 1, "is_active": True,
            "requires_batch": True, "requires_expiry": True, "generic_name": "",
            "manufacturer": "", "category": "", "created_at": "2026-01-01T00:00:00Z",
            "updated_at": "2026-01-01T00:00:00Z",
        },
    }  # fmt: skip
    with pytest.raises(CommandError, match="already exists"):
        call_command("loaddata", _write(scratch_dir, [record]), database="migrator", verbosity=0)
    stored = Item.objects.using("migrator").get(pk=existing.pk)
    assert stored.base_unit == "tablet" and stored.units_frozen_at is not None


@pytest.mark.serial
def test_v4_a_decimal_with_a_million_digits_is_refused_before_any_fraction_is_built(
    paracetamol: Item,
) -> None:
    from decimal import Decimal

    started = time.perf_counter()
    strip = paracetamol.conversions.get(unit_key="strip")
    digits = Decimal("1." + "1" * 300_000)
    with pytest.raises(ClinicError):
        catalogue.to_base_quantity(paracetamol, strip, digits)
    with pytest.raises(ClinicError):
        Quantity.of(digits, "tablet")
    with pytest.raises(ClinicError):
        Quantity.of(10**100_000, "tablet")
    assert time.perf_counter() - started < 1.0


def test_v6_every_item_form_keeps_the_loaded_version_after_a_conflict_or_an_error(
    editor: Authority, password: str, paracetamol: Item
) -> None:
    person = editor.user
    assert person is not None
    client = sign_in_client(person, password)
    stale = paracetamol.version
    catalogue.update_item_details(
        editor,
        paracetamol,
        generic_name="a",
        manufacturer="b",
        category="c",
        expected_version=stale,
    )
    cases = {
        f"/stock/items/{paracetamol.pk}/edit/identity/": {
            "sku": "SYN-0001", "display_name": "SYN Paracetamol", "strength_text": "500 mg",
            "dosage_form": "tablet",
        },
        f"/stock/items/{paracetamol.pk}/edit/units/": {"base_unit": "tablet", "quantum": "1"},
        f"/stock/items/{paracetamol.pk}/details/": {
            "generic_name": "mine", "manufacturer": "", "category": ""
        },
    }  # fmt: skip
    for url, body in cases.items():
        conflict = client.post(url, {**body, "version": str(stale)})
        assert conflict.status_code == 200, url
        token = re.search(r'name="version" value="(\d+)"', conflict.content.decode())
        assert token is not None and token.group(1) == str(stale), url
    # A validation error (not a conflict) also redraws with the version the person loaded.
    invalid = client.post(
        f"/stock/items/{paracetamol.pk}/edit/identity/",
        {
            "sku": "",
            "display_name": "",
            "strength_text": "",
            "dosage_form": "",
            "version": str(stale),
        },
    )
    token = re.search(r'name="version" value="(\d+)"', invalid.content.decode())
    assert invalid.status_code == 200 and token is not None and token.group(1) == str(stale)
