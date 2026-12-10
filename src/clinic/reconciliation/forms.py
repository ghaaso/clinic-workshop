"""Reconciliation forms (S05). Every step has at most four visible fields (A16, T23); hidden
fields carry the version the person loaded, so a second person's change is a VERSION_CONFLICT
instead of a silent overwrite."""

from __future__ import annotations

from django import forms

from clinic.reconciliation.models import (
    CASH_EXPLANATIONS,
    CAUSES,
    METHODS,
    NON_COUNT_REASONS,
)
from clinic.ui.forms import ClinicForm

MODE_CHOICES = [
    ("", "Clinic default"),
    ("full_capture", "Full capture"),
    ("count_derived", "Count-derived"),
]


def choose(form: forms.Form, name: str, choices: list[tuple[str, str]]) -> None:
    field = form.fields[name]
    if not isinstance(field, forms.ChoiceField):
        raise TypeError(f"{name} is not a choice field.")
    field.choices = choices


class Versioned(ClinicForm):
    version = forms.IntegerField(widget=forms.HiddenInput)


class StartCountForm(ClinicForm):
    """UI-37: the medicine to count; every batch at every active location is included."""

    key = forms.UUIDField(widget=forms.HiddenInput)
    item = forms.ChoiceField(
        label="Medicine",
        help_text="All its batches at the pharmacy and on hold are counted together. Posting "
        "stock of this medicine waits until the count is saved or cancelled.",
    )


class ObservationForm(Versioned):
    """UI-38: one batch at one location. Blank is uncounted; 0 is counted zero."""

    line = forms.ChoiceField(label="Batch and location")
    observed = forms.CharField(
        label="Quantity found", max_length=40, required=False,
        help_text="In the base unit. Leave blank for not counted; enter 0 when none is there.",
    )  # fmt: skip
    method = forms.ChoiceField(label="How it was obtained", choices=[("", "—"), *METHODS],
                               required=False)  # fmt: skip
    observer_name = forms.CharField(
        label="Who counted or reported it", max_length=80, required=False,
        help_text="A name as people know it, for example SYN Person A.",
    )  # fmt: skip


class ReasonForm(Versioned):
    reason = forms.CharField(label="Reason", max_length=200)


class NoteForm(ClinicForm):
    key = forms.UUIDField(widget=forms.HiddenInput)
    note = forms.CharField(label="Note (optional)", max_length=200, required=False)


class ReviewForm(Versioned):
    key = forms.UUIDField(widget=forms.HiddenInput)
    note = forms.CharField(label="Note (optional)", max_length=200, required=False)


class AdjustmentForm(ClinicForm):
    """UI-13: a reviewed decrease outside a count."""

    reason = forms.ChoiceField(label="Reason", choices=NON_COUNT_REASONS)
    holding = forms.ChoiceField(label="Batch and location")
    quantity = forms.CharField(label="Quantity removed", max_length=40,
                               help_text="In the base unit.")  # fmt: skip
    evidence = forms.CharField(
        label="Evidence", max_length=200,
        help_text="What shows it, for example SYN expiry check sheet 12. A second person who "
        "may adjust stock reviews and posts it.",
    )  # fmt: skip


class SetAsideForm(ClinicForm):
    reason = forms.CharField(label="Why this count is set aside", max_length=200)


class NotifyForm(Versioned):
    recipients = forms.CharField(
        label="Who was told", max_length=200,
        help_text="Names as people know them. Recorded here only: nothing is sent.",
    )  # fmt: skip
    note = forms.CharField(label="Note (optional)", max_length=200, required=False)


LINK_KINDS = [
    ("bill", "Link a missing-medicine bill line"),
    ("cash", "Link a cash record"),
    ("none", "No bill is needed"),
    ("not_prepared", "Bill not prepared (give the reason)"),
]


class LinkForm(Versioned):
    """UI-46: the bill track or a cash record."""

    kind = forms.ChoiceField(label="What to record", choices=LINK_KINDS)
    bill_line = forms.ChoiceField(label="Missing-medicine bill line", required=False)
    document = forms.CharField(
        label="Cash record number", max_length=32, required=False,
        help_text="As printed, for example CSR-000012.",
    )  # fmt: skip
    note = forms.CharField(label="Reason (for not prepared)", max_length=200, required=False)


class CauseForm(Versioned):
    """UI-47: reported cause (neutral list), evidence and the cash explanation."""

    cause = forms.ChoiceField(label="Reported cause", choices=CAUSES)
    evidence = forms.CharField(
        label="Evidence document number (optional)", max_length=32, required=False,
        help_text="A posted document that shows the cause, for example a late receipt. A "
        "missing-medicine bill or a cash record is not evidence of a cause.",
    )  # fmt: skip
    cash_explanation = forms.ChoiceField(
        label="Cash explanation", choices=[("", "Not recorded yet"), *CASH_EXPLANATIONS],
        required=False,
    )  # fmt: skip
    note = forms.CharField(label="Description", max_length=200, required=False,
                           help_text="Needed for Other.")  # fmt: skip


class CloseForm(Versioned):
    outcome = forms.ChoiceField(
        label="Close as",
        choices=[("closed_unexplained", "Closed unexplained"), ("resolved", "Resolved")],
    )
    reason = forms.CharField(
        label="Reason", max_length=200, required=False,
        help_text="Needed for closed unexplained.",
    )  # fmt: skip


class OwnerForm(Versioned):
    owner = forms.ChoiceField(label="Who follows this up", required=False)


class ItemModeForm(ClinicForm):
    """UI-66: an item's reconciliation mode and variance review level."""

    item = forms.ChoiceField(label="Medicine")
    mode = forms.ChoiceField(label="Reconciliation mode", choices=MODE_CHOICES, required=False,
                             help_text="Takes effect at the medicine's next count.")  # fmt: skip
    variance_review_level = forms.CharField(
        label="Variance review level (optional)", max_length=40, required=False,
        help_text="A period difference of this many base units or more is marked for review.",
    )  # fmt: skip
    expected = forms.CharField(widget=forms.HiddenInput, required=False)
