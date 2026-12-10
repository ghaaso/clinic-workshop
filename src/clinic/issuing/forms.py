"""Issuing forms. Every step has at most four visible fields (A16, T23); hidden fields carry the
version the person loaded. The issue's step 2 asks one question, "what is this issue", whose
answer is the purpose and, when no bill is written now, the fixed pending reason; that keeps the
step within four fields in both modes."""

from __future__ import annotations

from typing import Final

from django import forms

from clinic.issuing.models import BILL_SOURCES, BILL_TYPES
from clinic.ui.forms import ClinicForm

# The answer to "what is this issue" -> (purpose, pending reason). "bill" exists in full-capture
# mode only; its reference is the bill book and number written now.
KINDS: Final = {
    "bill": ("dispense", ""),
    "bill_later": ("dispense", "bill_later"),
    "other_writer": ("dispense", "other_writer"),
    "unknown": ("dispense", "unknown"),
    "clinic_use": ("clinic_use", "non_sale"),
    "other_approved": ("other_approved", "non_sale"),
}
KIND_LABELS: Final = [
    ("bill", "Dispensed: bill written now"),
    ("bill_later", "Dispensed: bill to be written later"),
    ("other_writer", "Dispensed: bill written by another person"),
    ("unknown", "Dispensed: reference unknown"),
    ("clinic_use", "Non-sale use: clinic use"),
    ("other_approved", "Non-sale use: other approved use"),
]
TIME_FORMATS: Final = ["%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M"]


def choose(form: forms.Form, name: str, choices: list[tuple[str, str]]) -> None:
    """Fill a choice field's options from the database when the form is built."""
    field = form.fields[name]
    if not isinstance(field, forms.ChoiceField):
        raise TypeError(f"{name} is not a choice field.")
    field.choices = choices


def kind_of(purpose: str, pending_reason: str, bill_number: str) -> str:
    """The step-2 answer a saved draft stands for (empty when step 2 was never saved)."""
    if bill_number:
        return "bill"
    if purpose in ("clinic_use", "other_approved"):
        return purpose
    return pending_reason if purpose == "dispense" and pending_reason else ""


class Versioned(ClinicForm):
    version = forms.IntegerField(widget=forms.HiddenInput)


class IssueItemForm(ClinicForm):
    """Step 1: item and pack, quantity, and a batch only when it differs from the suggestion."""

    version = forms.IntegerField(widget=forms.HiddenInput, required=False)
    item_pack = forms.ChoiceField(label="Item and unit")
    quantity = forms.CharField(
        label="Quantity in that unit", max_length=40,
        help_text="Exact; it must be a whole number of the item's smallest step.",
    )  # fmt: skip
    batch = forms.ChoiceField(
        label="Batch", required=False,
        help_text="Leave on the suggestion: first expiry, first out (FEFO).",
    )  # fmt: skip
    override_reason = forms.CharField(
        label="Reason for another batch", max_length=120, required=False,
        help_text="Only when you take a batch other than the suggestion.",
    )  # fmt: skip


class IssueReferenceForm(Versioned):
    """Step 2: what the issue is for, its bill or the reason it is pending, and when."""

    kind = forms.ChoiceField(label="What is this issue")
    bill_reference = forms.CharField(
        label="Bill book and number", max_length=66, required=False,
        help_text="Only for a bill written now, as written: the book, a slash, the number "
        "(for example SYN-BOOK-A / 0004). No patient details.",
    )  # fmt: skip
    use_note = forms.CharField(
        label="What it was used for", max_length=120, required=False,
        help_text="Needed for a non-sale use, for example SYN dressing stock. Never a patient's "
        "name or details: the note is shown and printed as written. It never becomes a bill.",
    )  # fmt: skip
    occurred_at = forms.DateTimeField(
        label="When it happened",
        help_text="Date and time, for example 2026-11-03 09:30.",
        input_formats=TIME_FORMATS,
    )

    def __init__(self, *args: object, full_capture: bool, **kwargs: object) -> None:
        super().__init__(*args, **kwargs)
        kinds = [(name, label) for name, label in KIND_LABELS if full_capture or name != "bill"]
        choose(self, "kind", kinds)
        if not full_capture:
            del self.fields["bill_reference"]

    def clean(self) -> dict[str, object]:
        data = super().clean() or {}
        kind = data.get("kind")
        reference = str(data.get("bill_reference") or "")
        data["bill_book"], data["bill_number"] = "", ""
        if kind == "bill":
            book, slash, number = reference.partition("/")
            if not slash or not book.strip() or not number.strip():
                self.add_error(
                    "bill_reference", "Write the book, a slash, then the number as written."
                )
            data["bill_book"], data["bill_number"] = book.strip(), number.strip()
        elif reference.strip():
            self.add_error("bill_reference", "Only for a bill written now; leave it empty.")
        return data


class AbandonForm(Versioned):
    reason = forms.CharField(label="Why it is abandoned", max_length=300)


class OwnerForm(Versioned):
    owner = forms.ChoiceField(label="Who works this list")


class BillSourceForm(ClinicForm):
    version = forms.IntegerField(widget=forms.HiddenInput, required=False)
    source_type = forms.ChoiceField(label="Source", choices=BILL_SOURCES)
    book = forms.CharField(
        label="Book", max_length=32, help_text="As written on the bill book's cover."
    )
    page = forms.CharField(label="Page (optional)", max_length=16, required=False)
    number = forms.CharField(
        label="Bill number", max_length=32,
        help_text="As written in the book. No patient name, phone or diagnosis is entered.",
    )  # fmt: skip


class BillDetailsForm(Versioned):
    bill_date = forms.DateField(
        label="Date on the bill", help_text="For example 2026-11-03.", input_formats=["%Y-%m-%d"]
    )
    bill_type = forms.ChoiceField(label="Type", choices=BILL_TYPES)


class BillLineForm(Versioned):
    item_pack = forms.ChoiceField(label="Item and unit")
    quantity = forms.CharField(
        label="Quantity in that unit", max_length=40,
        help_text="Exactly as written; one line per item on a bill.",
    )  # fmt: skip
