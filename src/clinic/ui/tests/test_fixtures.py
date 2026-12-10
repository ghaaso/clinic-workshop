"""The versioned synthetic UI fixture is replayed against the real services, case by case.

The expected values in the JSON were written by hand; if the code and the fixture disagree, one
of them is wrong and the UI track would prototype against it.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from clinic.catalogue import services as catalogue
from clinic.catalogue.models import Item
from clinic.identity import services as identity
from clinic.identity.models import User
from clinic.identity.permissions import Authority
from clinic.identity.testing import sign_in_client
from clinic.inventory import services as inventory
from clinic.inventory.models import Batch
from clinic.shared.errors import ClinicError
from clinic.shared.synthetic import FIXTURE_FILE_PATTERN, check_fixture_records
from clinic.shared.text import normalize_text

pytestmark = pytest.mark.django_db

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "synthetic_ui_catalogue_v1.json"


@pytest.fixture(scope="module")
def data() -> dict[str, Any]:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))  # type: ignore[no-any-return]


@pytest.fixture
def loaded(editor: Authority, data: dict[str, Any]) -> dict[str, Item]:
    items: dict[str, Item] = {}
    for spec in data["item_identity"]["items"]:
        item = catalogue.create_item(
            editor, sku=spec["sku"], display_name=spec["display_name"],
            strength_text=spec["strength_text"], dosage_form=spec["dosage_form"],
            base_unit=spec["base_unit"], quantum=spec["quantum"],
        )  # fmt: skip
        for pack in spec["packs"]:
            catalogue.add_pack_version(
                editor, item, pack_label=pack["label"], units_per_pack=pack["units_per_pack"],
                effective_from=date(2026, 1, 1),
            )  # fmt: skip
        items[spec["sku"]] = item
    return items


def _conversion(item: Item, label: str, version: int | None = None):  # type: ignore[no-untyped-def]
    found = item.conversions.filter(unit_key=label)
    return found.get(version=version) if version else found.order_by("-version").first()


def test_the_fixture_is_named_versioned_and_entirely_synthetic(data: dict[str, Any]) -> None:
    assert FIXTURE_FILE_PATTERN.fullmatch(FIXTURE.name)
    assert data["status"] == "SYNTHETIC" and data["fixture_version"] == "1.0.0"
    skus = [spec["sku"] for spec in data["item_identity"]["items"]]
    names = [spec["display_name"] for spec in data["item_identity"]["items"]]
    records = [
        {
            "model": "clinic_catalogue.item",
            "fields": {
                "sku": sku, "sku_key": normalize_text(sku),
                "display_name": name, "name_key": normalize_text(name),
                "strength_key": "", "form_key": "",
            },
        }
        for sku, name in zip(skus, names, strict=True)
    ]  # fmt: skip
    check_fixture_records(records, source=FIXTURE.name)
    for entry in data["expiry_precision"]:
        assert entry["lot"] == "" or entry["lot"].startswith("SYN-")


def test_item_identity_cases_are_separate_items(
    data: dict[str, Any], loaded: dict[str, Item]
) -> None:
    assert (
        len({item.pk for item in loaded.values()}) == data["item_identity"]["distinct_identities"]
    )
    assert Item.objects.count() == 4


def test_ambiguous_match_cases(data: dict[str, Any], loaded: dict[str, Item]) -> None:
    for case in data["ambiguous_matches"]:
        found = [item.sku for item in catalogue.find_similar(case["entered_name"])]
        assert sorted(found) == sorted(case["expected_existing_skus"]), case


def test_refused_duplicates(
    editor: Authority, data: dict[str, Any], loaded: dict[str, Item]
) -> None:
    for case in data["refused_duplicates"]:
        with pytest.raises(ClinicError) as excinfo:
            catalogue.create_item(
                editor, sku=case["sku"], display_name=case["display_name"],
                strength_text=case["strength_text"], dosage_form=case["dosage_form"],
                base_unit="tablet", quantum="1",
            )  # fmt: skip
        assert excinfo.value.code.value == case["expected_code"]
        assert case["expected_message_contains"] in excinfo.value.message


def test_pack_conversion_cases(data: dict[str, Any], loaded: dict[str, Item]) -> None:
    for case in data["pack_conversion"]["cases"]:
        item = loaded[case["sku"]]
        conversion = _conversion(item, case["pack"])
        if "expected_code" in case:
            with pytest.raises(ClinicError) as excinfo:
                catalogue.to_base_quantity(item, conversion, case["entered"])
            assert excinfo.value.code.value == case["expected_code"], case
        else:
            quantity = catalogue.to_base_quantity(item, conversion, case["entered"])
            assert quantity.to_wire() == case["expected_base"] and quantity.unit == case["unit"]


def test_refused_pack_sizes(
    editor: Authority, data: dict[str, Any], loaded: dict[str, Item]
) -> None:
    for case in data["pack_conversion"]["refused_pack_sizes"]:
        with pytest.raises(ClinicError) as excinfo:
            catalogue.add_pack_version(
                editor, loaded[case["sku"]], pack_label=case["pack"],
                units_per_pack=case["units_per_pack"], effective_from=date(2026, 1, 1),
            )  # fmt: skip
        assert excinfo.value.code.value == case["expected_code"], case


def test_a_pack_version_change_leaves_the_earlier_version_as_it_was(
    editor: Authority, data: dict[str, Any], loaded: dict[str, Item]
) -> None:
    spec = data["pack_conversion"]["pack_version_change"]
    item = loaded[spec["sku"]]
    catalogue.add_pack_version(
        editor, item, pack_label=spec["pack"],
        units_per_pack=spec["versions"][1]["units_per_pack"], effective_from=date(2026, 6, 1),
    )  # fmt: skip
    for version, expected in spec["expected_base_by_version"].items():
        conversion = _conversion(item, spec["pack"], int(version))
        assert catalogue.to_base_quantity(item, conversion, spec["entered"]).to_wire() == expected


def test_expiry_precision_cases(
    editor: Authority, data: dict[str, Any], loaded: dict[str, Item]
) -> None:
    item = loaded["SYN-1001"]
    for case in data["expiry_precision"]:
        printed = case["printed"]
        precision = case["precision"]
        stored = date.fromisoformat(case["stored_date"]) if case["stored_date"] else None
        if precision == "month":
            year, month = (int(part) for part in printed.split("-"))
            assert inventory.expiry_from_input("month", year, month, None) == stored
        batch = inventory.register_batch(
            editor, item, lot=case["lot"], expiry_date=stored, expiry_precision=precision
        )
        assert batch.provenance_status == case["provenance"], case
        assert inventory.expiry_text(batch) == case["display"], case
        for check in case["checks"]:
            result = inventory.batch_eligibility(batch, date.fromisoformat(check["on"]))
            assert (result.usable, result.reason) == (check["usable"], check["reason"]), (
                case,
                check,
            )


def test_lot_conflict_case(
    editor: Authority, data: dict[str, Any], loaded: dict[str, Item]
) -> None:
    spec = data["lot_conflict"]
    item = loaded["SYN-1002"]

    def register(entry: dict[str, str]) -> Batch:
        return inventory.register_batch(
            editor, item, lot=entry["lot"], expiry_date=date.fromisoformat(entry["expiry"]),
            expiry_precision=entry["precision"],
        )  # fmt: skip

    assert register(spec["first"]).provenance_status == spec["first"]["expected_provenance"]
    second = register(spec["second"])
    assert second.provenance_status == spec["second"]["expected_provenance"]
    assert (
        inventory.batch_eligibility(second, date(2026, 1, 1)).reason
        == spec["second"]["expected_reason"]
    )
    with pytest.raises(ClinicError, match=spec["same_again"]["expected_error"]):
        register(spec["same_again"])


def test_unavailable_actions_appear_as_the_fixture_says(
    data: dict[str, Any],
    loaded: dict[str, Item],
    designated: User,
    password: str,
    make_user: Callable[..., User],
    authority_for: Callable[..., Authority],
) -> None:
    reader = make_user("reader")
    identity.apply_bundle(authority_for(designated), grantee=reader, bundle="counter", reason="x")
    client = sign_in_client(reader, password)
    by_action = {entry["action"]: entry for entry in data["unavailable_actions"]}
    stock = client.get("/stock/").content.decode()
    assert by_action["Add item"]["text"] in stock
    assert "/stock/batches/export.csv" not in stock  # the export link is not shown
    item = loaded["SYN-1001"]
    Batch.objects.create(
        item=item, lot="SYN-LOT-Z", expiry_date=date(2027, 1, 31),
        expiry_precision="day", provenance_status="verified",
    )  # fmt: skip
    catalogue.freeze_item_units(item)
    detail = client.get(f"/stock/items/{item.pk}/").content.decode()
    assert by_action["On-hand and available"]["text"] in detail
    in_use = by_action["Change code, strength, form, stock unit or smallest step"]
    assert in_use["text"] in detail
