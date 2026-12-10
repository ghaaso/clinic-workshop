"""The template tags the design pass added: status kinds, badges, region titles, secrets."""

from __future__ import annotations

import pytest
from django.template import Context, Template

from clinic.ui.templatetags.ui_tags import (
    STATUS_KIND_NAMES,
    STATUS_KINDS,
    RegionBudgetError,
    groups_of,
    status_badge,
    status_kind,
)


def render(source: str, **context: object) -> str:
    return Template("{% load ui_tags %}" + source).render(Context(context))


def test_every_mapped_status_has_a_known_kind_and_unknown_text_is_neutral() -> None:
    assert set(STATUS_KINDS.values()) <= STATUS_KIND_NAMES
    assert status_kind("Posted") == "posted"
    assert status_kind("Awaiting verification") == "checking"
    assert status_kind("Cause unresolved") == "held"
    assert status_kind("Quantities agree") == "info", "never green: not verified or correct"
    assert status_kind("Reviewed; LCU 83.00 uncorrected") == "posted", "the head before ; decides"
    assert status_kind("Something new") == "draft"
    # G-UI-09: S04's lists print "Reversed by ISS-0001" and the reversal's own status is
    # "Posted (reversal)"; each reads as the status before the qualifier.
    assert status_kind("Reversed by ISS-0001") == "info"
    assert status_kind("Posted (reversal)") == "posted"


def test_the_badge_prints_the_text_and_refuses_an_unknown_kind() -> None:
    assert str(status_badge("Posted")) == '<span class="status status-posted">Posted</span>'
    assert "status-held" in str(status_badge("Reviewed", "held"))
    assert "&lt;" in str(status_badge("<b>")), "escaped, never marked safe"
    with pytest.raises(ValueError, match="Unknown status kind"):
        status_badge("x", "shiny")


def test_the_region_title_is_hidden_for_r1_shown_elsewhere_and_overridable() -> None:
    r1 = render('{% region "R1" "Context" %}x{% endregion %}')
    assert '<h2 class="region-title visually-hidden" id="region-R1-title">Context</h2>' in r1
    r2 = render('{% region "R2" "Count" %}x{% endregion %}')
    assert '<h2 class="region-title" id="region-R2-title">Count</h2>' in r2
    assert 'aria-labelledby="region-R2-title"' in r2 and "aria-label=" not in r2, (
        "labelled by the heading once, never announced twice"
    )
    assert "visually-hidden" in render('{% region "R3" "Items" title="hidden" %}x{% endregion %}')
    shown = render('{% region "R1" "Scope" title="shown" %}x{% endregion %}')
    assert "visually-hidden" not in shown
    with pytest.raises(RegionBudgetError, match="title must be one of"):
        render('{% region "R2" "Count" title="big" %}x{% endregion %}')


def test_a_secret_is_grouped_in_fours_without_changing_its_characters() -> None:
    assert groups_of("ABCDEFGHIJ") == "ABCD EFGH IJ"
    assert groups_of("", 4) == "" and groups_of(None) == ""
    assert groups_of("ABCDEFGHIJ").replace(" ", "") == "ABCDEFGHIJ"
