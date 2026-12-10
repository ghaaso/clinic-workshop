"""Catalogue: medicine identities and their exact units (data model, catalogue rows).

An Item is identified by what is written on the pack (name, strength text, dosage form) plus
the clinic's own SKU. Strength and form are identity aids, never dosage advice. Nothing here
decides that two entries are the same product: equal names with distinct strength stay separate.
A base unit and quantum are fixed once an item is referenced; a pack change is a new
conversion version, never an edit of a used one.
"""

from __future__ import annotations

import re
import uuid
from decimal import Decimal
from fractions import Fraction
from math import gcd
from typing import Any, ClassVar, Final

from django.db import models, transaction
from django.db.models import Q

from clinic.shared.errors import ClinicError, ErrorCode
from clinic.shared.text import bounded_key

UNIT_CODE: Final = re.compile(r"[a-z][a-z0-9 _-]{0,31}")


def valid_unit_code(code: str) -> bool:
    return UNIT_CODE.fullmatch(code) is not None


class Item(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    sku = models.CharField(max_length=64)
    sku_key = models.CharField(max_length=64, unique=True, editable=False)
    display_name = models.CharField(max_length=160)
    name_key = models.CharField(max_length=160, editable=False, db_index=True)
    generic_name = models.CharField(max_length=160, blank=True)
    strength_text = models.CharField(max_length=80, blank=True)
    strength_key = models.CharField(max_length=80, blank=True, editable=False)
    dosage_form = models.CharField(max_length=60, blank=True)
    form_key = models.CharField(max_length=60, blank=True, editable=False)
    manufacturer = models.CharField(max_length=120, blank=True)
    category = models.CharField(max_length=80, blank=True)
    base_unit = models.CharField(max_length=32)
    quantum = models.DecimalField(max_digits=20, decimal_places=6, default=Decimal(1))
    requires_batch = models.BooleanField(default=True)
    requires_expiry = models.BooleanField(default=True)
    is_active = models.BooleanField(default=True)
    version = models.PositiveIntegerField(default=1)
    # Set when anything references the item (a batch, a used conversion): base unit, quantum
    # and the identity text are then fixed.
    units_frozen_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    # S05 (UI-66, PROPOSED): the item's reconciliation mode, blank for the clinic default, and
    # the period difference at or beyond which a period is marked for review (not the reorder
    # review level of the plan, which is unbuilt). Changed by clinic.reconciliation.modes only;
    # neither changes the item's version.
    reconciliation_mode = models.CharField(
        max_length=16,
        blank=True,
        choices=[("full_capture", "Full capture"), ("count_derived", "Count-derived")],
    )
    variance_review_level = models.DecimalField(
        max_digits=20, decimal_places=6, null=True, blank=True
    )

    class Meta:
        constraints: ClassVar[list[Any]] = [
            # Exactly the same name, strength and form is the same identity: add a difference
            # (a brand in the name, a different strength text) or reuse the existing item.
            models.UniqueConstraint(
                fields=["name_key", "strength_key", "form_key"],
                name="catalogue_item_identity_unique",
            ),
            models.CheckConstraint(
                condition=Q(quantum__gt=0), name="catalogue_item_quantum_positive"
            ),
            models.CheckConstraint(
                condition=~Q(sku="") & ~Q(display_name="") & ~Q(base_unit=""),
                name="catalogue_item_has_sku_name_unit",
            ),
            models.CheckConstraint(
                condition=Q(reconciliation_mode__in=["", "full_capture", "count_derived"]),
                name="catalogue_item_reconciliation_mode",
            ),
            models.CheckConstraint(
                condition=Q(variance_review_level__isnull=True) | Q(variance_review_level__gt=0),
                name="catalogue_item_variance_review_level",
            ),
        ]
        ordering: ClassVar[list[str]] = ["name_key", "id"]
        indexes: ClassVar[list[Any]] = [
            models.Index(fields=["strength_key"], name="catalogue_item_strength"),
            models.Index(fields=["form_key"], name="catalogue_item_form"),
        ]

    _FROZEN_FIELDS: ClassVar[tuple[str, ...]] = (
        "sku",
        "strength_text",
        "dosage_form",
        "base_unit",
        "quantum",
    )

    def __str__(self) -> str:
        return f"{self.display_name} {self.strength_text} {self.dosage_form}".strip()

    def save(self, *args: Any, **kwargs: Any) -> None:
        self.sku = self.sku.strip()
        self.sku_key = bounded_key(self.sku, 64, "item code")
        self.name_key = bounded_key(self.display_name, 160, "medicine name")
        self.strength_key = bounded_key(self.strength_text, 80, "strength")
        self.form_key = bounded_key(self.dosage_form, 60, "form")
        if not self._state.adding:
            # The frozen state and the protected values are read fresh from the database under
            # a row lock, never trusted from this (possibly stale) instance: a full save must
            # not unfreeze an item that another person has since put into use.
            with transaction.atomic():
                stored = (
                    Item.objects.select_for_update()
                    .filter(pk=self.pk)
                    .values("units_frozen_at", *self._FROZEN_FIELDS)
                    .first()
                )
                if stored is not None and stored["units_frozen_at"] is not None:
                    changed = [
                        name for name in self._FROZEN_FIELDS if stored[name] != getattr(self, name)
                    ]
                    if changed:
                        raise ClinicError(
                            ErrorCode.INVALID_VALUE,
                            "This item is already referenced, so its code, strength, form, "
                            "base unit and quantum are fixed: " + ", ".join(changed) + ".",
                            suggested_next_action="Create a new item or a new pack version.",
                        )
                if kwargs.get("update_fields") is not None:
                    kwargs["update_fields"] = [
                        name for name in kwargs["update_fields"] if name != "units_frozen_at"
                    ]
                if kwargs.get("update_fields") is None:
                    # Never write the freeze marker or the creation time from a full save;
                    # freezing goes through freeze_item_units' conditional update.
                    kwargs["update_fields"] = [
                        f.name
                        for f in self._meta.concrete_fields
                        if f.name not in {"id", "created_at", "units_frozen_at"}
                    ]
                super().save(*args, **kwargs)
            return
        super().save(*args, **kwargs)


class UnitConversion(models.Model):
    """One entered unit of an item (a pack, a strip) as an exact fraction of the base unit.

    ``numerator / denominator`` is how many base units one entered unit holds. A used
    conversion (``frozen_at`` set) never changes; a pack change adds the next ``version``.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    item = models.ForeignKey(Item, on_delete=models.PROTECT, related_name="conversions")
    unit_label = models.CharField(max_length=32)
    unit_key = models.CharField(max_length=32, editable=False)
    barcode = models.CharField(max_length=64, blank=True)
    numerator = models.PositiveIntegerField()
    denominator = models.PositiveIntegerField(default=1)
    version = models.PositiveIntegerField(default=1)
    effective_from = models.DateField()
    frozen_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints: ClassVar[list[Any]] = [
            models.UniqueConstraint(
                fields=["item", "unit_key", "version"], name="catalogue_conversion_version_unique"
            ),
            models.UniqueConstraint(
                fields=["barcode"],
                condition=~Q(barcode=""),
                name="catalogue_conversion_barcode_unique",
            ),
            models.CheckConstraint(
                condition=Q(numerator__gt=0) & Q(denominator__gt=0),
                name="catalogue_conversion_ratio_positive",
            ),
            models.CheckConstraint(
                condition=Q(version__gte=1), name="catalogue_conversion_version_positive"
            ),
            models.CheckConstraint(condition=~Q(unit_key=""), name="catalogue_conversion_has_unit"),
        ]
        ordering: ClassVar[list[str]] = ["unit_key", "version"]
        indexes: ClassVar[list[Any]] = [
            models.Index(fields=["item", "unit_key", "-version"], name="catalogue_conv_latest")
        ]

    _RATIO_FIELDS: ClassVar[tuple[str, ...]] = (
        "item_id",
        "unit_label",
        "numerator",
        "denominator",
        "version",
        "effective_from",
        "barcode",
    )

    def __str__(self) -> str:
        return f"1 {self.unit_label} v{self.version} = {self.ratio} {self.item.base_unit}"

    def save(self, *args: Any, **kwargs: Any) -> None:
        divisor = gcd(self.numerator, self.denominator) or 1
        self.numerator //= divisor
        self.denominator //= divisor
        self.unit_label = self.unit_label.strip()
        self.unit_key = bounded_key(self.unit_label, 32, "unit name")
        if not self._state.adding:
            with transaction.atomic():
                stored = (
                    UnitConversion.objects.select_for_update()
                    .filter(pk=self.pk)
                    .values("frozen_at", *self._RATIO_FIELDS)
                    .first()
                )
                if stored is not None and stored["frozen_at"] is not None:
                    changed = [
                        name for name in self._RATIO_FIELDS if stored[name] != getattr(self, name)
                    ]
                    if changed:
                        raise ClinicError(
                            ErrorCode.INVALID_VALUE,
                            "This pack version is already used and cannot change: "
                            + ", ".join(changed)
                            + ".",
                            suggested_next_action="Add a new pack version instead.",
                        )
                if kwargs.get("update_fields") is not None:
                    kwargs["update_fields"] = [
                        name for name in kwargs["update_fields"] if name != "frozen_at"
                    ]
                if kwargs.get("update_fields") is None:
                    kwargs["update_fields"] = [
                        f.name
                        for f in self._meta.concrete_fields
                        if f.name not in {"id", "created_at", "frozen_at"}
                    ]
                super().save(*args, **kwargs)
            return
        super().save(*args, **kwargs)

    @property
    def ratio(self) -> Fraction:
        return Fraction(self.numerator, self.denominator)
