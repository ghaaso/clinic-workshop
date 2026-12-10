"""Exact units (T01): conversion, quantum, pack versions and frozen history."""

from collections.abc import Callable
from datetime import date
from decimal import Decimal

import pytest
from django.db import IntegrityError, transaction

from clinic.catalogue import services as catalogue
from clinic.catalogue.models import Item, UnitConversion
from clinic.identity.models import User
from clinic.identity.permissions import Authority
from clinic.shared.errors import ClinicError, ErrorCode

pytestmark = pytest.mark.django_db


def _pack(item: Item, label: str) -> UnitConversion:
    return item.conversions.filter(unit_key=label).order_by("-version").first()  # type: ignore[return-value]


def test_ten_packs_of_ten_units_are_exactly_one_hundred(paracetamol: Item) -> None:
    strip = _pack(paracetamol, "strip")
    quantity = catalogue.to_base_quantity(paracetamol, strip, "10")
    assert quantity.amount == Decimal("100")
    assert quantity.to_wire() == "100.000000" and quantity.unit == "tablet"


def test_the_base_unit_converts_to_itself_and_a_box_is_one_hundred(paracetamol: Item) -> None:
    base = _pack(paracetamol, "tablet")
    assert catalogue.to_base_quantity(paracetamol, base, "7").amount == 7
    box = _pack(paracetamol, "box")
    assert catalogue.to_base_quantity(paracetamol, box, "3").amount == 300


def test_a_partial_pack_that_is_whole_tablets_is_accepted(paracetamol: Item) -> None:
    assert catalogue.to_base_quantity(paracetamol, _pack(paracetamol, "strip"), "2.5").amount == 25


def test_a_quantity_that_would_be_a_fractional_tablet_is_refused_not_rounded(
    paracetamol: Item,
) -> None:
    with pytest.raises(ClinicError) as excinfo:
        catalogue.to_base_quantity(paracetamol, _pack(paracetamol, "strip"), "0.05")  # 0.5 tablet
    assert excinfo.value.code is ErrorCode.UNIT_PRECISION


@pytest.mark.parametrize("bad", [1.5, True, "1e1", "abc", "", None])
def test_floats_and_malformed_quantities_are_refused(paracetamol: Item, bad: object) -> None:
    with pytest.raises(ClinicError):
        catalogue.to_base_quantity(paracetamol, _pack(paracetamol, "strip"), bad)


def test_an_overflowing_conversion_is_out_of_range(paracetamol: Item) -> None:
    with pytest.raises(ClinicError) as excinfo:
        catalogue.to_base_quantity(paracetamol, _pack(paracetamol, "box"), "9999999999999")
    assert excinfo.value.code is ErrorCode.VALUE_OUT_OF_RANGE


def test_a_conversion_of_another_item_is_refused(editor: Authority, paracetamol: Item) -> None:
    other = catalogue.create_item(
        editor, sku="SYN-0002", display_name="SYN Ibuprofen", strength_text="200 mg",
        dosage_form="tablet", base_unit="tablet", quantum="1",
    )  # fmt: skip
    with pytest.raises(ClinicError):
        catalogue.to_base_quantity(other, _pack(paracetamol, "strip"), "1")


@pytest.mark.parametrize(
    ("units_per_pack", "code"),
    [
        ("1/3", ErrorCode.UNIT_PRECISION),  # not representable at six decimals
        ("0.5", ErrorCode.UNIT_PRECISION),  # half a tablet per pack
        ("1/2", ErrorCode.UNIT_PRECISION),
        ("2.0000001", ErrorCode.UNIT_PRECISION),  # seven decimals
        ("0", ErrorCode.INVALID_VALUE),
        ("-5", ErrorCode.INVALID_VALUE),
        ("1e2", ErrorCode.INVALID_VALUE),
        ("ten", ErrorCode.INVALID_VALUE),
        ("1/0", ErrorCode.INVALID_VALUE),
    ],
)
def test_invalid_or_nonrepresentable_pack_ratios_are_rejected_for_a_tablet(
    editor: Authority, units_per_pack: str, code: ErrorCode
) -> None:
    with pytest.raises(ClinicError) as excinfo:
        catalogue.create_item(
            editor, sku="SYN-9", display_name="SYN Probe", strength_text="1 mg",
            dosage_form="tablet", base_unit="tablet", quantum="1",
            pack_label="pack", units_per_pack=units_per_pack,
        )  # fmt: skip
    assert excinfo.value.code is code
    assert not Item.objects.filter(sku="SYN-9").exists()  # nothing half-created


def test_a_liquid_may_use_fractional_ratios_that_are_exact(editor: Authority) -> None:
    syrup = catalogue.create_item(
        editor, sku="SYN-S1", display_name="SYN Syrup", strength_text="5 mg/5 ml",
        dosage_form="syrup", base_unit="ml", quantum="0.25",
        pack_label="dose cup", units_per_pack="1/4",
    )  # fmt: skip
    cup = _pack(syrup, "dose cup")
    assert catalogue.to_base_quantity(syrup, cup, "3").amount == Decimal("0.75")
    with pytest.raises(ClinicError):  # 1/128 ml needs seven decimals
        catalogue.add_pack_version(
            editor,
            syrup,
            pack_label="drop",
            units_per_pack="1/128",
            effective_from=date(2026, 1, 1),
        )
    with pytest.raises(ClinicError):  # 1/8 ml is exact but not a whole 0.25 ml step
        catalogue.add_pack_version(
            editor, syrup, pack_label="drop", units_per_pack="1/8", effective_from=date(2026, 1, 1)
        )


