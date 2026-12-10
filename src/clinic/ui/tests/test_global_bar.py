"""The global navigation bar holds four items or fewer for every role (owner decision USER-20).

The bar is the top level of a person's task forest. A fifth item must fail: here for every bundle
and every mix of bundles (the forest), for the bar the templates are given, and in the rendered
page (``test_screens.check_page`` counts the top-level items of the Main navigation on every page
the tests render, and the browser test counts them in Chromium). "Your cover" and "Sign out" live
in the account menu under the person's name, role shortcuts in their own bar; neither is counted.
"""

from __future__ import annotations

from collections.abc import Callable
from itertools import combinations

import pytest
from django.test import Client

from clinic.ui import forest
from clinic.ui.context import MAX_BAR_ITEMS, bar_for, shortcuts_for
from clinic.ui.forest import ROLES, ROOT, build_tree, tree_for_capabilities
from clinic.ui.tests.test_screens import audit

Make = Callable[[str, list[str]], Client]


def mixes() -> list[tuple[str, frozenset[str]]]:
    """Every bundle alone and every combination of bundles (a person may hold several)."""
    found = []
    for size in range(1, len(ROLES) + 1):
        for chosen in combinations(ROLES, size):
            capabilities = frozenset().union(*(role.capabilities for role in chosen))
            found.append(("+".join(role.key for role in chosen), capabilities))
    return found


def test_the_forest_gives_four_top_level_entries_or_fewer_to_every_mix_of_bundles() -> None:
    assert len(mixes()) == 2 ** len(ROLES) - 1
    for name, capabilities in mixes():
        top = tree_for_capabilities(capabilities).top()
        assert 1 <= len(top) <= MAX_BAR_ITEMS, (name, [entry.label for entry in top])
        assert all(len(entry.ids) <= MAX_BAR_ITEMS for entry in top), name
        assert sum(entry.label == forest.FALLBACK_GROUP for entry in top) <= 1, name


def test_a_fifth_top_level_entry_would_fail_this_test(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without the Work and Admin headings the doctor reviewer's top level breaks the rule: the
    last-resort heading then holds five screens, which the test above refuses."""
    monkeypatch.setitem(forest.GROUPS, ROOT, ((forest.FALLBACK_GROUP, ()),))
    doctor = next(role for role in ROLES if role.key == "doctor_reviewer")
    top = build_tree(doctor).top()
    assert len(top) > MAX_BAR_ITEMS or any(len(entry.ids) > MAX_BAR_ITEMS for entry in top)


# The old prototypes=True case is gone with the setting: it asserted a subset of the assertions
# kept here (the Work members), so no expectation was lost.
def test_the_bar_the_templates_get_is_four_items_or_fewer_without_cover_or_sign_out() -> None:
    for name, capabilities in mixes():
        bar = bar_for(capabilities, "/")
        assert len(bar) <= MAX_BAR_ITEMS, (name, [item["label"] for item in bar])
        for item in bar:
            assert len(item.get("members", [])) <= MAX_BAR_ITEMS, (name, item["label"])
            assert item["label"] not in {"Your cover", "Sign out"}
        shortcuts = shortcuts_for(capabilities)
        assert all(s["label"] in {label for label, _ in forest.SHORTCUTS} for s in shortcuts)
    everyone = frozenset().union(*(role.capabilities for role in ROLES))
    bar = bar_for(everyone, "/")
    # Since S03 (gate G03-05) Purchases has a real address and since S05 Counts, so Work has three
    # members; Money has addresses since S07 (BUILT_ROUTES); the Overview since S09.
    assert [item["label"] for item in bar] == ["Overview", "Work", "Money", "Admin"]
    assert [m["label"] for m in bar[1]["members"]] == ["Stock", "Purchases", "Counts"]
    # History has an address since the S02 merge (3 November 2026, BUILT_ROUTES).
    assert [m["label"] for m in bar[3]["members"]] == ["People", "History", "Settings"]


def test_the_page_audit_counts_a_fifth_item_and_a_cover_link_in_the_bar() -> None:
    def page(items: str) -> str:
        return f'<nav aria-label="Main"><ul>{items}</ul></nav><nav aria-label="Account">x</nav>'

    four = "".join(f'<li><a href="/{n}/">item {n}</a></li>' for n in range(4))
    nested = (
        '<li><details><summary>Work</summary><ul><li><a href="/a/">a</a></li></ul></details></li>'
    )
    assert audit(page(four)).main_items == 4
    assert audit(page(four + '<li><a href="/covers/">Your cover</a></li>')).main_items == 5
    assert audit(page(nested * 4)).main_items == 4, "members of a heading are not extra items"
    assert "Your cover" in audit(page(four + '<li><a href="/c/">Your cover</a></li>')).main_text


@pytest.mark.django_db
def test_every_signed_in_page_has_four_items_or_fewer_and_the_account_menu_holds_cover_and_sign_out(
    person: Make,
) -> None:
    for role in ROLES:
        client = person(f"syn-bar-{role.key}".replace("_", "-"), sorted(role.capabilities))
        html = client.get("/covers/").content.decode()
        report = audit(html)
        assert report.main_items <= MAX_BAR_ITEMS, role.key
        assert "Your cover" not in report.main_text and "Sign out" not in report.main_text
        account = html.split('aria-label="Account"')[1].split("</nav>")[0]
        assert 'href="/covers/"' in account and "Sign out" in account, role.key
        assert 'aria-current="page"' in account, "the cover page is marked current"
