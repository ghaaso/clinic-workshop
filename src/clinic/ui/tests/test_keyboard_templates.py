"""Keyboard-only and label rules checked on the template sources (every template in the project).

The rendered-page audit (``test_screens.check_page``) covers the pages the tests render; this
scans the templates themselves so a control on a branch no test renders still cannot be a
pointer-only one: no event-handler attributes, no positive tab index, no ``div`` or ``span`` posing
as a button or link, no empty href, no script or inline style, every ``img`` described, every form
control either labelled in the template or built by the shared form partial. A static scan; not a
screen-reader test.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[2]
TEMPLATES = sorted(p for p in SRC.rglob("*.html") if "templates" in p.parts)

_EVENTS = "click|dblclick|keydown|keyup|keypress|mousedown|mouseup|mouseover|touchstart"
HANDLER = re.compile(rf"\son(?:{_EVENTS}|change|submit|focus|blur)\s*=", re.IGNORECASE)
POSITIVE_TABINDEX = re.compile(r"""tabindex\s*=\s*["']?[1-9]""", re.IGNORECASE)
FAKE_CONTROL = re.compile(
    r"""<(?:div|span|li|p)\b[^>]*\brole\s*=\s*["'](?:button|link|menuitem)""", re.IGNORECASE
)
EMPTY_HREF = re.compile(r"""href\s*=\s*["'](?:#?|javascript:[^"']*)["']""", re.IGNORECASE)
# The one script allowed: the same-origin clinic/app.js in base.html (theme switch, live password
# rules). Any other script element, inline or not, still fails.
SCRIPT = re.compile(
    r"""<script\b(?! src="\{% static 'clinic/app\.js' %\}"></script>)|\sstyle\s*=""", re.IGNORECASE
)
IMG = re.compile(r"<img\b[^>]*>", re.IGNORECASE)
CONTROL = re.compile(r"<(input|select|textarea)\b([^>]*)>", re.IGNORECASE)


def test_the_project_has_templates_to_scan() -> None:
    names = {p.name for p in TEMPLATES}
    assert {"base.html", "covers.html", "stock_list.html"} <= names
    assert len(TEMPLATES) >= 15


@pytest.mark.parametrize("path", TEMPLATES, ids=lambda p: f"{p.parent.name}/{p.name}")
def test_a_template_has_no_pointer_only_or_unnamed_control(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    assert not HANDLER.search(text), "event-handler attributes make pointer-only controls"
    assert not POSITIVE_TABINDEX.search(text), "a positive tab index reorders the keyboard path"
    assert not FAKE_CONTROL.search(text), "use a real button or link"
    assert not EMPTY_HREF.search(text), "a link goes somewhere"
    assert not SCRIPT.search(text), "no script and no inline style in templates"
    for image in IMG.findall(text):
        assert "alt=" in image, "an image needs alt text (empty if decorative)"
    for tag, attributes in CONTROL.findall(text):
        kind = re.search(r"""type\s*=\s*["']?(\w+)""", attributes)
        if tag.lower() == "input" and kind and kind.group(1).lower() in {"hidden", "submit"}:
            continue
        # A control is tied to a label by id, or built by a template tag or partial that does so.
        named = re.search(r"\bid\s*=|aria-label\s*=|\{\{", attributes)
        assert named, f"{path.name}: a control without an id or aria-label: <{tag}{attributes}>"


def test_every_control_in_the_shared_partials_is_labelled() -> None:
    form = (SRC / "ui" / "templates" / "clinic" / "_form.html").read_text(encoding="utf-8")
    assert '<label for="{{ field.id_for_label }}">' in form


UNSAFE = re.compile(r"\|\s*safe\b|autoescape\s+off|\bmark_safe\b|safeseq")
# The only marked-safe output of a template tag library: the region and form-step wrappers of
# ui_tags, whose bodies are the template's own already rendered markup (reasons recorded there).
UI_TAGS_MARK_SAFE_CALLS = 2


def test_no_template_or_tag_library_marks_text_safe_except_by_design() -> None:
    """Moved from the retired prototype test (which scanned only the prototype files): text from a
    record or a form reaches the page escaped. Templates and tag libraries are scanned."""
    libraries = sorted(SRC.rglob("templatetags/*.py"))
    assert libraries, "the tag libraries exist"
    for path in [*TEMPLATES, *libraries]:
        text = path.read_text(encoding="utf-8")
        if path.name == "ui_tags.py":
            # The import and the two wrapper calls are the only uses; any other pattern still fails.
            assert len(re.findall(r"\bmark_safe\(", text)) == UI_TAGS_MARK_SAFE_CALLS
            text = re.sub(r"\bmark_safe\b", "", text)
        assert not UNSAFE.search(text), str(path.relative_to(SRC))
