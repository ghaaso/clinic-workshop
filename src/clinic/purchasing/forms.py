"""Purchasing forms. Every step has at most four visible fields (A16, T23); hidden fields carry
the version the person loaded and, on posting forms, the idempotency key."""

from __future__ import annotations

from django import forms

from clinic.purchasing.models import (
    APPROVAL_METHODS,
    CUSTODY,
    REJECTION_REASONS,
)
from clinic.ui.forms import ClinicForm

PRECISIONS = [
    ("day", "Day, month and year printed"),
    ("month", "Month and year only"),
    ("unknown", "No expiry printed or readable"),
]
# Human labels for the stored names (P-04). A display mapping: the model choices keep the stored
# names, so no migration follows.
REJECTION_LABELS = {
    "damaged_on_arrival": "Damaged on arrival",
    "expired_or_short_dated": "Expired or short-dated",
    "wrong_item_or_strength": "Wrong item or strength",
    "not_ordered": "Not ordered",
    "other": "Other",
}
CUSTODY_LABELS = {
    "held_at_clinic": "Held at the clinic",
    "returned_with_delivery": "Returned with the delivery",
    "unknown": "Unknown",
}
METHOD_LABELS = {
    "verbal_in_person": "Spoken, in person",
    "verbal_phone": "Spoken, by phone",
    "written_message": "Written message",
}
REJECTION_CHOICES = [(name, REJECTION_LABELS[name]) for name, _ in REJECTION_REASONS]
CUSTODY_CHOICES = [(name, CUSTODY_LABELS[name]) for name, _ in CUSTODY]
METHOD_CHOICES = [(name, METHOD_LABELS[name]) for name, _ in APPROVAL_METHODS]
DISPOSITIONS = [
    ("not_supplied", "Not supplied (keep it open)"),
    ("carry_forward", "Carry forward to a draft request"),
    ("cancel", "Cancel the open quantity"),
]


def choose(form: forms.Form, name: str, choices: list[tuple[str, str]]) -> None:
    """Fill a choice field's options from the database when the form is built."""
    field = form.fields[name]
    if not isinstance(field, forms.ChoiceField):
        raise TypeError(f"{name} is not a choice field.")
    field.choices = choices


class Versioned(ClinicForm):
    version = forms.IntegerField(widget=forms.HiddenInput)


class SupplierForm(ClinicForm):
    name = forms.CharField(label="Supplier name", max_length=120)
    contact = forms.CharField(
        label="Contact (optional)", max_length=160, required=False,
        help_text="A name or number to reach them; free text.",
    )  # fmt: skip


class ScheduleForm(Versioned):
    usual_order_days = forms.CharField(
        label="Usual order days", max_length=120, required=False,
        help_text="Information only, for example Monday or most Fridays. No timer uses it.",
    )  # fmt: skip
    usual_delivery_days = forms.CharField(
        label="Usual delivery days", max_length=120, required=False
    )
    order_channel = forms.CharField(
        label="How orders are placed", max_length=120, required=False,
        help_text="Free text, for example by phone to the sales representative.",
    )  # fmt: skip


class NewRequestForm(ClinicForm):
    supplier = forms.ChoiceField(label="Supplier")
    note = forms.CharField(label="Note (optional)", max_length=300, required=False)


class RequestLineForm(Versioned):
    item_pack = forms.ChoiceField(
        label="Item and pack", help_text="Any pack the item has; no pack size is forced."
    )
    quantity = forms.CharField(
        label="Quantity in that pack", max_length=40,
        help_text="A whole number of the item's smallest step once converted.",
    )  # fmt: skip


class ApprovalForm(Versioned):
    approver = forms.ChoiceField(label="Who approved")
    method = forms.ChoiceField(label="How it was given", choices=METHOD_CHOICES)
    given_at = forms.DateTimeField(
        label="When it was given",
        help_text="Date and time, for example 2026-11-03 09:30.",
        input_formats=["%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M"],
    )
    note = forms.CharField(
        label="What was said (optional)", max_length=300, required=False,
        widget=forms.Textarea({"rows": 2}),
    )  # fmt: skip


class OrderedForm(Versioned):
    reference = forms.CharField(
        label="Order reference (optional)", max_length=120, required=False,
        help_text="The supplier's or the call's reference, if there is one.",
    )  # fmt: skip


class CancelForm(Versioned):
    reason = forms.CharField(label="Reason for cancelling", max_length=300)


class DeliveryForm(ClinicForm):
    supplier = forms.ChoiceField(label="Supplier")
    delivery_date = forms.DateField(
        label="Date the goods arrived", help_text="The actual delivery date, not an expiry."
    )
    delivery_reference = forms.CharField(
        label="Supplier delivery reference", max_length=64,
        help_text="Delivery note or invoice number; the same delivery is received once.",
    )  # fmt: skip
    purchase_order = forms.ChoiceField(label="Against order (optional)", required=False)


class CheckLineForm(Versioned):
    item_pack = forms.ChoiceField(label="Item and pack delivered")
    order_line = forms.ChoiceField(label="Order line (optional)", required=False)


class QuantitiesForm(Versioned):
    offered = forms.CharField(label="Delivered (offered)", max_length=40)
    accepted = forms.CharField(label="Accepted", max_length=40)
    rejected = forms.CharField(label="Rejected", max_length=40, initial="0")
    rejected_reason = forms.ChoiceField(
        label="Why rejected", required=False, choices=[("", "Nothing rejected"), *REJECTION_CHOICES]
    )


class BatchForm(Versioned):
    lot = forms.CharField(
        label="Batch code as printed", max_length=64, required=False,
        help_text="Leave empty if none is printed: the stock is then held until verified.",
    )  # fmt: skip
    expiry_date = forms.DateField(
        label="Expiry", required=False,
        help_text="For a month-only expiry enter any day of that month; it is kept as the month.",
    )  # fmt: skip
    expiry_precision = forms.ChoiceField(label="Expiry as printed", choices=PRECISIONS)
    rejected_custody = forms.ChoiceField(
        label="Where the rejected goods are", required=False,
        choices=[("", "Nothing rejected"), *CUSTODY_CHOICES],
    )  # fmt: skip


class FinishForm(Versioned):
    invoice_reference = forms.CharField(
        label="Invoice reference (optional)", max_length=64, required=False,
        help_text="May stay pending until the invoice arrives.",
    )  # fmt: skip
    invoice_file = forms.FileField(
        label="Invoice file (optional)", required=False, help_text="PDF, JPEG or PNG, 10 MB."
    )
    payment_noted = forms.CharField(
        label="Payment noted (optional)", max_length=24, required=False,
        help_text="Only a payment draft: nothing is paid or posted from here.",
    )  # fmt: skip
    payment_note = forms.CharField(label="Payment note (optional)", max_length=200, required=False)


class VerifyForm(Versioned):
    key = forms.UUIDField(widget=forms.HiddenInput)
    checked = forms.BooleanField(
        label="I checked the lines, batches and rejections against the goods and the paperwork"
    )
    payment_draft_seen = forms.BooleanField(
        label="I understand the payment noted stays a draft; nothing is paid", required=False
    )


class DispositionForm(Versioned):
    disposition = forms.ChoiceField(label="What happened", choices=DISPOSITIONS)
    note = forms.CharField(label="Supplier note (optional)", max_length=300, required=False)
    target = forms.ChoiceField(label="Carry to request", required=False)


class SupplierFilterForm(forms.Form):
    supplier = forms.ChoiceField(label="Supplier", required=False)
