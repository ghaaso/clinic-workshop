"""Template helpers for report tables: a cell formatted by its column's kind, the filter text."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any

from django import template
from django.utils.html import format_html
from django.utils.safestring import SafeString

from clinic.finance.templatetags.finance_tags import money
from clinic.reporting.envelope import NOTHING, WITHHELD
from clinic.ui.templatetags.ui_tags import status_badge

register = template.Library()

UNKNOWN = "unknown"


def qty_text(value: Decimal) -> str:
    text = f"{value:f}"
    return text.rstrip("0").rstrip(".") if "." in text else text


@register.simple_tag
def report_cell(column: Any, row: Any, first: bool = False) -> SafeString:
    """One table cell: ``data-label`` for the phone layout, numbers right-aligned, status as a
    badge, and an unknown value written as the word, never as zero; a withheld value says
    "withheld" and a sum over nothing says "none"."""
    value = row.cells.get(column.key)
    kind = column.kind
    cls = ' class="num"' if column.numeric else ""
    if value is WITHHELD or value is NOTHING:
        body: Any = format_html('<span class="placeholder">{}</span>', str(value))
    elif value is None or value == "":
        body = format_html('<span class="placeholder">{}</span>', UNKNOWN if value is None else "—")
    elif kind == "money":
        body = money(int(value))
    elif kind == "qty":
        body = qty_text(Decimal(value))
    elif kind == "status":
        body = status_badge(str(value))
    elif isinstance(value, datetime):
        body = value.strftime("%Y-%m-%d %H:%M")
    elif isinstance(value, date):
        body = value.isoformat()
    else:
        body = value
    if first and row.link:  # the row's drill-down: the first cell opens what it comes from
        body = format_html('<a href="{}">{}</a>', row.link, body)
    return format_html('<td data-label="{}"{}>{}</td>', column.label, SafeString(cls), body)


@register.simple_tag
def report_figure(figure: Any) -> SafeString:
    """A figure's value as text; None is "unknown" (with its note), never zero."""
    value = figure.value
    if value is WITHHELD or value is NOTHING:
        text: Any = str(value)
    elif value is None:
        text = UNKNOWN
    elif figure.kind == "money":
        text = money(int(value))
    elif figure.kind == "qty":
        text = qty_text(Decimal(value))
    else:
        text = value
    return format_html("{}", text)


@register.filter
def filters_text(applied: dict[str, Any]) -> str:
    return ", ".join(f"{key.replace('_', ' ')} {value}" for key, value in applied.items())


@register.filter
def date_utc(moment: datetime) -> str:
    """A stored time in UTC, as the design writes times (Y-m-d H:i)."""
    from datetime import UTC

    return moment.astimezone(UTC).strftime("%Y-%m-%d %H:%M")


@register.filter
def inclusive_end(interval: tuple[date, date]) -> str:
    from datetime import timedelta

    return (interval[1] - timedelta(days=1)).isoformat()


@register.filter
def dict_get(mapping: dict[str, Any], key: str) -> Any:
    value = mapping.get(key)
    if value is WITHHELD or value is NOTHING:
        return str(value)
    if value is None:
        return UNKNOWN
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M")
    if isinstance(value, date):
        return value.isoformat()
    return value
