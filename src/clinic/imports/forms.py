"""S10 import forms. Every step has at most four visible fields (A16, T23); hidden fields carry
the version the person loaded, so a second person's change is a VERSION_CONFLICT instead of a
silent overwrite, and posting commands carry their key."""

from __future__ import annotations

from typing import Any

from django import forms

from clinic.imports import staging
from clinic.imports.mapping import DATE_FORMATS
from clinic.imports.models import GROUPS, TARGETS
from clinic.ui.forms import ClinicForm


def choose(form: forms.Form, name: str, choices: list[tuple[str, str]]) -> None:
    field = form.fields[name]
    if not isinstance(field, forms.ChoiceField):
        raise TypeError(f"{name} is not a choice field.")
    field.choices = choices


class Versioned(ClinicForm):
    version = forms.IntegerField(widget=forms.HiddenInput)


class StageForm(ClinicForm):
    """UI-68 R2 step 1: the mapping, the file and the cutoff (three fields)."""

    mapping = forms.ChoiceField(
        label="Column mapping",
        help_text="The source's latest mapping version. Make a new version if the columns differ.",
    )
    file = forms.FileField(
        label="File (UTF-8 CSV)",
        help_text="Synthetic SYN- samples only until the clinic authorizes real files.",
    )
    cutoff_date = forms.DateField(
        label="Cutoff date",
        help_text="The day the counts and balances were taken; not in the future.",
        widget=forms.DateInput(attrs={"type": "date"}),
    )

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        if not staging.synthetic_only():  # D11-18: the owner authorized real opening files
            self.fields[
                "file"
            ].help_text = "Real opening files are authorized; every other import rule applies."


class MappingForm(ClinicForm):
    """A new mapping version: which source column feeds which field (four fields)."""

    source_code = forms.CharField(
        label="Source code",
        max_length=24,
        help_text="SYN- and capital letters, digits or dashes, for example SYN-STOCK-SHEET.",
    )
    target = forms.ChoiceField(label="What the file holds", choices=TARGETS)
    date_format = forms.ChoiceField(
        label="How dates are written", choices=[(k, k) for k in DATE_FORMATS]
    )
    columns = forms.CharField(
        label="Columns",
        widget=forms.Textarea(attrs={"rows": 6}),
        help_text="One per line: field = column header, for example quantity = Qty.",
    )

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        if not staging.synthetic_only():  # D11-18: the owner authorized real opening files
            self.fields[
                "source_code"
            ].help_text = "Capital letters, digits or dashes, for example STOCK-SHEET."

    def clean_columns(self) -> dict[str, str]:
        found: dict[str, str] = {}
        for line in self.cleaned_data["columns"].splitlines():
            if not line.strip():
                continue
            name, sep, header = line.partition("=")
            if not sep or not name.strip() or not header.strip():
                raise forms.ValidationError("Write each line as field = column header.")
            found[name.strip()] = header.strip()
        return found


class DecideForm(Versioned):
    """One row: map it to a listed candidate, or exclude it with a reason (two fields)."""

    choice = forms.ChoiceField(label="Map to", required=False)
    exclude_reason = forms.CharField(
        label="Or exclude it, because",
        max_length=200,
        required=False,
        help_text="A conscious exclusion is recorded with your name; the row posts nothing.",
    )


class AbandonForm(Versioned):
    """Abandon an unposted batch (one field): the file and rows stay as history."""

    reason = forms.CharField(
        label="Why it is abandoned",
        max_length=200,
        help_text="For example: SYN recount needed. The file and its rows stay as history.",
    )


class ApproveForm(Versioned):
    """The approved control sheet's figures, entered by the reviewer (three fields)."""

    key = forms.UUIDField(widget=forms.HiddenInput)
    rows = forms.IntegerField(label="Rows on the control sheet", min_value=0)
    totals = forms.CharField(
        label="Totals on the control sheet",
        widget=forms.Textarea(attrs={"rows": 4}),
        required=False,
        help_text="Money: the total amount, for example 1200.00, then one line per kind, "
        "supplier or account the sheet gives, for example payable = 900.00, SYN Supplier A = "
        "900.00 or SYN-TILL = 300.00. Stock: one line per item code, for example SYN-PCM-1 = 20 "
        "(in the stock unit), and value = 250.00 and unknown = 2 when the sheet gives them. "
        "History: leave empty; the rows are the rows kept as source only.",
    )
    note = forms.CharField(label="Note (optional)", max_length=200, required=False)


class CutoverForm(ClinicForm):
    """Declare a cutover (three fields)."""

    key = forms.UUIDField(widget=forms.HiddenInput)
    group = forms.ChoiceField(label="Group", choices=GROUPS)
    cutover_date = forms.DateField(
        label="Cutover date", widget=forms.DateInput(attrs={"type": "date"})
    )
    superseded_sources = forms.CharField(
        label="Registers this supersedes",
        max_length=300,
        help_text="For example: SYN stock register; SYN purchase register.",
    )
