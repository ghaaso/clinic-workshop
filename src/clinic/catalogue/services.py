"""Catalogue commands and the exact unit arithmetic.

Quantities are never rounded: a conversion must be exact at six decimals and must land on a
whole number of the item's quantum, otherwise it is refused (UNIT_PRECISION). The arithmetic
itself is the shared kernel's (``clinic.shared.quantity``); this module decides which ratios
and quantities are allowed for an item.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date, datetime
from decimal import Decimal
from fractions import Fraction
from typing import Final

from django.db import IntegrityError, transaction

from clinic.catalogue.models import Item, UnitConversion, valid_unit_code
from clinic.identity import services as identity
from clinic.identity.permissions import Authority
from clinic.shared import clock
from clinic.shared.errors import ClinicError, ErrorCode
from clinic.shared.quantity import SCALE, Quantity, convert_exactly, exact_decimal, to_stored_scale
from clinic.shared.text import normalize_text

MAX_RATIO_TEXT: Final = 40  # characters; checked before any Fraction or Decimal work
MAX_TERM: Final = 2_000_000_000  # PostgreSQL integer range for the stored numerator and denominator
_FRACTION_TEXT: Final = re.compile(r"(\d{1,10})\s*/\s*(\d{1,10})")


def _invalid(message: str, **field_errors: str) -> ClinicError:
    return ClinicError(
        ErrorCode.INVALID_VALUE,
        message,
        field_errors={key: [value] for key, value in field_errors.items()},
    )


# --- exact ratios -----------------------------------------------------------------------------


def parse_ratio(text: str) -> Fraction:
    """Base units in one entered unit, written as a decimal ("10", "2.5") or a fraction
    ("1/3"). The text is parsed exactly; nothing is rounded here."""
    cleaned = text.strip()
    if len(cleaned) > MAX_RATIO_TEXT:
        raise _invalid(
            f"Write the size in at most {MAX_RATIO_TEXT} characters.",
            units_per_pack="Too long.",
        )
    match = _FRACTION_TEXT.fullmatch(cleaned)
    if match:
        numerator, denominator = int(match[1]), int(match[2])
        if denominator == 0:
            raise _invalid(
                "The denominator cannot be zero.", units_per_pack="Use a non-zero denominator."
            )
        return Fraction(numerator, denominator)
    try:
        value = exact_decimal(cleaned, what="Units per pack")
    except ClinicError as error:
        raise _invalid(error.message, units_per_pack=error.message) from None
    return Fraction(value)


def require_valid_ratio(ratio: Fraction, quantum: Decimal, base_unit: str) -> Fraction:
    """Reject a ratio that cannot be held exactly: not positive, not exact at six decimals,
    or not a whole number of quantum steps per entered unit (a fractional tablet)."""
    if ratio <= 0:
        raise _invalid("One pack must hold a positive amount.", units_per_pack="Must be positive.")
    if ratio.numerator > MAX_TERM or ratio.denominator > MAX_TERM:
        raise ClinicError(
            ErrorCode.VALUE_OUT_OF_RANGE,
            "That ratio is outside the stored range.",
            field_errors={"units_per_pack": ["Too large or too precise."]},
        )
    scaled = ratio * 10**SCALE
    if scaled.denominator != 1:
        raise ClinicError(
            ErrorCode.UNIT_PRECISION,
            "That ratio cannot be represented exactly in this item's stock unit.",
            field_errors={
                "units_per_pack": [f"Use a ratio exact to {SCALE} decimal places, not {ratio}."]
            },
            suggested_next_action="Choose a ratio such as 10, 2.5 or 1/4.",
        )
    steps = ratio / Fraction(quantum)
    if steps.denominator != 1:
        raise ClinicError(
            ErrorCode.UNIT_PRECISION,
            f"One pack would hold a fraction of the smallest {base_unit} step "
            f"({quantum.normalize():f}).",
            field_errors={
                "units_per_pack": [
                    f"One pack must be a whole number of {quantum.normalize():f} {base_unit}."
                ]
            },
            suggested_next_action="Check the pack size or the item's smallest step.",
        )
    return ratio


def require_valid_quantum(quantum: object) -> Decimal:
    try:
        value = to_stored_scale(exact_decimal(quantum, what="Smallest step"), what="Smallest step")
    except ClinicError as error:
        raise _invalid(error.message, quantum=error.message) from None
    if value <= 0:
        raise _invalid("The smallest step must be positive.", quantum="Must be positive.")
    return value


def require_valid_unit(code: str) -> str:
    cleaned = code.strip().casefold()
    if not valid_unit_code(cleaned):
        raise _invalid(
            "Units are 1 to 32 characters starting with a letter (letters, digits, space, dash, "
            "underscore).",
            base_unit="Use a unit such as tablet, vial or ml.",
        )
    return cleaned


def to_base_quantity(
    item: Item, conversion: UnitConversion, entered: object, *, signed: bool = False
) -> Quantity:
    """Entered quantity in the conversion's unit as an exact quantity of the item's base unit.

    10 packs at 1 pack = 10 tablets is exactly 100 tablets. The server does the conversion;
    a client-supplied total is never accepted. A result that is not a whole number of the
    item's quantum is refused, never rounded. An entered quantity is positive; a caller that
    converts a signed delta (a correction) passes ``signed=True`` and owns the sign rule.
    """
    if conversion.item_id != item.pk:
        raise _invalid("That unit belongs to a different item.")
    quantity = convert_exactly(
        entered, conversion.numerator, conversion.denominator, unit=item.base_unit
    )
    if not signed and quantity.amount <= 0:
        raise _invalid("Enter a quantity greater than zero.", entered="Must be positive.")
    return quantity.require_multiple_of(item.quantum)


# --- freezing ---------------------------------------------------------------------------------


def freeze_item_units(item: Item, *, at: datetime | None = None) -> None:
    """Fix the item's base unit, quantum and identity text from now on (idempotent)."""
    moment = at or clock.now()
    # A conditional update on the stored row: it does not depend on, or overwrite, whatever a
    # stale in-memory instance believes, and a full save never writes the marker.
    Item.objects.filter(pk=item.pk, units_frozen_at__isnull=True).update(units_frozen_at=moment)
    item.refresh_from_db(fields=["units_frozen_at"])


