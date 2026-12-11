"""The four-region guard as template tags (A16, T23).

``{% region "R2" "Label" %}...{% endregion %}`` renders one of the four slots; a page that
renders the same slot twice, a fifth region, or an unknown slot fails at render time, so a
screen over budget cannot ship quietly. ``{% form_step %}`` refuses more than four visible
fields. The tests render every screen and also count regions in the HTML.
"""

from __future__ import annotations

import re
from typing import Final

from django import template
from django.conf import settings
from django.template.context import Context
from django.utils.html import format_html, format_html_join
from django.utils.safestring import SafeString, mark_safe

register = template.Library()

SLOTS: Final = ("R1", "R2", "R3", "R4")
TITLE_MODES: Final = ("", "shown", "hidden")
MAX_FIELDS_PER_STEP: Final = 4
_CONTROL: Final = re.compile(r"<(input|select|textarea)\b([^>]*)>", re.IGNORECASE)
_ATTRIBUTE: Final = re.compile(r"""([^\s=/>"']+)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+)))?""")
_NOT_A_FIELD: Final = frozenset({"hidden", "submit", "button"})


def _input_type(attributes: str) -> str:
    """The value of the ``type`` attribute proper, ignoring other attributes' values."""
    for match in _ATTRIBUTE.finditer(attributes):
        if match.group(1).lower() == "type":
            return (match.group(2) or match.group(3) or match.group(4) or "").strip().lower()
    return ""


def count_fields(html: str) -> int:
    """Visible form fields in rendered HTML (hidden inputs and buttons do not count)."""
    return sum(
        1
        for tag, attributes in _CONTROL.findall(html)
        if not (tag.lower() == "input" and _input_type(attributes) in _NOT_A_FIELD)
    )


class RegionBudgetError(Exception):
    """A screen used a region slot twice, an unknown slot, or too many fields in a step."""


def _used(context: Context) -> set[str]:
    used: set[str] | None = getattr(context, "_clinic_regions", None)
    if used is None:
        used = set()
        context._clinic_regions = used  # type: ignore[attr-defined]
    return used


@register.simple_block_tag(takes_context=True)
def region(context: Context, content: str, slot: str, label: str, title: str = "") -> SafeString:
    """One region card. Its label is the visible h2, except R1 (hidden unless ``title="shown"``).

    ``title`` is ``""`` (automatic), ``"shown"`` or ``"hidden"``; use ``"hidden"`` when the label
    would repeat the page heading or the region's only button. A hidden heading is still read by
    screen readers.
    """
    if slot not in SLOTS:
        raise RegionBudgetError(f"Unknown region slot {slot!r}; the slots are {SLOTS}.")
    if title not in TITLE_MODES:
        raise RegionBudgetError(f"Region {slot} title must be one of {TITLE_MODES}, not {title!r}.")
    used = _used(context)
    if slot in used:
        raise RegionBudgetError(f"Region {slot} is used twice on one screen.")
    used.add(slot)
    hidden = title == "hidden" or (title != "shown" and slot == "R1")
    return format_html(
        '<section class="region" data-region="{}" id="region-{}" aria-labelledby="region-{}-title">'
        '<h2 class="region-title{}" id="region-{}-title">{}</h2>{}</section>',
        slot,
        slot,
        slot,
        " visually-hidden" if hidden else "",
        slot,
        label,
        mark_safe(content),  # noqa: S308 - already rendered template content
    )


