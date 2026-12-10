"""Item identity (T01/T03): equal names with distinct strength stay separate; nothing merges."""

import pytest
from django.db import IntegrityError, transaction

from clinic.catalogue import services as catalogue
from clinic.catalogue.models import Item
from clinic.identity.permissions import Authority
from clinic.shared.errors import ClinicError

pytestmark = pytest.mark.django_db


def _make(editor: Authority, sku: str, name: str, strength: str, form: str = "tablet") -> Item:
    return catalogue.create_item(
        editor, sku=sku, display_name=name, strength_text=strength, dosage_form=form,
        base_unit="tablet", quantum="1",
    )  # fmt: skip


def test_equal_names_with_distinct_strength_are_separate_items(
    editor: Authority, paracetamol: Item
) -> None:
    other = _make(editor, "SYN-0003", "SYN Paracetamol", "250 mg")
    assert other.pk != paracetamol.pk
    assert Item.objects.filter(name_key="syn paracetamol").count() == 2
    assert catalogue.find_similar("syn   PARACETAMOL", exclude=other) == [paracetamol]


def test_the_same_name_strength_and_form_is_refused_whatever_the_spelling(
    editor: Authority, paracetamol: Item
) -> None:
    with pytest.raises(ClinicError) as excinfo:
        _make(editor, "SYN-0004", "  syn   PARACETAMOL ", "500  MG")
    assert "SYN-0001" in excinfo.value.message
    assert Item.objects.count() == 1


def test_a_different_form_is_a_different_item(editor: Authority, paracetamol: Item) -> None:
    _make(editor, "SYN-0005", "SYN Paracetamol", "500 mg", "capsule")
    assert Item.objects.count() == 2


def test_punctuation_and_spacing_in_strength_are_never_normalized_away(
    editor: Authority, paracetamol: Item
) -> None:
    close = _make(editor, "SYN-0006", "SYN Paracetamol", "500mg")  # not merged with "500 mg"
    assert close.strength_key == "500mg" and paracetamol.strength_key == "500 mg"


def test_codes_keep_leading_zeros_and_punctuation(editor: Authority) -> None:
    first = _make(editor, "SYN-007", "SYN A", "1 mg")
    second = _make(editor, "SYN-7", "SYN B", "1 mg")
    third = _make(editor, "SYN-07.", "SYN C", "1 mg")
    assert len({first.sku_key, second.sku_key, third.sku_key}) == 3
    assert first.sku == "SYN-007"  # the display value is kept exactly


def test_an_item_code_is_unique_ignoring_case_and_spaces(
    editor: Authority, paracetamol: Item
) -> None:
    with pytest.raises(ClinicError):
        _make(editor, " syn-0001 ", "SYN Different", "1 mg")


def test_the_database_enforces_identity_even_without_the_service(paracetamol: Item) -> None:
    with pytest.raises(IntegrityError), transaction.atomic():
        Item.objects.create(
            sku="SYN-RAW", display_name="syn paracetamol", strength_text="500 MG",
            dosage_form="Tablet", base_unit="tablet",
        )  # fmt: skip


def test_names_are_matched_not_merged_by_search_key(editor: Authority, paracetamol: Item) -> None:
    assert catalogue.find_similar("SYN Paracetamol 500 mg") == []  # strength is not the name


def test_unknown_units_and_quantums_are_refused(editor: Authority) -> None:
    for unit in ("", "9tablet", "tab/let", "x" * 40):
        with pytest.raises(ClinicError):
            catalogue.create_item(
                editor, sku="SYN-U", display_name="SYN U", strength_text="", dosage_form="",
                base_unit=unit, quantum="1",
            )  # fmt: skip
    for quantum in ("0", "-1", "0.0000001", "x", 0.5):
        with pytest.raises(ClinicError):
            catalogue.create_item(
                editor, sku="SYN-U", display_name="SYN U", strength_text="", dosage_form="",
                base_unit="tablet", quantum=quantum,
            )  # fmt: skip
    assert Item.objects.count() == 0


def test_creating_an_item_records_an_audit_event(editor: Authority, paracetamol: Item) -> None:
    from clinic.identity.models import IdentityEvent

    assert IdentityEvent.objects.filter(action="catalogue.item.create").count() == 1
    assert IdentityEvent.objects.filter(action="catalogue.pack.add").count() == 1
