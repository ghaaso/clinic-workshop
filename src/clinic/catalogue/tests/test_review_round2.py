"""Regression tests for the round-2 Opus refutation review (K = critical, J = major, others minor).

Stale instances stand in for concurrent editors: a second person's instance is loaded before
the first person's change commits, then used afterwards, exactly as two browser tabs would.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import date
from io import StringIO
from pathlib import Path

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import IntegrityError, transaction

from clinic.catalogue import mapping
from clinic.catalogue import services as catalogue
from clinic.catalogue.models import Item, UnitConversion
from clinic.identity import services as identity
from clinic.identity.models import IdentityEvent, User
from clinic.identity.permissions import Authority
from clinic.identity.testing import Clock, enrol, sign_in_client
from clinic.inventory import services as inventory
from clinic.shared.errors import ClinicError, ErrorCode
from clinic.shared.text import normalize_text
from clinic.ui.templatetags.ui_tags import count_fields

pytestmark = pytest.mark.django_db(databases=["default", "migrator"])


def test_k1_a_stale_full_save_cannot_unfreeze_an_item_a_batch_now_uses(
    editor: Authority, paracetamol: Item
) -> None:
    stale = Item.objects.get(pk=paracetamol.pk)  # the second person's tab, loaded before
    inventory.register_batch(
        editor, paracetamol, lot="SYN-K1", expiry_date=date(2027, 1, 31), expiry_precision="day"
    )
    assert Item.objects.get(pk=paracetamol.pk).units_frozen_at is not None
    stale.generic_name = "edited from a stale tab"
    stale.save()  # a full save from an instance that still believes the item is unfrozen
    assert Item.objects.get(pk=paracetamol.pk).units_frozen_at is not None
    with pytest.raises(ClinicError):  # and the unit is still fixed
        catalogue.update_item_units(
            editor, paracetamol, base_unit="capsule", quantum="1",
            expected_version=Item.objects.get(pk=paracetamol.pk).version,
        )  # fmt: skip
    stale.base_unit = "capsule"
    with pytest.raises(ClinicError):  # the guard reads the stored row, not the stale copy
        stale.save()
    assert Item.objects.get(pk=paracetamol.pk).base_unit == "tablet"


def test_k1_services_edit_a_fresh_locked_row_and_refresh_the_callers_instance(
    editor: Authority, paracetamol: Item
) -> None:
    stale = Item.objects.get(pk=paracetamol.pk)
    inventory.register_batch(
        editor, paracetamol, lot="SYN-K1B", expiry_date=date(2027, 1, 31), expiry_precision="day"
    )
    version = Item.objects.get(pk=paracetamol.pk).version
    catalogue.update_item_details(
        editor, stale, generic_name="g", manufacturer="m", category="c", expected_version=version
    )
    assert stale.units_frozen_at is not None and stale.generic_name == "g"  # refreshed
    assert Item.objects.get(pk=paracetamol.pk).units_frozen_at is not None


def test_k1_a_used_pack_version_is_checked_against_the_stored_row(
    editor: Authority, paracetamol: Item
) -> None:
    pack = paracetamol.conversions.get(unit_key="strip")
    stale = UnitConversion.objects.get(pk=pack.pk)
    catalogue.freeze_conversion(pack)
    stale.numerator = 12
    with pytest.raises(ClinicError):
        stale.save()
    stale.refresh_from_db()
    assert stale.numerator == 10 and stale.frozen_at is not None


def test_a_used_packs_barcode_is_fixed_too(paracetamol: Item) -> None:
    pack = paracetamol.conversions.get(unit_key="strip")
    pack.barcode = "SYN-BAR-7"
    pack.save()
    catalogue.freeze_conversion(pack)
    pack.barcode = "SYN-BAR-8"
    with pytest.raises(ClinicError):
        pack.save()


def test_j1_the_second_of_two_editors_gets_a_version_conflict_not_a_silent_overwrite(
    editor: Authority, paracetamol: Item
) -> None:
    first, second = (Item.objects.get(pk=paracetamol.pk) for _ in range(2))
    seen = first.version
    catalogue.update_item_identity(
        editor, first, sku="SYN-0001", display_name="SYN Paracetamol Brand A",
        strength_text="500 mg", dosage_form="tablet", expected_version=seen,
    )  # fmt: skip
    with pytest.raises(ClinicError) as excinfo:
        catalogue.update_item_identity(
            editor, second, sku="SYN-0001", display_name="SYN Other Name",
            strength_text="500 mg", dosage_form="tablet", expected_version=seen,
        )  # fmt: skip
    assert excinfo.value.code is ErrorCode.VERSION_CONFLICT
    assert Item.objects.get(pk=paracetamol.pk).display_name == "SYN Paracetamol Brand A"


def test_a_rename_of_the_display_name_keeps_the_old_values_in_the_audit_event(
    editor: Authority, paracetamol: Item
) -> None:
    catalogue.update_item_identity(
        editor, paracetamol, sku="SYN-0001", display_name="SYN Paracetamol B",
        strength_text="500 mg", dosage_form="tablet", expected_version=paracetamol.version,
    )  # fmt: skip
    event = IdentityEvent.objects.get(action="catalogue.item.update_identity")
    assert event.detail["before"]["display_name"] == "SYN Paracetamol"


def test_a_unit_name_that_collides_with_a_pack_is_a_clear_error_not_a_500(
    editor: Authority, paracetamol: Item
) -> None:
    with pytest.raises(ClinicError):
        catalogue.update_item_units(
            editor, paracetamol, base_unit="strip", quantum="1",
            expected_version=paracetamol.version,
        )  # fmt: skip
    assert Item.objects.get(pk=paracetamol.pk).base_unit == "tablet"


def test_j2_registering_a_conflicting_lot_locks_the_item_and_quarantines_the_second(
    editor: Authority, paracetamol: Item
) -> None:
    first = inventory.register_batch(
        editor, paracetamol, lot="SYN-J2", expiry_date=date(2027, 1, 1), expiry_precision="month"
    )
    second = inventory.register_batch(
        editor, paracetamol, lot="SYN-J2", expiry_date=date(2028, 1, 1), expiry_precision="month"
    )
    assert (first.provenance_status, second.provenance_status) == ("verified", "quarantined")


def test_the_quarantine_of_the_earlier_batch_is_a_recorded_open_decision(
    editor: Authority, paracetamol: Item
) -> None:
    """Only the newcomer is quarantined; the earlier batch stays verified (task record)."""
    first = inventory.register_batch(
        editor, paracetamol, lot="SYN-J2B", expiry_date=date(2027, 1, 31), expiry_precision="day"
    )
    inventory.register_batch(
        editor, paracetamol, lot="SYN-J2B", expiry_date=date(2027, 2, 28), expiry_precision="day"
    )
    first.refresh_from_db()
    assert first.provenance_status == "verified"


def _fixture(directory: Path, name: str, label: str = "SYN-P") -> Path:
    path = directory / name
    record = {
        "model": "clinic_inventory.location",
        "pk": "22222222-2222-2222-2222-222222222222",
        "fields": {"code": label, "name": "SYN Pharmacy", "kind": "usable", "is_active": True,
                   "code_key": label.casefold(), "created_at": "2026-01-01T00:00:00Z"},
    }  # fmt: skip
    path.write_text(json.dumps([record]), encoding="utf-8")
    return path


def test_j3_loaddata_accepts_only_the_path_of_a_synthetic_json_file(scratch_dir: Path) -> None:
    good = _fixture(scratch_dir, "synthetic_ok.json")
    call_command("loaddata", str(good), database="migrator", verbosity=0)
    for bad in ("-", "synthetic_ok", "synthetic_ok.json.gz", "sub/synthetic_ok.json", "nope.json"):
        with pytest.raises(CommandError):
            call_command("loaddata", bad, database="migrator", verbosity=0)
    with pytest.raises(CommandError):
        call_command("loaddata", str(good), database="migrator", format="xml", verbosity=0)


def test_j3_a_relative_name_cannot_be_redirected_to_another_copy(
    scratch_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fixture(scratch_dir, "synthetic_here.json", "Real Pharmacy")
    monkeypatch.chdir(scratch_dir)
    with pytest.raises(CommandError, match="not marked synthetic"):
        call_command("loaddata", "synthetic_here.json", database="migrator", verbosity=0)


def test_j3_names_and_manufacturers_in_fixtures_must_be_synthetic() -> None:
    from clinic.shared.synthetic import check_fixture_records

    for field in ("generic_name", "manufacturer", "category", "barcode"):
        with pytest.raises(ClinicError):
            check_fixture_records(
                [{"model": "clinic_catalogue.item", "fields": {field: "Real Pharma Ltd"}}],
                source="x",
            )


def test_j4_an_exception_grant_waits_until_the_person_chose_their_own_password(
    designated: User, authority_for: Callable[..., Authority], settings: object
) -> None:
    settings.CLINIC_SELF_APPROVAL_EXCEPTIONS = {"stock.adjust"}  # type: ignore[attr-defined]
    newcomer, _ = identity.create_user(
        authority_for(designated), username="syn-newcomer", full_name="SYN Newcomer"
    )
    with pytest.raises(ClinicError):
        identity.grant_capability(
            authority_for(designated), grantee=newcomer, capability="stock.adjust",
            reason="x", review_exception_note="small team",
        )  # fmt: skip


def test_n5_the_lock_does_not_reset_so_guesses_stay_capped_after_each_lock(
    make_user: Callable[..., User], frozen_clock: Clock, password: str
) -> None:
    # Since the identity follow-up (D01-23) wrong passwords pause the account from the source
    # that sent them (the sign-in throttle) instead of locking the account row, so the check is
    # now behavioural: the right password is refused from that source. The property under test,
    # that one failure after a pause pauses again at once, is unchanged.
    person = make_user("nurse")
    for _ in range(5):
        with pytest.raises(ClinicError):
            identity.authenticate_credentials("syn-nurse", "wrong", at=frozen_clock.now())
    frozen_clock.advance(minutes=16)  # the lock ended; one more failure locks again at once
    with pytest.raises(ClinicError):
        identity.authenticate_credentials("syn-nurse", "wrong", at=frozen_clock.now())
    with pytest.raises(ClinicError):
        identity.authenticate_credentials("syn-nurse", password, at=frozen_clock.now())
    frozen_clock.advance(minutes=16)
    assert identity.authenticate_credentials("syn-nurse", password, at=frozen_clock.now()) == person


def test_n5_the_maintainer_can_lift_a_lockout_from_the_console(
    make_user: Callable[..., User], frozen_clock: Clock, password: str
) -> None:
    make_user("owner-like")
    for _ in range(5):
        with pytest.raises(ClinicError):
            identity.authenticate_credentials("syn-owner-like", "wrong", at=frozen_clock.now())
    out = StringIO()
    call_command("unlock_account", "syn-owner-like", reason="locked out by guessing", stdout=out)
    assert "Lockout cleared" in out.getvalue()
    assert identity.authenticate_credentials("syn-owner-like", password, at=frozen_clock.now())
    event = IdentityEvent.objects.get(action="signin.unlock")
    assert event.actor is None and event.actor_label == identity.CONSOLE_ACTOR


def test_invisible_characters_do_not_split_one_name_into_two(
    editor: Authority, paracetamol: Item
) -> None:
    assert normalize_text("SYN Para​cetamol") == normalize_text("SYN Paracetamol")
    with pytest.raises(ClinicError):
        catalogue.create_item(
            editor, sku="SYN-ZW", display_name="SYN Para​cetamol", strength_text="500 mg",
            dosage_form="tablet", base_unit="tablet", quantum="1",
        )  # fmt: skip


def test_a_name_that_normalizes_beyond_its_column_is_refused_not_a_500(editor: Authority) -> None:
    with pytest.raises(ClinicError):
        catalogue.create_item(
            editor, sku="SYN-LONG", display_name="ß" * 160, strength_text="", dosage_form="",
            base_unit="tablet", quantum="1",
        )  # fmt: skip
    assert not Item.objects.filter(sku="SYN-LONG").exists()


def test_entered_quantities_must_be_positive_unless_the_caller_owns_the_sign(
    paracetamol: Item,
) -> None:
    strip = paracetamol.conversions.get(unit_key="strip")
    for bad in ("0", "-5"):
        with pytest.raises(ClinicError):
            catalogue.to_base_quantity(paracetamol, strip, bad)
    assert catalogue.to_base_quantity(paracetamol, strip, "-5", signed=True).amount == -50


def test_a_garbled_version_field_is_a_stale_edit_not_a_server_error(
    editor: Authority, password: str, paracetamol: Item
) -> None:
    person = editor.user
    assert person is not None
    client = sign_in_client(person, password)
    response = client.post(
        f"/stock/items/{paracetamol.pk}/details/",
        {"generic_name": "x", "manufacturer": "", "category": "", "version": "abc"},
    )
    assert response.status_code == 200 and b"Someone else changed this item" in response.content


def test_the_settings_screen_commits_name_location_and_event_together(
    configurer: Authority, password: str, frozen_clock: Clock
) -> None:
    person = configurer.user
    assert person is not None
    enrol(person, frozen_clock.now())
    client = sign_in_client(person, password, frozen_clock)
    bad = client.post(
        "/settings/clinic/",
        {"clinic_name": "SYN Renamed", "location_code": "HOLD", "location_name": "SYN x"},
    )
    assert bad.status_code == 200  # HOLD is reserved, so the whole save is refused
    from clinic.operations import config

    assert config.current().clinic_name == "SYN Clinic"  # the rename did not commit alone


def test_the_field_counter_cannot_be_evaded_by_case_or_lookalike_attributes() -> None:
    html = (
        '<INPUT name="a"><input value="type=hidden" name="b">'
        '<input data-type="button" name="c"><input type="HIDDEN" name="d">'
    )
    assert count_fields(html) == 3


def test_mapping_checks_skus_case_insensitively_and_survives_short_rows() -> None:
    header = ",".join(mapping.COLUMNS)
    row = "{n},SYN {n},,,,{sku},SYN {n},,,tablet,1,,,none,,new,,SYN R,"
    sheet = "\n".join(
        [header, row.format(n=1, sku="SYN-A"), row.format(n=2, sku="syn-a"), "3,SYN short"]
    )
    first, second, short = mapping.check_rows(sheet)
    assert first.ok and any("already used" in p for p in second.problems)
    assert any("decision must be" in p for p in short.problems)


def test_the_database_still_refuses_a_second_item_unit_name_collision(paracetamol: Item) -> None:
    with pytest.raises(IntegrityError), transaction.atomic():
        UnitConversion.objects.create(
            item=paracetamol, unit_label="Strip", numerator=5, denominator=1,
            effective_from=date(2026, 1, 1),
        )  # fmt: skip