def freeze_conversion(conversion: UnitConversion, *, at: datetime | None = None) -> None:
    """Called when a line first uses this pack version (S03 onward): it never changes again,
    and neither does its item's base unit."""
    moment = at or clock.now()
    frozen = UnitConversion.objects.filter(
        pk=conversion.pk, frozen_at__isnull=False, item__units_frozen_at__isnull=False
    )
    if frozen.exists():
        # Frozen for good (a trigger refuses unfreezing): no item lock to take. Taking one anyway
        # deadlocked a pack issue with a reversal or bill entry of the same item (S04 gate,
        # G04-03).
        conversion.refresh_from_db(fields=["frozen_at"])
        return
    with transaction.atomic():
        # FOR NO KEY UPDATE: an item edit's FOR UPDATE still waits for it, while another stock
        # writer's foreign-key FOR KEY SHARE on the item row does not (S04 gate, G04-03).
        Item.objects.select_for_update(no_key=True).get(pk=conversion.item_id)
        UnitConversion.objects.filter(pk=conversion.pk, frozen_at__isnull=True).update(
            frozen_at=moment
        )
        conversion.refresh_from_db(fields=["frozen_at"])
        freeze_item_units(conversion.item, at=moment)


# --- items ------------------------------------------------------------------------------------


def find_similar(display_name: str, *, exclude: Item | None = None) -> list[Item]:
    """Items with the same name (any strength or form): shown as an ambiguity warning, never
    merged or blocked."""
    matches = Item.objects.filter(name_key=normalize_text(display_name))
    if exclude is not None:
        matches = matches.exclude(pk=exclude.pk)
    return list(matches.order_by("strength_key", "form_key", "id"))


def _identity_taken(item: Item | None, name: str, strength: str, form: str) -> Item | None:
    found = Item.objects.filter(
        name_key=normalize_text(name),
        strength_key=normalize_text(strength),
        form_key=normalize_text(form),
    )
    if item is not None:
        found = found.exclude(pk=item.pk)
    return found.first()


def _check_identity_free(item: Item | None, sku: str, name: str, strength: str, form: str) -> None:
    clash = _identity_taken(item, name, strength, form)
    if clash is not None:
        raise _invalid(
            f"An item with the same name, strength and form already exists ({clash.sku}).",
            display_name="Same name, strength and form as an existing item.",
        )
    sku_clash = Item.objects.filter(sku_key=normalize_text(sku))
    if item is not None:
        sku_clash = sku_clash.exclude(pk=item.pk)
    if sku_clash.exists():
        raise _invalid("That item code is already used.", sku="Already used.")


