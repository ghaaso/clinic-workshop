"""Role shortcuts (Issue, Receive, Count, Pay, Review, Bills, Order) are navigation, not regions.

A shortcut appears only for a screen the person's capabilities open in the forest and only when
that screen has an address today (``BUILT_ROUTES``), so a page lists no shortcut to a screen that
does not exist.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest
from django.test import Client

from clinic.identity.capabilities import BUNDLES
from clinic.ui.context import shortcuts_for
from clinic.ui.forest import BUILT_ROUTES
from clinic.ui.screens import BY_KEY
from clinic.ui.tests.test_screens import check_page

pytestmark = pytest.mark.django_db
Make = Callable[[str, list[str]], Client]


# The old prototypes=True cases are gone with the setting: their shortcut labels were identical to
# the prototypes=False ones because every shortcut target (UI-37 included) is in BUILT_ROUTES.
def _labels(capabilities: list[str]) -> list[str]:
    return [s["label"] for s in shortcuts_for(frozenset(capabilities))]


def test_a_counter_gets_issue_review_and_bills() -> None:
    labels = _labels(list(BUNDLES["counter"]))
    assert labels == ["Issue", "Review", "Bills"], (
        "Review has an address since S09; Pay, Count, Order need more"
    )


def test_a_stock_coordinator_gets_issue_receive_count_bills_and_order() -> None:
    labels = _labels(list(BUNDLES["stock_coordinator"]))
    assert labels == ["Issue", "Receive", "Count", "Review", "Bills", "Order"]


def test_every_shortcut_points_at_a_built_screen() -> None:
    """Only built screens have shortcuts: S03's Receive (UI-23) and Order (UI-10), S04's Issue
    (UI-14) and Bills (UI-17), S06's Pay (UI-50) and S05's Count (UI-37)."""
    for name, bundle in BUNDLES.items():
        shortcuts = shortcuts_for(frozenset(bundle))
        labels = {s["label"] for s in shortcuts}
        assert labels <= {"Issue", "Receive", "Count", "Review", "Bills", "Order", "Pay"}, name
        # Guards _address: it fails only if shortcuts start to take addresses from another source.
        assert all(s["url"] in BUILT_ROUTES.values() for s in shortcuts), name
    assert _labels(["receipt.create", "count.capture", "money.pay"]) == [
        "Receive",
        "Count",
        "Pay",
    ]
    count = [s for s in shortcuts_for(frozenset(["count.capture"])) if s["label"] == "Count"]
    assert count == [{"label": "Count", "url": "/counts/new/"}]
    pay = [s for s in shortcuts_for(frozenset(["money.pay"])) if s["label"] == "Pay"]
    assert pay == [{"label": "Pay", "url": "/money/pay/"}]


def test_pay_and_receive_appear_for_those_who_may_use_them() -> None:
    labels = _labels(["money.pay", "receipt.create", "count.capture"])
    assert labels == ["Receive", "Count", "Pay"]


def test_the_shortcut_bar_is_labelled_navigation_outside_the_regions(person: Make) -> None:
    client = person("syn-counter", [*BUNDLES["counter"]])
    html = client.get("/stock/").content.decode()
    assert 'nav aria-label="Shortcuts"' in html
    assert 'href="/issue/"' in html and 'href="/bills/"' in html
    check_page(html, BY_KEY["stock"].regions)  # still four regions: shortcuts are not counted
