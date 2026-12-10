"""A static check of app.css for phone and laptop width (T23, decision A10).

There is no browser in the check, so nothing here renders a page: it reads the stylesheet and
fails on the things that cause horizontal scrolling or an unusable phone layout (a fixed width
wider than a phone, tables that do not stack, text that cannot wrap) and on rules that would break
keyboard use (hidden focus, visual reordering). A real rendering at phone and laptop widths stays a
manual check until S12 or until the owner approves a headless-browser development dependency; see
docs/application/ui-track.md.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

STATIC = Path(__file__).resolve().parents[1]
CSS = (STATIC / "static" / "clinic" / "app.css").read_text(encoding="utf-8")
BASE = (STATIC / "templates" / "clinic" / "base.html").read_text(encoding="utf-8")

PHONE_PX = 320  # the narrowest phone width the layout must fit without horizontal scrolling
STACK_AT_PX = 600  # tables become stacked rows at or below this width
_LENGTH = re.compile(r"^(-?[\d.]+)(px|rem|em|ch|vw|%)$")


@dataclass
class Rule:
    media: str  # "" outside any media query
    selector: str
    declarations: dict[str, str] = field(default_factory=dict)


def parse_css(text: str) -> list[Rule]:
    """Rules of a flat stylesheet with at most one level of @media nesting."""
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.DOTALL)
    rules: list[Rule] = []

    def read_block(source: str, media: str) -> None:
        position = 0
        while position < len(source):
            brace = source.find("{", position)
            if brace == -1:
                break
            head = source[position:brace].strip()
            depth, end = 1, brace + 1
            while depth and end < len(source):
                depth += {"{": 1, "}": -1}.get(source[end], 0)
                end += 1
            body = source[brace + 1 : end - 1]
            if head.startswith("@media"):
                read_block(body, head)
            elif not head.startswith("@"):
                rule = Rule(media, " ".join(head.split()))
                for declaration in body.split(";"):
                    if ":" in declaration:
                        name, _, value = declaration.partition(":")
                        rule.declarations[name.strip().lower()] = value.strip().lower()
                rules.append(rule)
            position = end

    read_block(text, "")
    return rules


RULES = parse_css(CSS)


_FIXED_PROPERTIES = ("width", "min-width", "flex-basis", "flex", "grid-template-columns")
_TOKEN = re.compile(r"(-?\d*\.?\d+)(px|rem|em)\b")


def fixed_lengths(value: str) -> list[float]:
    """Pixel sizes of every fixed length a declaration can force wide (rem and em at 16px).

    Fluid values (a percentage, ``vw``, ``min()``, ``clamp()``) are never fixed; anything else is
    scanned token by token, so ``!important``, ``calc(40rem + 2px)``, a ``flex`` shorthand and
    grid track lists are all seen (gate finding U6).
    """
    value = value.replace("!important", "").strip()
    if any(fluid in value for fluid in ("%", "vw", "min(", "clamp(")):
        return []
    return [float(number) * (1 if unit == "px" else 16) for number, unit in _TOKEN.findall(value)]


def _px(value: str) -> float | None:
    """A fixed length in pixels (rem and em at 16px), or None for anything fluid or unknown."""
    match = _LENGTH.match(value)
    if not match or match.group(2) in {"%", "vw", "ch"}:
        return None
    return float(match.group(1)) * (1 if match.group(2) == "px" else 16)


def _max_width_px(media: str) -> float | None:
    match = re.search(r"max-width:\s*([\d.]+)(px|rem|em)", media)
    return float(match.group(1)) * (1 if match.group(2) == "px" else 16) if match else None


def test_the_parser_reads_rules_and_media_blocks() -> None:
    rules = parse_css("a { color: red; } @media (max-width: 10px) { b { width: 5px; } }")
    assert [(r.media, r.selector, r.declarations) for r in rules] == [
        ("", "a", {"color": "red"}),
        ("@media (max-width: 10px)", "b", {"width": "5px"}),
    ]
    assert len(RULES) > 20


def test_the_page_declares_a_responsive_viewport() -> None:
    assert '<meta name="viewport" content="width=device-width, initial-scale=1">' in BASE


def test_no_element_has_a_fixed_width_wider_than_a_phone() -> None:
    for rule in RULES:
        for name in _FIXED_PROPERTIES:
            for fixed in fixed_lengths(rule.declarations.get(name, "")):
                if rule.selector != ".visually-hidden":
                    assert fixed <= PHONE_PX, (rule.selector, name, fixed)
    boxes = [r for r in RULES if r.selector == "*"]
    assert boxes and boxes[0].declarations.get("box-sizing") == "border-box"


def test_wide_content_can_shrink_and_long_words_wrap() -> None:
    body = next(r for r in RULES if r.selector == "body" and not r.media)
    assert body.declarations.get("overflow-wrap") in {"anywhere", "break-word"}
    main = next(r for r in RULES if r.selector == "main")
    assert main.declarations["max-width"].endswith("rem"), "the page column is capped, not fixed"
    field_rule = next(r for r in RULES if r.selector.startswith("input, select"))
    assert field_rule.declarations["width"] == "100%"
    for rule in RULES:
        assert rule.declarations.get("white-space") != "nowrap" or rule.selector == (
            ".visually-hidden"
        ), f"{rule.selector} cannot wrap, so it can force a horizontal scroll"
        assert "overflow-x" not in rule.declarations or (
            rule.declarations["overflow-x"] != "scroll"
        ), rule.selector


def test_tables_collapse_to_labelled_stacked_rows_at_phone_width() -> None:
    phone = [
        r for r in RULES
        if r.media and (_max_width_px(r.media) or 9999) <= STACK_AT_PX
    ]  # fmt: skip
    assert phone, f"a max-width media query at {STACK_AT_PX}px or below"
    stacking = next(r for r in phone if "td" in r.selector and "tr" in r.selector)
    assert stacking.declarations["display"] == "block"
    for part in ("table", "thead", "tbody", "tr", "th", "td"):
        assert part in stacking.selector.replace(",", " ").split()
    label = next(r for r in phone if r.selector == "td::before")
    assert label.declarations["content"] == 'attr(data-label) ": "'
    header = next(r for r in phone if r.selector == "thead")
    assert header.declarations["position"] == "absolute", (
        "kept for screen readers, not display:none"
    )
    assert "display" not in header.declarations


def test_the_header_and_navigation_stack_at_phone_width() -> None:
    phone = [r for r in RULES if r.media and (_max_width_px(r.media) or 9999) <= STACK_AT_PX]
    header = next(r for r in phone if r.selector == ".site-header")
    assert header.declarations["flex-direction"] == "column"


def test_keyboard_focus_is_visible_and_the_visual_order_is_the_document_order() -> None:
    focus = next(r for r in RULES if r.selector == ":focus-visible")
    assert "outline" in focus.declarations and focus.declarations["outline"] != "none"
    for rule in RULES:
        assert "order" not in rule.declarations, f"{rule.selector} reorders the tab order"
        outline = rule.declarations.get("outline", "")
        assert outline not in {"none", "0"} or ":focus" not in rule.selector, rule.selector
    skip = next(r for r in RULES if r.selector == ".skip-link:focus")
    assert skip.declarations["left"] == "0", "the skip link appears on focus"


def test_the_width_check_sees_what_a_plain_pattern_missed() -> None:
    wide = parse_css(
        ".a { width: 40rem !important; } .b { min-width: calc(40rem + 2px); } "
        ".c { flex: 0 0 40rem; } .d { flex-basis: 500px; } .e { grid-template-columns: 40rem 1fr; }"
    )
    for rule in wide:
        found = [
            x for name in _FIXED_PROPERTIES for x in fixed_lengths(rule.declarations.get(name, ""))
        ]
        assert found and max(found) > PHONE_PX, rule.selector
    fluid = parse_css(
        ".f { width: 100%; } .g { flex: 1 1 min(100%, 40rem); } .h { width: calc(100% - 2rem); } "
        ".i { grid-template-columns: repeat(auto-fit, minmax(min(100%, 12rem), 1fr)); }"
    )
    for rule in fluid:
        assert not [
            x for name in _FIXED_PROPERTIES for x in fixed_lengths(rule.declarations.get(name, ""))
        ], rule.selector


def test_a_one_cell_message_row_does_not_print_an_empty_column_label() -> None:
    phone = [r for r in RULES if r.media and (_max_width_px(r.media) or 9999) <= STACK_AT_PX]
    rule = next(r for r in phone if r.selector == "td[colspan]::before")
    assert rule.declarations["content"] == "none"