def create_item(
    authority: Authority,
    *,
    sku: str,
    display_name: str,
    strength_text: str,
    dosage_form: str,
    base_unit: str,
    quantum: object,
    pack_label: str = "",
    units_per_pack: str = "",
    effective_from: date | None = None,
) -> Item:
    """Create an item with its base-unit conversion (1 = 1) and, if given, its first pack."""
    authority.require("catalogue.edit")
    if not sku.strip():
        raise _invalid("Enter the item code.", sku="Required.")
    if not display_name.strip():
        raise _invalid("Enter the medicine name.", display_name="Required.")
    unit = require_valid_unit(base_unit)
    step = require_valid_quantum(quantum)
    ratio: Fraction | None = None
    if pack_label.strip():
        ratio = require_valid_ratio(parse_ratio(units_per_pack), step, unit)
    elif units_per_pack.strip():
        raise _invalid("Name the pack, or leave the pack size empty.", pack_label="Required.")
    _check_identity_free(None, sku, display_name, strength_text, dosage_form)
    start = effective_from or clock.local_date()
    try:
        with transaction.atomic():
            item = Item.objects.create(
                sku=sku,
                display_name=" ".join(display_name.split()),
                strength_text=" ".join(strength_text.split()),
                dosage_form=" ".join(dosage_form.split()),
                base_unit=unit,
                quantum=step,
            )
            UnitConversion.objects.create(
                item=item, unit_label=unit, numerator=1, denominator=1, effective_from=start
            )
            if ratio is not None:
                _check_pack_label(item, pack_label)
                UnitConversion.objects.create(
                    item=item,
                    unit_label=pack_label,
                    numerator=ratio.numerator,
                    denominator=ratio.denominator,
                    effective_from=start,
                )
            identity.record_event(
                "catalogue.item.create",
                actor=authority.user,
                detail={"item": str(item.pk), "sku": item.sku},
                at=authority.at,
            )
    except IntegrityError:
        raise _invalid(
            "That item already exists (same code, or same name, strength and form)."
        ) from None
    return item


def _check_pack_label(item: Item, label: str) -> str:
    cleaned = " ".join(label.split())
    if not cleaned or len(cleaned) > 32:
        raise _invalid("Name the pack in up to 32 characters.", pack_label="Required.")
    if normalize_text(cleaned) == normalize_text(item.base_unit):
        raise _invalid(
            "That name is the base unit; choose a pack name.", pack_label="Already the base unit."
        )
    return cleaned


@contextmanager
def _locked_item(item: Item, expected_version: int) -> Iterator[Item]:
    """The item row locked and freshly read; the version is checked under the lock, so two
    editors cannot both win, and the caller's stale instance is refreshed afterwards."""
    with transaction.atomic():
        fresh = Item.objects.select_for_update().get(pk=item.pk)
        if fresh.version != expected_version:
            raise ClinicError(
                ErrorCode.VERSION_CONFLICT,
                "Someone else changed this item. Reload it and enter your change again.",
            )
        yield fresh
    item.refresh_from_db()


def _save_or_invalid(item: Item) -> None:
    try:
        item.save()
    except IntegrityError:
        raise _invalid("That conflicts with an existing item or unit.") from None


def update_item_identity(
    authority: Authority,
    item: Item,
    *,
    sku: str,
    display_name: str,
    strength_text: str,
    dosage_form: str,
    expected_version: int,
) -> Item:
    authority.require("catalogue.edit")
    with _locked_item(item, expected_version) as fresh:
        _check_identity_free(fresh, sku, display_name, strength_text, dosage_form)
        before = {
            "sku": fresh.sku,
            "display_name": fresh.display_name,
            "strength": fresh.strength_text,
            "form": fresh.dosage_form,
        }
        fresh.sku = sku
        fresh.display_name = " ".join(display_name.split())
        fresh.strength_text = " ".join(strength_text.split())
        fresh.dosage_form = " ".join(dosage_form.split())
        fresh.version += 1
        _save_or_invalid(fresh)
        identity.record_event(
            "catalogue.item.update_identity",
            actor=authority.user,
            detail={"item": str(fresh.pk), "version": fresh.version, "before": before},
            at=authority.at,
        )
    return item


