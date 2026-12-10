"""Read and update the installation's ClinicConfig, checked against the running settings."""

from __future__ import annotations

from django.conf import settings

from clinic.identity.permissions import Authority
from clinic.operations.models import ClinicConfig
from clinic.shared.errors import ClinicError, ErrorCode

SYNTHETIC_CLINIC_NAME = "SYN Clinic"


def current() -> ClinicConfig:
    """The single row, created on first use from the settings (synthetic name until set).

    A stored timezone or currency that differs from the running settings is a configuration
    error, never silently overwritten: money and business dates would change meaning.
    """
    currency = settings.CLINIC_CURRENCY
    config, _ = ClinicConfig.objects.get_or_create(
        singleton=True,
        defaults={
            "clinic_name": SYNTHETIC_CLINIC_NAME,
            "time_zone": settings.TIME_ZONE,
            "currency_code": currency.code,
            "currency_exponent": currency.exponent,
        },
    )
    mismatches = []
    if config.time_zone != settings.TIME_ZONE:
        mismatches.append(f"time zone {config.time_zone} stored, {settings.TIME_ZONE} running")
    if (config.currency_code, config.currency_exponent) != (currency.code, currency.exponent):
        mismatches.append(
            f"currency {config.currency_code}/{config.currency_exponent} stored, "
            f"{currency.code}/{currency.exponent} running"
        )
    if mismatches:
        raise ClinicError(
            ErrorCode.INVALID_VALUE,
            "The stored clinic configuration differs from the running settings: "
            + "; ".join(mismatches),
            suggested_next_action="Ask the maintainer; no data is changed automatically.",
        )
    return config


def rename_clinic(authority: Authority, name: str) -> ClinicConfig:
    authority.require("clinic.configure")
    cleaned = " ".join(name.split())
    if not cleaned:
        raise ClinicError(
            ErrorCode.INVALID_VALUE,
            "Enter the clinic name.",
            field_errors={"clinic_name": ["Enter the clinic name."]},
        )
    config = current()
    config.clinic_name = cleaned[:120]
    config.save(update_fields=["clinic_name", "updated_at"])
    return config
