"""Batches and locations (T03): lot ambiguity, month-only expiry, held stock, one location each."""

from datetime import date
from typing import Any

import pytest
from django.conf import settings
from django.db import IntegrityError, transaction
from django.test import override_settings

from clinic.catalogue.models import Item
from clinic.identity.permissions import Authority
from clinic.inventory import services as inventory
from clinic.inventory.models import Batch, Location
from clinic.shared.errors import ClinicError
from clinic.shared.money import Currency

pytestmark = pytest.mark.django_db


def _register(
    editor: Authority, item: Item, lot: str, expiry: date | None, precision: str
) -> Batch:
    return inventory.register_batch(
        editor, item, lot=lot, expiry_date=expiry, expiry_precision=precision
    )


def test_a_known_lot_with_a_printed_day_is_verified_and_usable_through_that_day(
    editor: Authority, paracetamol: Item
) -> None:
    batch = _register(editor, paracetamol, "SYN-A", date(2027, 12, 31), "day")
    assert batch.provenance_status == "verified"
    assert inventory.batch_eligibility(batch, date(2027, 12, 31)).usable
    assert not inventory.batch_eligibility(batch, date(2028, 1, 1)).usable
    assert inventory.batch_eligibility(batch, date(2028, 1, 1)).reason == "expired"


def test_month_only_expiry_keeps_its_precision_and_ends_at_the_start_of_the_month(
    editor: Authority, paracetamol: Item
) -> None:
    batch = _register(editor, paracetamol, "SYN-M", date(2027, 12, 1), "month")
    assert inventory.expiry_text(batch) == "2027-12 (month only)"  # no guessed day shown
    assert inventory.batch_eligibility(batch, date(2027, 11, 30)).usable
    assert not inventory.batch_eligibility(batch, date(2027, 12, 1)).usable


def test_unknown_expiry_or_unknown_lot_is_held_not_issuable(
    editor: Authority, paracetamol: Item
) -> None:
    no_expiry = _register(editor, paracetamol, "SYN-U", None, "unknown")
    no_lot = _register(editor, paracetamol, "", date(2027, 1, 1), "day")
    for batch in (no_expiry, no_lot):
        assert batch.provenance_status == "unverified"
        result = inventory.batch_eligibility(batch, date(2026, 1, 1))
        assert not result.usable and result.reason.startswith("held")
    assert inventory.expiry_text(no_expiry) == "unknown"


def test_several_batches_with_no_lot_may_exist(editor: Authority, paracetamol: Item) -> None:
    _register(editor, paracetamol, "", date(2027, 1, 1), "day")
    _register(editor, paracetamol, "", date(2027, 2, 1), "day")
    assert Batch.objects.filter(item=paracetamol, lot_key="").count() == 2


def test_the_same_lot_with_a_conflicting_expiry_is_quarantined_not_merged(
    editor: Authority, paracetamol: Item
) -> None:
    first = _register(editor, paracetamol, "SYN-B", date(2027, 6, 30), "day")
    second = _register(editor, paracetamol, " syn-b ", date(2027, 9, 30), "day")
    assert first.provenance_status == "verified" and first.pk != second.pk
    assert second.provenance_status == "quarantined" and "different expiry" in second.conflict_note
    result = inventory.batch_eligibility(second, date(2026, 1, 1))
    assert not result.usable and result.reason.startswith("quarantined")


def test_the_same_lot_and_expiry_twice_is_one_identity(
    editor: Authority, paracetamol: Item
) -> None:
    _register(editor, paracetamol, "SYN-C", date(2027, 6, 30), "day")
    with pytest.raises(ClinicError):
        _register(editor, paracetamol, "syn-c", date(2027, 6, 30), "day")
    assert Batch.objects.filter(item=paracetamol, lot_key="syn-c").count() == 1


def test_one_lot_name_can_belong_to_two_different_items(
    editor: Authority, paracetamol: Item
) -> None:
    from clinic.catalogue import services as catalogue

    other = catalogue.create_item(
        editor, sku="SYN-0002", display_name="SYN Ibuprofen", strength_text="200 mg",
        dosage_form="tablet", base_unit="tablet", quantum="1",
    )  # fmt: skip
    _register(editor, paracetamol, "SYN-D", date(2027, 1, 31), "day")
    _register(editor, other, "SYN-D", date(2027, 1, 31), "day")
    assert Batch.objects.filter(lot_key="syn-d").count() == 2


def test_registering_a_batch_fixes_the_items_units(editor: Authority, paracetamol: Item) -> None:
    assert paracetamol.units_frozen_at is None
    _register(editor, paracetamol, "SYN-E", date(2027, 1, 31), "day")
    paracetamol.refresh_from_db()
    assert paracetamol.units_frozen_at is not None


