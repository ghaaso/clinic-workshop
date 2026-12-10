"""Settings (UI-64) and Clinic and locations (UI-65). Needs ``clinic.configure``."""

from __future__ import annotations

from django import forms
from django.db import transaction
from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect, render
from django.views.decorators.http import require_http_methods

from clinic.identity import services as identity
from clinic.identity.permissions import Authority, requires
from clinic.inventory import services as inventory
from clinic.operations import config, realdata
from clinic.shared.errors import ClinicError
from clinic.ui.forms import ClinicForm


class ClinicForm_(ClinicForm):
    clinic_name = forms.CharField(
        label="Clinic name", max_length=120, widget=forms.TextInput(attrs={"autofocus": True})
    )
    location_code = forms.CharField(label="Pharmacy location code", max_length=32)
    location_name = forms.CharField(label="Pharmacy location name", max_length=80)


@requires("clinic.configure")
def settings_home(request: HttpRequest) -> HttpResponse:
    return render(
        request,
        "operations/settings.html",
        # Read only: the authorization is written from the server console (D11-18).
        {"breadcrumb": [{"label": "Settings"}], "real_data": realdata.states()},
    )


@requires("clinic.configure")
@require_http_methods(["GET", "POST"])
def settings_clinic(request: HttpRequest) -> HttpResponse:
    authority: Authority = request.authority  # type: ignore[attr-defined]
    row = config.current()
    pharmacy = inventory.pharmacy_location()
    initial = {
        "clinic_name": row.clinic_name,
        "location_code": pharmacy.code if pharmacy else "",
        "location_name": pharmacy.name if pharmacy else "",
    }
    form = ClinicForm_(request.POST or initial)
    if request.method == "POST" and form.is_valid():
        try:
            with transaction.atomic():  # the name, the location and the event commit together
                config.rename_clinic(authority, form.cleaned_data["clinic_name"])
                inventory.configure_pharmacy_location(
                    authority,
                    code=form.cleaned_data["location_code"],
                    name=form.cleaned_data["location_name"],
                )
                identity.record_event(
                    "operations.clinic.configure", actor=authority.user, at=authority.at
                )
        except ClinicError as error:
            form.add_clinic_error(error)
        else:
            return redirect("/settings/")
    return render(
        request,
        "clinic/form_page.html",
        {
            "form": form,
            "heading": "Clinic and locations",
            "context_text": (
                f"Time zone {row.time_zone} and currency {row.currency_code} "
                "come from the deployment."
            ),
            "submit_label": "Save",
            "cancel_url": "/settings/",
            "step_number": 1,
            "step_total": 1,
            "step_label": "Clinic and pharmacy location",
            "breadcrumb": [
                {"label": "Settings", "url": "/settings/"},
                {"label": "Clinic and locations"},
            ],
            "notices": [
                "There is one usable pharmacy location and one virtual HOLD location for "
                "held stock. More rooms are not created."
            ],
        },
    )
