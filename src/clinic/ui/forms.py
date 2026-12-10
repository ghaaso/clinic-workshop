"""Form base class: accessible attributes on every widget, errors the template can link to."""

from __future__ import annotations

from typing import Any

from django import forms
from django.forms.utils import ErrorDict

from clinic.shared.errors import ClinicError


class ClinicForm(forms.Form):
    """Tie help text and errors to their inputs; keep entered values on error."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.label_suffix = ""
        for name, field in self.fields.items():
            describedby = []
            if field.help_text:
                describedby.append(f"id_{name}_help")
            if describedby:
                field.widget.attrs.setdefault("aria-describedby", " ".join(describedby))

    @property
    def errors(self) -> ErrorDict:
        errors = super().errors
        for name in errors:
            if name in self.fields:
                widget = self.fields[name].widget
                widget.attrs["aria-invalid"] = "true"
                described = widget.attrs.get("aria-describedby", "")
                widget.attrs["aria-describedby"] = f"{described} id_{name}_error".strip()
        return errors

    def full_clean(self) -> None:
        super().full_clean()
        if not self.is_bound:
            # An unbound form has no cleaned data, so Django cannot attach an error to it; a screen
            # that opens a form unbound (P-11) can still show a refusal on it.
            self.cleaned_data = {}

    def add_clinic_error(self, error: ClinicError) -> None:
        """Show a ClinicError as field errors (keyed by field) or one form-level error."""
        if error.field_errors:
            for key, messages in error.field_errors.items():
                for message in messages:
                    # A bare "Required." says nothing; the sentence the service gave for the
                    # whole refusal ("Enter the item code.") says what to do (P-06).
                    if message == "Required." and error.message:
                        message = error.message
                    self.add_error(key if key in self.fields else None, message)
        else:
            self.add_error(None, error.message)