def update_item_details(
    authority: Authority,
    item: Item,
    *,
    generic_name: str,
    manufacturer: str,
    category: str,
    expected_version: int,
) -> Item:
    authority.require("catalogue.edit")
    with _locked_item(item, expected_version) as fresh:
        fresh.generic_name = " ".join(generic_name.split())
        fresh.manufacturer = " ".join(manufacturer.split())
        fresh.category = " ".join(category.split())
        fresh.version += 1
        _save_or_invalid(fresh)
        identity.record_event(
            "catalogue.item.update_details",
            actor=authority.user,
            detail={"item": str(fresh.pk), "version": fresh.version},
            at=authority.at,
        )
    return item


def update_item_units(
    authority: Authority,
    item: Item,
    *,
    base_unit: str,
    quantum: object,
    expected_version: int,
) -> Item:
    """Change the base unit or quantum of an item nothing references yet. Existing pack
    ratios must still hold exactly under the new unit, otherwise the change is refused."""
    authority.require("catalogue.edit")
    unit = require_valid_unit(base_unit)
    step = require_valid_quantum(quantum)
    with _locked_item(item, expected_version) as fresh:
        old_key = normalize_text(fresh.base_unit)
        for conversion in fresh.conversions.exclude(unit_key=old_key):
            require_valid_ratio(conversion.ratio, step, unit)
        fresh.base_unit = unit
        fresh.quantum = step
        fresh.version += 1
        _save_or_invalid(fresh)  # refused by the model when the item is already referenced
        base = fresh.conversions.filter(unit_key=old_key, version=1).first()
        if base is not None and base.frozen_at is None and base.unit_label != unit:
            base.unit_label = unit
            _save_or_invalid_conversion(base)
        identity.record_event(
            "catalogue.item.update_units",
            actor=authority.user,
            detail={"item": str(fresh.pk), "base_unit": unit, "quantum": f"{step:f}"},
            at=authority.at,
        )
    return item


def _save_or_invalid_conversion(conversion: UnitConversion) -> None:
    try:
        conversion.save()
    except IntegrityError:
        raise _invalid(
            "That unit name is already used by a pack of this item.", base_unit="Already used."
        ) from None


# --- pack versions ----------------------------------------------------------------------------


def add_pack_version(
    authority: Authority,
    item: Item,
    *,
    pack_label: str,
    units_per_pack: str,
    effective_from: date,
) -> UnitConversion:
    """Add a pack (version 1) or the next version of an existing pack. Earlier versions, used
    or not, stay exactly as they were: a pack change never rewrites history."""
    authority.require("catalogue.edit")
    parsed = parse_ratio(units_per_pack)
    with transaction.atomic():
        # Lock the item row first and validate against its stored unit and step, so a concurrent
        # change of the smallest step cannot be interleaved with this check.
        locked = Item.objects.select_for_update().get(pk=item.pk)
        label = _check_pack_label(locked, pack_label)
        ratio = require_valid_ratio(parsed, locked.quantum, locked.base_unit)
        key = normalize_text(label)
        latest = (
            UnitConversion.objects.select_for_update()
            .filter(item=item, unit_key=key)
            .order_by("-version")
            .first()
        )
        version = 1 if latest is None else latest.version + 1
        if latest is not None and latest.ratio == ratio:
            raise _invalid(
                "That is the same size as the current version; nothing to change.",
                units_per_pack="Unchanged.",
            )
        try:
            with transaction.atomic():
                conversion = UnitConversion.objects.create(
                    item=locked,
                    unit_label=label,
                    numerator=ratio.numerator,
                    denominator=ratio.denominator,
                    version=version,
                    effective_from=effective_from,
                )
        except IntegrityError:
            raise _invalid(
                "That pack name or barcode is already used.", pack_label="Already used."
            ) from None
        identity.record_event(
            "catalogue.pack.add",
            actor=authority.user,
            detail={"item": str(item.pk), "pack": label, "version": version, "ratio": str(ratio)},
            at=authority.at,
        )
    return conversion


def current_conversions(item: Item, on: date | None = None) -> list[UnitConversion]:
    """The latest version of each unit effective on ``on`` (today by default)."""
    day = on or clock.local_date()
    latest: dict[str, UnitConversion] = {}
    for conversion in item.conversions.filter(effective_from__lte=day).order_by(
        "unit_key", "version"
    ):
        latest[conversion.unit_key] = conversion
    return list(latest.values())