def test_an_inactive_item_has_no_usable_batch(editor: Authority, paracetamol: Item) -> None:
    batch = _register(editor, paracetamol, "SYN-F", date(2027, 1, 31), "day")
    paracetamol.is_active = False
    paracetamol.save()
    batch.refresh_from_db()
    assert not inventory.batch_eligibility(batch, date(2026, 1, 1)).usable


@pytest.mark.parametrize(
    ("precision", "year", "month", "day", "expected"),
    [
        ("day", 2027, 2, 28, date(2027, 2, 28)),
        ("month", 2027, 2, None, date(2027, 2, 1)),
        ("unknown", None, None, None, None),
    ],
)
def test_expiry_input_becomes_the_stored_date_without_guessing(
    precision: str, year: int | None, month: int | None, day: int | None, expected: date | None
) -> None:
    assert inventory.expiry_from_input(precision, year, month, day) == expected


@pytest.mark.parametrize(
    ("precision", "year", "month", "day"),
    [("day", 2027, 2, 30), ("day", 2027, 13, 1), ("day", 2027, 2, None), ("month", None, 2, None),
     ("weekly", 2027, 2, 1)],
)  # fmt: skip
def test_impossible_expiry_input_is_refused(
    precision: str, year: int | None, month: int | None, day: int | None
) -> None:
    with pytest.raises(ClinicError):
        inventory.expiry_from_input(precision, year, month, day)


def test_the_database_refuses_inconsistent_batches(paracetamol: Item) -> None:
    day5 = date(2027, 1, 5)
    bad_rows: list[dict[str, Any]] = [
        {"expiry_date": None, "expiry_precision": "day", "provenance_status": "unverified"},
        {"expiry_date": day5, "expiry_precision": "month", "provenance_status": "verified"},
        {"expiry_date": day5, "expiry_precision": "unknown", "provenance_status": "verified"},
        {"expiry_date": None, "expiry_precision": "unknown", "provenance_status": "verified"},
    ]
    for row in bad_rows:
        with pytest.raises(IntegrityError), transaction.atomic():
            Batch.objects.create(item=paracetamol, lot="SYN-Z", **row)


def test_the_hold_location_is_seeded_once_and_no_usable_one_is_guessed() -> None:
    assert list(Location.objects.values_list("code", "kind")) == [("HOLD", "hold")]
    assert inventory.pharmacy_location() is None


def test_the_clinic_configures_one_pharmacy_location_and_can_rename_it(
    configurer: Authority,
) -> None:
    created = inventory.configure_pharmacy_location(
        configurer, code="SYN-PHARM", name="SYN Pharmacy"
    )
    renamed = inventory.configure_pharmacy_location(
        configurer, code="SYN-PHARM2", name="SYN Pharmacy 2"
    )
    assert created.pk == renamed.pk
    assert Location.objects.filter(kind="usable").count() == 1


def test_hold_is_reserved_and_a_second_active_location_of_a_kind_is_refused(
    configurer: Authority,
) -> None:
    with pytest.raises(ClinicError):
        inventory.configure_pharmacy_location(configurer, code="hold", name="SYN x")
    inventory.configure_pharmacy_location(configurer, code="SYN-P", name="SYN P")
    with pytest.raises(IntegrityError), transaction.atomic():
        Location.objects.create(code="SYN-Q", name="SYN Q", kind="usable")
    with pytest.raises(IntegrityError), transaction.atomic():
        Location.objects.create(code="SYN-H2", name="SYN H2", kind="hold")


def test_locations_need_the_configure_capability(editor: Authority) -> None:
    with pytest.raises(ClinicError):
        inventory.configure_pharmacy_location(editor, code="SYN-P", name="SYN P")


def test_clinic_config_is_one_row_that_must_match_the_running_settings(
    configurer: Authority,
) -> None:
    from clinic.operations import config
    from clinic.operations.models import ClinicConfig

    row = config.current()
    assert (row.time_zone, row.currency_code) == (settings.TIME_ZONE, settings.CLINIC_CURRENCY.code)
    assert config.current().pk == row.pk and ClinicConfig.objects.count() == 1
    assert config.rename_clinic(configurer, "  SYN   Clinic Two ").clinic_name == "SYN Clinic Two"
    with pytest.raises(IntegrityError), transaction.atomic():
        ClinicConfig.objects.create(
            clinic_name="x", time_zone="UTC", currency_code="LCU", currency_exponent=2
        )
    # S02: the stored currency and time zone are fixed by a trigger, so a mismatch can only
    # come from the running settings changing underneath the stored row.
    with pytest.raises(IntegrityError, match="never change"), transaction.atomic():
        ClinicConfig.objects.update(currency_code="PKR")
    with (
        override_settings(CLINIC_CURRENCY=Currency("PKR", 2)),
        pytest.raises(ClinicError, match="differs from the running settings"),
    ):
        config.current()
