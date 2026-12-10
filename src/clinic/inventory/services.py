"""Batch registration, eligibility and locations (S01 scope; posting arrives with S02).

Eligibility follows the data model: month-only expiry keeps its precision and, until the clinic
approves another reading (PROPOSED, Q-01), ends at the start of that month; an unknown expiry
or lot is held, not issuable; a conflicting expiry for a known lot is quarantined for review.
No day is guessed and no shelf life is calculated.
"""

from __future__ import annotations

import calendar
from dataclasses import dataclass
from datetime import date

from django.db import IntegrityError, transaction

from clinic.catalogue.models import Item
from clinic.catalogue.services import freeze_item_units
from clinic.identity import services as identity
from clinic.identity.permissions import Authority
from clinic.inventory.models import Batch, Location
from clinic.shared import clock
from clinic.shared.errors import ClinicError, ErrorCode
from clinic.shared.text import normalize_text

HOLD_CODE = "HOLD"


def _invalid(message: str, **field_errors: str) -> ClinicError:
    return ClinicError(
        ErrorCode.INVALID_VALUE,
        message,
        field_errors={key: [value] for key, value in field_errors.items()},
    )


# --- batches ----------------------------------------------------------------------------------


def expiry_from_input(
    precision: str, year: int | None, month: int | None, day: int | None
) -> date | None:
    """Turn what was printed into the stored date: a full date, the first of a month, or none."""
    if precision == "unknown":
        return None
    if year is None or month is None:
        raise _invalid("Enter the year and month printed on the pack.", expiry="Required.")
    if not 1 <= month <= 12:
        raise _invalid("The month must be 1 to 12.", expiry="Month 1 to 12.")
    if precision == "month":
        return date(year, month, 1)
    if precision == "day":
        if day is None or not 1 <= day <= calendar.monthrange(year, month)[1]:
            raise _invalid("Enter a real day of that month.", expiry="Not a real date.")
        return date(year, month, day)
    raise _invalid("Choose day, month or unknown precision.", expiry_precision="Required.")


def register_batch(
    authority: Authority,
    item: Item,
    *,
    lot: str,
    expiry_date: date | None,
    expiry_precision: str,
) -> Batch:
    """Record a lot of an item. Known lot and expiry are verified; otherwise the batch is held
    (unverified). The same lot with a different expiry is quarantined for review, never merged."""
    authority.require("catalogue.edit")
    if expiry_precision not in {"day", "month", "unknown"}:
        raise _invalid("Choose day, month or unknown precision.", expiry_precision="Required.")
    if (expiry_precision == "unknown") != (expiry_date is None):
        raise _invalid("The expiry and its precision disagree.", expiry="Unknown means no date.")
    if expiry_precision == "month" and expiry_date is not None and expiry_date.day != 1:
        raise _invalid("A month-only expiry is stored as the first of the month.")
    cleaned = " ".join(lot.split())
    key = normalize_text(cleaned)
    try:
        with transaction.atomic():
            # Serialize registrations for one item so two people entering the same lot with
            # different expiries cannot both be recorded as verified. FOR NO KEY UPDATE: the
            # item row does not change, and FOR UPDATE would block another stock writer's
            # foreign-key FOR KEY SHARE on it (root gate KF-08, D02-38); it still serializes
            # registrations, and item edits still wait for it.
            Item.objects.select_for_update(no_key=True).get(pk=item.pk)
            status = "verified" if key and expiry_date is not None else "unverified"
            note = ""
            if key:
                known = Batch.objects.filter(item=item, lot_key=key)
                if known.filter(
                    expiry_date=expiry_date, expiry_precision=expiry_precision
                ).exists():
                    raise _invalid(
                        "That lot with that expiry is already recorded for this item.",
                        lot="Already recorded.",
                    )
                other = known.exclude(
                    expiry_date=expiry_date, expiry_precision=expiry_precision
                ).first()
                if other is not None:
                    status = "quarantined"
                    note = (
                        "Same lot recorded with a different expiry "
                        f"({other.expiry_date or 'unknown'})."
                    )
            batch = Batch.objects.create(
                item=item,
                lot=cleaned,
                expiry_date=expiry_date,
                expiry_precision=expiry_precision,
                provenance_status=status,
                conflict_note=note,
            )
            freeze_item_units(item, at=authority.at)  # a batch references the item's unit
            identity.record_event(
                "inventory.batch.register",
                actor=authority.user,
                detail={"batch": str(batch.pk), "item": str(item.pk), "status": status},
                at=authority.at,
            )
    except IntegrityError:
        raise _invalid(
            "That lot with that expiry is already recorded.", lot="Already recorded."
        ) from None
    return batch


@dataclass(frozen=True, slots=True)
class Eligibility:
    usable: bool
    reason: str  # "usable" or a short plain-language reason, shown as text beside any colour


def batch_eligibility(batch: Batch, on: date | None = None) -> Eligibility:
    """Whether the batch may be issued on ``on`` (the clinic's local date by default).

    Day precision is usable through the expiry date. Month precision ends at the start of that
    month (conservative, PROPOSED). Held, unverified, quarantined and unknown-expiry batches are
    never usable. This is physical eligibility only; stock is counted whether or not it is usable.
    """
    day = on or clock.local_date()
    if not batch.item.is_active:
        return Eligibility(False, "item is inactive")
    if batch.provenance_status == "quarantined":
        return Eligibility(False, "quarantined: conflicting expiry for this lot")
    if batch.provenance_status != "verified":
        return Eligibility(False, "held: lot or expiry not verified")
    if batch.expiry_date is None:
        return Eligibility(False, "held: expiry unknown")
    if batch.expiry_precision == "month":
        if day >= batch.expiry_date:
            return Eligibility(False, "expired (month-only expiry ends at the start of the month)")
    elif day > batch.expiry_date:
        return Eligibility(False, "expired")
    return Eligibility(True, "usable")


def expiry_text(batch: Batch) -> str:
    """The expiry as printed, at its precision: never a guessed day."""
    if batch.expiry_date is None:
        return "unknown"
    if batch.expiry_precision == "month":
        return f"{batch.expiry_date:%Y-%m} (month only)"
    return f"{batch.expiry_date:%Y-%m-%d}"


# --- locations --------------------------------------------------------------------------------


def hold_location() -> Location:
    return Location.objects.get(kind="hold", is_active=True)


def pharmacy_location() -> Location | None:
    return Location.objects.filter(kind="usable", is_active=True).first()


def configure_pharmacy_location(authority: Authority, *, code: str, name: str) -> Location:
    """Create or rename the one usable pharmacy location. No second room is invented."""
    authority.require("clinic.configure")
    cleaned_code, cleaned_name = " ".join(code.split()), " ".join(name.split())
    if not cleaned_code or not cleaned_name:
        raise _invalid("Enter the location code and name.", code="Required.")
    if normalize_text(cleaned_code) == normalize_text(HOLD_CODE):
        raise _invalid("HOLD is the virtual held-stock location.", code="Reserved.")
    existing = pharmacy_location()
    try:
        with transaction.atomic():
            if existing is None:
                location = Location.objects.create(
                    code=cleaned_code, name=cleaned_name, kind="usable"
                )
            else:
                location = existing
                location.code, location.name = cleaned_code, cleaned_name
                location.save()
            identity.record_event(
                "inventory.location.configure",
                actor=authority.user,
                detail={"location": str(location.pk), "code": location.code},
                at=authority.at,
            )
    except IntegrityError:
        raise _invalid("That location code is already used.", code="Already used.") from None
    return location
