"""``{{ minor|money }}``: an amount in minor units of the configured currency, as text.

A figure withheld from the viewer (``finance.reports.WITHHELD``, D07-23) prints as "withheld",
never as a number and never as zero; ``{% if value|withheld %}`` tells the two apart.
"""

from __future__ import annotations

from django import template
from django.conf import settings

from clinic.finance.reports import Withheld

register = template.Library()


@register.filter
def money(minor: int | Withheld | None) -> str:
    """``12050`` in LCU with exponent 2 is ``LCU 120.50``; negatives lead with a minus sign."""
    if isinstance(minor, Withheld):
        return "withheld"
    currency = settings.CLINIC_CURRENCY
    value = int(minor or 0)
    sign = "-" if value < 0 else ""
    whole, fraction = divmod(abs(value), 10**currency.exponent)
    digits = f"{whole:,}" + (f".{fraction:0{currency.exponent}d}" if currency.exponent else "")
    return f"{sign}{currency.code} {digits}"


@register.filter
def withheld(value: object) -> bool:
    return isinstance(value, Withheld)