def test_a_pack_change_is_a_new_version_and_history_is_untouched(
    editor: Authority, paracetamol: Item
) -> None:
    v1 = _pack(paracetamol, "strip")
    before = catalogue.to_base_quantity(paracetamol, v1, "10")  # a historical line's result
    v2 = catalogue.add_pack_version(
        editor, paracetamol, pack_label="Strip", units_per_pack="12",
        effective_from=date(2026, 6, 1),
    )  # fmt: skip
    assert (v1.version, v2.version) == (1, 2)
    assert catalogue.to_base_quantity(paracetamol, v2, "10").amount == 120
    v1.refresh_from_db()
    assert catalogue.to_base_quantity(paracetamol, v1, "10") == before
    assert (v1.numerator, v1.denominator) == (10, 1)


def test_the_same_size_is_not_a_new_version(editor: Authority, paracetamol: Item) -> None:
    with pytest.raises(ClinicError):
        catalogue.add_pack_version(
            editor, paracetamol, pack_label="strip", units_per_pack="10",
            effective_from=date(2026, 6, 1),
        )  # fmt: skip


def test_a_used_pack_version_can_never_change(editor: Authority, paracetamol: Item) -> None:
    v1 = _pack(paracetamol, "strip")
    catalogue.freeze_conversion(v1)
    v1.numerator = 12
    with pytest.raises(ClinicError):
        v1.save()
    v1.refresh_from_db()
    assert v1.numerator == 10 and v1.frozen_at is not None


def test_an_unused_pack_version_may_still_be_corrected(paracetamol: Item) -> None:
    v1 = _pack(paracetamol, "strip")
    v1.numerator = 12
    v1.save()
    v1.refresh_from_db()
    assert v1.numerator == 12


def test_using_a_pack_fixes_the_items_unit_quantum_and_identity(
    editor: Authority, paracetamol: Item
) -> None:
    catalogue.freeze_conversion(_pack(paracetamol, "strip"))
    paracetamol.refresh_from_db()
    assert paracetamol.units_frozen_at is not None
    with pytest.raises(ClinicError):
        catalogue.update_item_units(
            editor,
            paracetamol,
            base_unit="capsule",
            quantum="1",
            expected_version=paracetamol.version,
        )
    with pytest.raises(ClinicError):
        catalogue.update_item_identity(
            editor, paracetamol, sku="SYN-0001", display_name="SYN Paracetamol",
            strength_text="650 mg", dosage_form="tablet", expected_version=paracetamol.version,
        )  # fmt: skip
    paracetamol.refresh_from_db()
    assert (paracetamol.base_unit, paracetamol.strength_text) == ("tablet", "500 mg")


def test_an_unreferenced_item_may_change_its_unit_if_packs_still_hold(
    editor: Authority, paracetamol: Item
) -> None:
    updated = catalogue.update_item_units(
        editor, paracetamol, base_unit="Capsule", quantum="1", expected_version=paracetamol.version
    )
    assert updated.base_unit == "capsule"
    assert _pack(updated, "capsule").unit_label == "capsule"  # the base conversion follows
    with pytest.raises(ClinicError):  # quantum 3 would split a 10-pack into thirds
        catalogue.update_item_units(
            editor, updated, base_unit="capsule", quantum="3", expected_version=updated.version
        )


def test_two_people_editing_at_once_get_a_version_conflict(
    editor: Authority, paracetamol: Item
) -> None:
    stale = paracetamol.version
    catalogue.update_item_details(
        editor,
        paracetamol,
        generic_name="x",
        manufacturer="y",
        category="z",
        expected_version=stale,
    )
    with pytest.raises(ClinicError) as excinfo:
        catalogue.update_item_details(
            editor, paracetamol, generic_name="a", manufacturer="b", category="c",
            expected_version=stale,
        )  # fmt: skip
    assert excinfo.value.code is ErrorCode.VERSION_CONFLICT


def test_the_database_refuses_nonpositive_ratios_and_duplicate_versions(
    paracetamol: Item,
) -> None:
    with pytest.raises(IntegrityError), transaction.atomic():
        UnitConversion.objects.bulk_create(
            [UnitConversion(item=paracetamol, unit_label="bad", unit_key="bad", numerator=0,
                            denominator=1, effective_from=date(2026, 1, 1))]
        )  # fmt: skip
    with pytest.raises(IntegrityError), transaction.atomic():
        UnitConversion.objects.bulk_create(
            [UnitConversion(item=paracetamol, unit_label="strip", unit_key="strip", numerator=10,
                            denominator=1, version=1, effective_from=date(2026, 1, 1))]
        )  # fmt: skip


def test_a_barcode_is_unique_where_filled_and_blank_barcodes_may_repeat(
    paracetamol: Item,
) -> None:
    strip, box = _pack(paracetamol, "strip"), _pack(paracetamol, "box")
    strip.barcode = "SYN-BAR-1"
    strip.save()
    box.barcode = "SYN-BAR-1"
    with pytest.raises(IntegrityError), transaction.atomic():
        box.save()
    assert (
        _pack(paracetamol, "tablet").barcode == "" == box.__class__.objects.get(pk=box.pk).barcode
    )


def test_without_catalogue_edit_nothing_changes(
    make_user: Callable[..., User],
    authority_for: Callable[..., Authority],
    paracetamol: Item,
) -> None:
    clerk = authority_for(make_user("clerk"))
    with pytest.raises(ClinicError) as excinfo:
        catalogue.create_item(
            clerk, sku="SYN-X", display_name="SYN X", strength_text="", dosage_form="",
            base_unit="tablet", quantum="1",
        )  # fmt: skip
    assert excinfo.value.code is ErrorCode.FORBIDDEN
    assert not Item.objects.filter(sku="SYN-X").exists()
