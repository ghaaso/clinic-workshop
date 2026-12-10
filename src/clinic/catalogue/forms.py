"""Catalogue forms. Every form step has at most four fields (A16, T23)."""

from __future__ import annotations

import re
from datetime import date

from django import forms

from clinic.ui.forms import ClinicForm


class ItemIdentityForm(ClinicForm):
    """Step 1 of 2: who the product is, as written on the pack."""

    sku = forms.CharField(
        label="Item code",
        max_length=64,
        help_text="The clinic's own code for this medicine.",
        widget=forms.TextInput(attrs={"autofocus": True}),
    )
    display_name = forms.CharField(label="Medicine name", max_length=160)
    strength_text = forms.CharField(
        label="Strength as printed",
        max_length=80,
        required=False,
        help_text="For example 500 mg. Text only; never used for dosing.",
    )
    dosage_form = forms.CharField(label="Form", max_length=60, required=False)


class ItemUnitsForm(ClinicForm):
    """Step 2 of 2: the stock unit and the first pack."""

    base_unit = forms.CharField(
        label="Stock unit",
        max_length=32,
        help_text="What one count is, for example tablet, vial or ml.",
        widget=forms.TextInput(attrs={"autofocus": True}),
    )
    quantum = forms.CharField(
        label="Smallest step",
        max_length=32,
        initial="1",
        help_text="1 for whole tablets or vials; a smaller step only if fractions are real.",
    )
    pack_label = forms.CharField(
        label="Pack name (optional)", max_length=32, required=False, help_text="For example strip."
    )
    units_per_pack = forms.CharField(
        label="Units in one pack",
        max_length=40,
        required=False,
        help_text="A whole number of stock units, such as 10. Never rounded: a part of a unit "
        "is accepted only when the smallest step allows it.",
    )


def freeze(form: ClinicForm, names: tuple[str, ...]) -> None:
    """Show fields that cannot change because the item is in use as read-only, with the reason,
    instead of editable inputs that are refused on submit (P-10)."""
    for name in names:
        field = form.fields[name]
        field.widget.attrs["readonly"] = True
        field.widget.attrs["aria-describedby"] = f"id_{name}_help"
        field.help_text = "Fixed: the item is in use."


class ItemUnitsEditForm(ClinicForm):
    base_unit = forms.CharField(
        label="Stock unit", max_length=32, widget=forms.TextInput(attrs={"autofocus": True})
    )
    quantum = forms.CharField(label="Smallest step", max_length=32)


class ItemDetailsForm(ClinicForm):
    generic_name = forms.CharField(
        label="Generic name", max_length=160, required=False,
        widget=forms.TextInput(attrs={"autofocus": True}),
    )  # fmt: skip
    manufacturer = forms.CharField(label="Manufacturer", max_length=120, required=False)
    category = forms.CharField(label="Category", max_length=80, required=False)


class PackForm(ClinicForm):
    pack_label = forms.CharField(
        label="Pack name",
        max_length=32,
        help_text="An existing name adds a new version; a new name adds a pack.",
        widget=forms.TextInput(attrs={"autofocus": True}),
    )
    units_per_pack = forms.CharField(
        label="Units in one pack",
        max_length=40,
        help_text="A whole number of stock units, such as 10.",
    )  # the view words it for a smaller step
    effective_from = forms.DateField(
        label="Effective from",
        widget=forms.DateInput(attrs={"type": "date"}),
        help_text="Earlier postings keep the version they used.",
    )


_EXPIRY = re.compile(r"(\d{4})-(\d{2})(?:-(\d{2}))?")


class BatchForm(ClinicForm):
    lot = forms.CharField(
        label="Lot as printed",
        max_length=64,
        required=False,
        help_text="Leave empty if there is none; the batch is then held.",
        widget=forms.TextInput(attrs={"autofocus": True}),
    )
    expiry = forms.CharField(
        label="Expiry as printed",
        required=False,
        help_text="YYYY-MM-DD, or YYYY-MM if only the month is printed. Empty if unknown.",
    )

    def clean_expiry(self) -> tuple[str, date | None]:
        """(precision, stored date): no day is ever guessed for a month-only expiry."""
        text = self.cleaned_data["expiry"].strip()
        if not text or text.casefold() == "unknown":
            return "unknown", None
        match = _EXPIRY.fullmatch(text)
        if match is None:
            raise forms.ValidationError("Write the expiry as YYYY-MM-DD or YYYY-MM.")
        year, month, day = int(match[1]), int(match[2]), match[3]
        try:
            if day is None:
                return "month", date(year, month, 1)
            return "day", date(year, month, int(day))
        except ValueError:
            raise forms.ValidationError("That is not a real date.") from None


class SearchForm(forms.Form):
    q = forms.CharField(required=False, max_length=80)
    cursor = forms.CharField(required=False, max_length=300)
    page_size = forms.CharField(required=False, max_length=4)
