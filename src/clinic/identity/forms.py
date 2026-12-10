"""Identity forms: at most four fields per form step (A16, T23)."""

from __future__ import annotations

import re
from typing import Any

from django import forms
from django.conf import settings

from clinic.identity import capabilities as registry
from clinic.identity.models import User
from clinic.ui.forms import ClinicForm

_LOCAL_DATETIME = {"type": "datetime-local"}
_DATETIME_FORMATS = ["%Y-%m-%dT%H:%M", "%Y-%m-%dT%H:%M:%S"]


class SignInForm(ClinicForm):
    username = forms.CharField(
        max_length=64, widget=forms.TextInput(attrs={"autocomplete": "username", "autofocus": True})
    )
    password = forms.CharField(
        strip=False, widget=forms.PasswordInput(attrs={"autocomplete": "current-password"})
    )


class CodeForm(ClinicForm):
    code = forms.CharField(
        label="Code from your authenticator app",
        max_length=12,
        widget=forms.TextInput(
            attrs={"autocomplete": "one-time-code", "inputmode": "numeric", "autofocus": True}
        ),
    )


class RecoveryForm(ClinicForm):
    code = forms.CharField(
        label="Recovery code", max_length=32, widget=forms.TextInput(attrs={"autofocus": True})
    )


class PasswordChangeForm(ClinicForm):
    old_password = forms.CharField(
        label="Current password",
        strip=False,
        widget=forms.PasswordInput(attrs={"autocomplete": "current-password", "autofocus": True}),
    )
    new_password = forms.CharField(
        label="New password",
        strip=False,
        help_text="At least 12 characters; not a common or all-number password.",
        widget=forms.PasswordInput(attrs={"autocomplete": "new-password"}),
    )
    confirm = forms.CharField(
        label="New password again",
        strip=False,
        widget=forms.PasswordInput(attrs={"autocomplete": "new-password"}),
    )

    def clean(self) -> dict[str, Any]:
        data = super().clean() or {}
        if data.get("new_password") != data.get("confirm"):
            self.add_error("confirm", "The two passwords differ.")
        return data


class NewPersonForm(ClinicForm):
    username = forms.CharField(
        max_length=64,
        help_text="3 to 64 letters, digits, dot, dash or underscore. One account per person.",
        widget=forms.TextInput(attrs={"autofocus": True}),
    )
    full_name = forms.CharField(label="Full name", max_length=120)


def plain_meaning(name: str) -> str:
    """What a capability lets a person do, as a phrase without a slice note or a final full stop
    (P-13: the meaning first, the code only as a trailing reference)."""
    text = re.sub(r"\s*\(S\d+ addition\)", "", registry.CAPABILITIES[name].description)
    return text.rstrip(".")


def grant_choices() -> list[tuple[str, Any]]:
    bundles = [(f"bundle:{name}", name.replace("_", " ")) for name in registry.BUNDLES]
    singles = [
        (name, f"{plain_meaning(name)} ({name}; {definition.level.value})")
        for name, definition in sorted(registry.CAPABILITIES.items())
    ]
    return [("", "Choose..."), ("Suggested bundles", bundles), ("Single capability", singles)]


class GrantForm(ClinicForm):
    access = forms.ChoiceField(label="Bundle or capability", choices=grant_choices)
    effective_from = forms.DateTimeField(
        label="Effective from",
        required=False,
        input_formats=_DATETIME_FORMATS,
        help_text="Leave empty to start now.",
        widget=forms.DateTimeInput(attrs=_LOCAL_DATETIME),
    )
    expires = forms.DateTimeField(
        label="Expires",
        required=False,
        input_formats=_DATETIME_FORMATS,
        help_text="Leave empty for no end date.",
        widget=forms.DateTimeInput(attrs=_LOCAL_DATETIME),
    )
    reason = forms.CharField(label="Reason", max_length=300)


class CoverForm(ClinicForm):
    delegator = forms.ModelChoiceField(
        label="Covering for",
        queryset=User.objects.none(),
        help_text="The person whose access is lent. They must hold it directly.",
    )
    capability = forms.ChoiceField(label="Capability")
    ends_at = forms.DateTimeField(
        label="Cover ends",
        input_formats=_DATETIME_FORMATS,
        help_text="Cover starts now and can last at most %(days)d days.",
        widget=forms.DateTimeInput(attrs=_LOCAL_DATETIME),
    )
    reason = forms.CharField(label="Reason", max_length=300)

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        delegator = self.fields["delegator"]
        if isinstance(delegator, forms.ModelChoiceField):
            delegator.queryset = User.objects.filter(is_active=True).order_by("full_name")
        capability = self.fields["capability"]
        if isinstance(capability, forms.ChoiceField):
            capability.choices = [
                (name, f"{plain_meaning(name)} ({name})")
                for name in sorted(registry.CAPABILITIES)
                if registry.can_delegate(name)
            ]
        self.fields["ends_at"].help_text = self.fields["ends_at"].help_text % {
            "days": settings.CLINIC_MAX_DELEGATION_DAYS
        }


class ReasonForm(ClinicForm):
    reason = forms.CharField(
        label="Reason", max_length=300, widget=forms.TextInput(attrs={"autofocus": True})
    )