@register.simple_block_tag(takes_context=True)
def form_step(context: Context, content: str, number: int, total: int, label: str) -> SafeString:
    fields = count_fields(content)
    if fields > MAX_FIELDS_PER_STEP:
        raise RegionBudgetError(
            f"Form step {number} of {total} has {fields} fields; the budget is "
            f"{MAX_FIELDS_PER_STEP}."
        )

    # A connected stepper above the step label: each finished step is joined to the next by a
    # filled line, so the progress reads as one continuous track. Decorative (aria-hidden): the
    # step label below says the same in words.
    def state(step: int) -> str:
        return "done" if step < number else ("current" if step == number else "todo")

    stepper = format_html_join(
        "",
        '<li class="stepper-step is-{}"><span class="stepper-dot">{}</span></li>',
        ((state(step), "✓" if step < number else step) for step in range(1, total + 1)),
    )
    return format_html(
        '<div class="form-step" data-form-step="{}" data-of="{}" data-fields="{}">'
        '<ol class="stepper" aria-hidden="true">{}</ol>'
        '<p class="step-label">Step {} of {}: {}</p>{}</div>',
        number,
        total,
        fields,
        stepper,
        number,
        total,
        label,
        mark_safe(content),  # noqa: S308 - already rendered template content
    )


# The kind of a status text, so a badge's colour is never chosen ad hoc. Colour is a second cue;
# the text is always printed. Green is only "the server committed it, or it is in force".
STATUS_KINDS: Final = {
    # posted: the server committed it, or it is in force
    "Posted": "posted",
    "Approved": "posted",
    "Ordered": "posted",
    "Accepted": "posted",
    "In force": "posted",
    "Active": "posted",
    "Set up": "posted",
    "Reviewed": "posted",
    "Carried forward": "posted",
    "Return dispatched": "posted",
    "Credit recognized": "posted",
    # checking: waiting on the server or on another person
    "Awaiting verification": "checking",
    "Awaiting approval": "checking",
    "Awaiting review": "checking",
    "Awaiting confirmation": "checking",
    "Waiting for confirmation": "checking",
    "In progress": "checking",
    "Credit not yet recognized": "checking",
    # held: needs a look; never a cause, a loss or a fault
    "Held": "held",
    "Not supplied": "held",
    "Incomplete": "held",
    "Cause unresolved": "held",
    "Open, cause unresolved": "held",
    "Unmatched quantity": "held",
    "Unbilled usage": "held",
    "Bills exceed implied usage": "held",
    "Stock variance": "held",
    "Found stock": "held",
    "Differs": "held",
    "Unknown": "held",
    "Policy unknown": "held",
    "Expired": "held",
    "Not usable": "held",
    "Lender no longer holds this": "held",
    # info: a fact, not a verdict
    "Reversed": "info",
    "Quantities agree": "info",
    "Matches": "info",
    "Reported": "info",
    "Reported, not confirmed": "info",
    "Notified": "info",
    "Linked": "info",
    # refused: an action was refused
    "Refused": "refused",
    "Failed": "refused",
}
STATUS_KIND_NAMES: Final = frozenset({"draft", "posted", "checking", "held", "refused", "info"})


def status_kind(text: str) -> str:
    """The badge kind for a status text; anything not listed is neutral ``draft``."""
    label = text.strip()
    if label in STATUS_KINDS:
        return STATUS_KINDS[label]
    if label.startswith("Reversed by "):  # "Reversed by ISS-0001": the same fact as "Reversed"
        return "info"
    head = label.split(";")[0].split(",")[0].split(" (")[0].strip()  # "Posted (reversal)"
    return STATUS_KINDS.get(head, "draft")


@register.simple_tag
def status_badge(text: object, kind: str = "") -> SafeString:
    """A status as ``<span class="status status-KIND">Text</span>``; ``kind`` overrides the map."""
    label = "" if text is None else str(text)
    chosen = kind or status_kind(label)
    if chosen not in STATUS_KIND_NAMES:
        raise ValueError(f"Unknown status kind {chosen!r}")
    return format_html('<span class="status status-{}">{}</span>', chosen, label)


@register.simple_tag
def currency_code() -> str:
    """The code of the configured currency, the one the finance ``money`` filter formats in, so a
    sentence about amounts and the amounts beside it name the same unit."""
    return str(settings.CLINIC_CURRENCY.code)


@register.filter
def groups_of(value: object, size: int = 4) -> str:
    """A one-time secret in groups of ``size`` characters, so it can be read out and typed;
    authenticator apps ignore the spaces."""
    text = "" if value is None else str(value)
    return " ".join(text[start : start + size] for start in range(0, len(text), size))
