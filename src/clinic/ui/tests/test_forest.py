"""T23 drill-down and the per-role navigation trees (A16), checked against the glossary.

The forest in ``clinic.ui.forest`` is data written to match the glossary; this module parses the
glossary and fails on any difference, then checks the budget over every role's tree: at most four
entries per level, any pruned detail within two drill-down steps of the screen that pruned it, at
most four screen levels, and every glossary screen reachable from its role's landing screen.
"""

from __future__ import annotations

import pytest

from clinic.identity.capabilities import BUNDLES, CAPABILITIES
from clinic.ui.forest import (
    FLOW_HUB,
    FLOW_STEPS,
    FLOWS,
    GROUPS,
    MAX_ENTRIES,
    MAX_LEVELS,
    NODE,
    NODES,
    OVERLAYS,
    ROLE,
    ROLES,
    ROOT,
    SHORTCUT_TARGETS,
    SHORTCUTS,
    breadcrumb,
    holds,
    parse_needs,
    tree_for,
)
from clinic.ui.glossary import load_glossary

ROLE_KEYS = [role.key for role in ROLES]


def test_the_forest_has_exactly_the_glossary_rows_and_their_parents() -> None:
    rows = {row.id: row for row in load_glossary()}
    assert len(rows) == 72
    assert [node.id for node in NODES] == list(rows), "same rows in the glossary's order"
    for node in NODES:
        row = rows[node.id]
        assert node.parent == row.parent, node.id
        assert row.slice.startswith(node.slice), (node.id, row.slice)


# Capabilities the forest requires that the glossary row does not name, and ones the row names that
# the route does not require, each with the reason (gate finding U3: the comparison is now an
# equality, so dropping a capability or adding one fails unless it is listed here).
REQUIRED_BEYOND_GLOSSARY = {
    # S03 (gate G03-05, D03-19): a verifier-only person reaches UI-27 through the hub; the
    # glossary row UI-21 names receipt.verify since the S03 merge (4 November 2026).
    "UI-08": {"catalogue.read"},  # S01 (G01-19): the forms show similar items
    "UI-09": {"catalogue.read"},
    "UI-12": {"stock.adjust"},  # interim write guard: the glossary says "per S06 contract"
    "UI-32": {"purchase.request"},  # interim write guard ("per S03 contract")
    "UI-49": {"cash.close", "expense.post", "money.pay", "money.receive"},  # "per child node"
    "UI-54": {"money.pay", "money.receive"},  # interim write guard ("per S07 contract")
    "UI-64": {"clinic.configure"},  # "per S01 contract": S01 built it
    "UI-66": {"clinic.configure"},  # interim write guards ("per S05, S06, S10 contract")
    "UI-67": {"clinic.configure"},
    "UI-68": {"clinic.configure"},
}
NAMED_BUT_NOT_REQUIRED = {
    # Opening the screen needs the create half; the post half is an action on it, shown
    # unavailable to a viewer who lacks it (UI-15 does this from the viewer's capabilities).
    "UI-14": {"issue.post"}, "UI-15": {"issue.post"}, "UI-16": {"issue.post"},
    "UI-23": {"receipt.post"}, "UI-24": {"receipt.post"}, "UI-25": {"receipt.post"},
    "UI-26": {"receipt.post"},
    "UI-33": {"credit.post"}, "UI-34": {"credit.post"},  # invoices need invoice.post
    "UI-35": {"invoice.post"},  # credits need credit.post
    # UI-61: since the S02 merge the glossary names "the document type's own reverse
    # capability" rather than stock.reverse, so nothing specific is named beyond audit.read.
}  # fmt: skip


def test_each_nodes_capabilities_are_the_ones_the_glossary_names() -> None:
    rows = {row.id: row for row in load_glossary()}
    for node in NODES:
        named = rows[node.id].capability_names
        used = {name for alternative in node.needs for name in alternative}
        assert used <= set(CAPABILITIES), (node.id, used - set(CAPABILITIES))
        if node.id in OVERLAYS:
            assert node.needs == ((),), "any signed-in person may check an operation"
            continue
        assert used - named == REQUIRED_BEYOND_GLOSSARY.get(node.id, set()), node.id
        assert named - used == NAMED_BUT_NOT_REQUIRED.get(node.id, set()), node.id
        if node.provisional:
            assert "per S" in rows[node.id].capability or node.id == "UI-49", node.id


def test_needs_parsing_and_holding() -> None:
    needs = parse_needs("a+b|c")
    assert needs == (("a", "b"), ("c",))
    assert holds({"a", "b"}, needs) and holds({"c"}, needs)
    assert not holds({"a"}, needs)
    assert holds(set(), parse_needs("")), "an empty requirement means any signed-in person"


def test_the_six_suggested_bundles_each_have_a_tree_with_a_visible_landing_screen() -> None:
    assert ROLE_KEYS == [
        "counter", "stock_coordinator", "finance_operator", "doctor_reviewer",
        "pay_administrator", "system_maintainer",
    ]  # fmt: skip
    assert set(BUNDLES) <= set(ROLE_KEYS)
    for role in ROLES:
        assert role.landing in tree_for(role.key).visible, role.key
        assert holds(role.capabilities, NODE[role.landing].needs)


@pytest.mark.parametrize("role_key", ROLE_KEYS)
def test_no_level_shows_more_than_four_entries_and_a_group_holds_at_most_four(
    role_key: str,
) -> None:
    tree = tree_for(role_key)
    assert 1 <= len(tree.top()) <= MAX_ENTRIES
    for holder, entries in tree.entries.items():
        assert len(entries) <= MAX_ENTRIES, (role_key, holder, [e.label for e in entries])
        for entry in entries:
            assert len(entry.ids) <= MAX_ENTRIES, (role_key, holder, entry.label)
            if entry.is_group:
                assert entry.label in {label for label, _ in GROUPS.get(holder, ())}


@pytest.mark.parametrize("role_key", ROLE_KEYS)
def test_any_pruned_detail_is_within_two_drill_down_steps_and_four_levels(role_key: str) -> None:
    tree = tree_for(role_key)
    for holder in (ROOT, *tree.entries):
        for node_id, steps in tree.steps_below(holder).items():
            assert steps <= 2, (role_key, holder, node_id)
    for node_id in tree.visible:
        assert 1 <= tree.level(node_id) <= MAX_LEVELS, (role_key, node_id, tree.path(node_id))


@pytest.mark.parametrize("role_key", ROLE_KEYS)
def test_every_screen_a_role_can_open_is_reachable_from_its_landing_screen(role_key: str) -> None:
    tree = tree_for(role_key)
    assert tree.reachable() == tree.visible, tree.visible ^ tree.reachable()


def test_every_glossary_screen_is_in_the_tree_of_a_role_that_holds_its_capabilities() -> None:
    for node in NODES:
        if node.id in OVERLAYS:
            continue
        seeing = [role.key for role in ROLES if node.id in tree_for(role.key).visible]
        assert seeing, f"{node.id} {node.label}: no role's tree holds it"
        for key in seeing:
            assert holds(ROLE[key].capabilities, node.needs), (key, node.id)
            assert node.id in tree_for(key).reachable(), (key, node.id)
    # The operation-status page is reached from the status area of every posting form.
    assert OVERLAYS == {"UI-62"}


def test_a_flow_is_one_menu_entry_and_its_later_steps_are_reached_with_next() -> None:
    assert FLOW_STEPS == {"UI-09", "UI-15", "UI-19", "UI-20", "UI-24", "UI-25", "UI-26",
                          "UI-34", "UI-38", "UI-51", "UI-71"}  # fmt: skip
    for role_key in ROLE_KEYS:
        tree = tree_for(role_key)
        listed = {i for entries in tree.entries.values() for e in entries for i in e.ids}
        assert not listed & FLOW_STEPS, role_key
        for hub, steps in FLOWS.items():
            if hub in tree.visible:
                assert set(steps) <= tree.visible
    assert all(FLOW_HUB[step] in FLOWS for step in FLOW_STEPS)


def test_the_doctor_reviewer_needs_groups_and_the_counter_does_not() -> None:
    doctor = tree_for("doctor_reviewer")
    assert [e.label for e in doctor.top()] == ["Overview", "Work", "Money", "Admin"]
    assert [e.ids for e in doctor.top()][1] == ("UI-06", "UI-21", "UI-36")
    assert [e.ids for e in doctor.top()][3] == ("UI-56", "UI-60", "UI-64")
    counter = tree_for("counter")
    assert [e.label for e in counter.top()] == ["Overview", "Stock", "Issue"]
    assert not any(e.is_group for e in counter.top())


def test_issue_becomes_a_shortcut_when_a_role_has_too_many_top_level_entries() -> None:
    coordinator = tree_for("stock_coordinator")
    assert coordinator.demoted == {"UI-14"}
    assert [e.label for e in coordinator.top()] == ["Overview", "Stock", "Purchases", "Counts"]
    assert ("Issue", "UI-14") in coordinator.shortcuts
    assert coordinator.path("UI-14") == ("UI-14",)


def test_shortcuts_are_navigation_to_screens_the_role_can_see() -> None:
    assert {label for label, _ in SHORTCUTS} == {
        "Issue", "Receive", "Count", "Pay", "Review", "Bills", "Order",
    }  # fmt: skip
    for role_key in ROLE_KEYS:
        tree = tree_for(role_key)
        for label, target in tree.shortcuts:
            assert target in tree.visible and target in SHORTCUT_TARGETS, (role_key, label)
    names = {label for label, _ in tree_for("counter").shortcuts}
    assert {"Issue", "Bills", "Review"} <= names and "Pay" not in names
    names = {label for label, _ in tree_for("finance_operator").shortcuts}
    assert {"Pay", "Bills", "Review"} <= names and "Count" not in names
    assert {"Order", "Receive", "Count"} <= {x for x, _ in tree_for("stock_coordinator").shortcuts}
    assert tree_for("pay_administrator").shortcuts == ()


def test_review_is_a_shortcut_to_the_overview_review_view() -> None:
    assert dict(SHORTCUTS)["Review"] == "UI-02"
    assert NODE["UI-02"].parent == "UI-01" and NODE["UI-02"].label == "Review"


def test_breadcrumbs_come_from_the_tree_and_only_link_what_has_an_address() -> None:
    # S05 built Counts and Cases at fixed addresses; a case's pages carry its id, so they have none.
    assert breadcrumb("UI-45") == [
        {"label": "Counts", "url": "/counts/"}, {"label": "Cases", "url": "/cases/"},
        {"label": "Case follow-up"}, {"label": "Case: notify"},
    ]  # fmt: skip
    assert breadcrumb("UI-63") == [{"label": "History", "url": "/history/"}, {"label": "Export"}]
    # A per-record address passed by the caller (here a case's follow-up page) becomes a link.
    urls = {"UI-44": "/cases/7/"}
    assert breadcrumb("UI-45", urls) == [
        {"label": "Counts", "url": "/counts/"}, {"label": "Cases", "url": "/cases/"},
        {"label": "Case follow-up", "url": "/cases/7/"}, {"label": "Case: notify"},
    ]  # fmt: skip
    # A later step of a form is shown under its first step.
    assert [c["label"] for c in breadcrumb("UI-26")] == [
        "Purchases",
        "Receive: delivery",
        "Receive: invoice and save",
    ]
    assert breadcrumb("UI-06") == [{"label": "Stock"}]
    path = tree_for("doctor_reviewer").path("UI-45")
    assert path == ("UI-36", "UI-43", "UI-44", "UI-45")
    assert tree_for("doctor_reviewer").level("UI-45") == 4


def test_a_screen_whose_parent_the_role_cannot_see_attaches_higher() -> None:
    finance = tree_for("finance_operator")
    assert finance.parent["UI-17"] == ROOT, "Bills hangs from the top: finance cannot see Stock"
    assert "UI-06" not in finance.visible
    pay = tree_for("pay_administrator")
    assert pay.parent["UI-58"] == ROOT and pay.level("UI-59") == 2


# What each screen needs, written out once and read against the glossary's capability column (the
# comment shows the cell). Reading rule, recorded in docs/application/ui-track.md: "a|b" means any
# of the sets; "x+y" means all of them. A list or landing screen several roles use takes the
# alternatives (a semicolon between capabilities of different roles); a screen one person must hold
# both for takes both (UI-06, UI-10). The action that needs the second capability (post, reverse,
# credit) is unavailable on the screen, not a reason to hide it. This table exists so a changed or
# weakened requirement in ``forest.py`` cannot pass unnoticed.
EXPECTED_NEEDS = {
    "UI-01": "report.stock|report.finance",  # report.stock; report.finance (permitted)
    "UI-02": "report.stock|report.finance",  # report.stock; report.finance
    "UI-03": "report.stock",  # report.stock
    "UI-04": "report.stock",  # report.stock
    "UI-05": "report.finance",  # report.finance (permitted)
    "UI-06": "catalogue.read+stock.read",  # catalogue.read; stock.read
    "UI-07": "catalogue.read+stock.read",  # catalogue.read; stock.read
    "UI-08": "catalogue.read+catalogue.edit",  # catalogue.edit
    "UI-09": "catalogue.read+catalogue.edit",  # catalogue.edit
    "UI-10": "stock.read+purchase.request",  # stock.read; purchase.request
    "UI-11": "stock.read",  # stock.read; return dispatch per S06 contract
    "UI-12": "stock.adjust",  # per S06 contract
    "UI-13": "stock.adjust",  # stock.adjust
    "UI-14": "issue.create",  # issue.create/post
    "UI-15": "issue.create",  # issue.create/post
    "UI-16": "issue.create|reference.record",  # issue.create/post; reference.record
    "UI-17": "reference.record",  # reference.record (PROPOSED capability)
    "UI-18": "reference.record",  # reference.record (PROPOSED capability)
    "UI-19": "reference.record",  # reference.record (PROPOSED capability)
    "UI-20": "reference.record",  # reference.record (PROPOSED capability)
    "UI-21": "purchase.request|receipt.create|receipt.post|receipt.verify|supplier.read",
    "UI-22": "purchase.request",  # G05-26 (was purchase.request|purchase.approve)
    "UI-23": "receipt.create",  # receipt.create/post
    "UI-24": "receipt.create",  # receipt.create/post
    "UI-25": "receipt.create",  # receipt.create/post
    "UI-26": "receipt.create",  # receipt.create/post
    "UI-27": "receipt.verify",  # receipt.verify (PROPOSED capability)
    "UI-28": "receipt.verify",  # receipt.verify (PROPOSED capability)
    "UI-29": "order.line.update",  # order.line.update (PROPOSED capability)
    "UI-30": "order.line.update",  # order.line.update (PROPOSED capability)
    "UI-31": "supplier.read",  # supplier.read
    "UI-32": "purchase.request",  # per S03 contract
    "UI-33": "invoice.post",  # invoice/credit.post
    "UI-34": "invoice.post",  # invoice/credit.post
    "UI-35": "credit.post",  # invoice/credit.post
    "UI-36": "count.capture",  # count.capture
    "UI-37": "count.capture",  # count.capture
    "UI-38": "count.capture",  # count.capture
    "UI-39": "stock.adjust",  # stock.adjust
    "UI-40": "reconciliation.review",  # reconciliation.review (PROPOSED capability)
    "UI-41": "reconciliation.review",  # reconciliation.review (PROPOSED capability)
    "UI-42": "reconciliation.review",  # reconciliation.review (PROPOSED capability)
    "UI-43": "case.notify|case.close",  # case.notify; case.close
    "UI-44": "case.notify|case.close",  # case.notify; case.close
    "UI-45": "case.notify",  # case.notify (PROPOSED capability)
    # G05-26 (was reference.record): S05's guard needs it with a case capability.
    "UI-46": "reference.record+case.notify|reference.record+case.close",
    "UI-47": "case.close",  # case.close
    "UI-48": "case.close",  # case.close
    "UI-49": "money.pay|expense.post|money.receive|cash.close",  # per child node
    "UI-50": "money.pay",  # money.pay
    "UI-51": "money.pay",  # money.pay
    "UI-52": "expense.post",  # expense.post
    "UI-53": "money.receive",  # money.receive
    "UI-54": "money.pay+money.receive",  # per S07 contract
    "UI-55": "cash.close",  # cash.close
    "UI-56": "user.manage",  # user.manage (nonprivileged)
    "UI-57": "user.manage",  # user.manage
    "UI-58": "payroll.read",  # payroll.read
    "UI-59": "payroll.read+payroll.approve",  # G05-26 (was payroll.approve)
    "UI-60": "audit.read",  # audit.read (scoped)
    "UI-61": "audit.read",  # audit.read; stock.reverse
    "UI-62": "",  # session
    "UI-63": "data.export",  # data.export
    "UI-64": "clinic.configure",  # per S01 contract
    "UI-65": "clinic.configure",  # clinic.configure
    "UI-66": "clinic.configure",  # per S05 contract
    "UI-67": "clinic.configure",  # per S06 contract
    "UI-68": "clinic.configure",  # per S10 contract
    "UI-69": "payroll.read+payroll.write",  # payroll.read; payroll.write
    "UI-70": "payroll.read+payroll.write",  # payroll.read; payroll.write
    "UI-71": "payroll.read",  # payroll.read
    "UI-72": "payroll.read+payroll.pay+cash.full",  # payroll.read; payroll.pay; cash.full
}


def test_each_screens_requirement_is_the_one_reviewed_against_the_glossary() -> None:
    assert set(EXPECTED_NEEDS) == set(NODE)
    for ident, text in EXPECTED_NEEDS.items():
        assert NODE[ident].needs == parse_needs(text), ident


def test_a_screen_that_changes_records_is_never_guarded_by_a_read_capability() -> None:
    """Gate finding U1: a provisional write screen once inherited its parent's read capability, so
    a counter user could open the return dispatch with an enabled post button. Each such screen is
    guarded by an existing write-level capability and carries a PROPOSED capability name."""
    from clinic.ui.forest import PROPOSED_CAPABILITIES

    provisional = {node.id for node in NODES if node.provisional}
    assert provisional == set(PROPOSED_CAPABILITIES) | {"UI-49"}
    for ident, (proposed, interim) in PROPOSED_CAPABILITIES.items():
        assert proposed not in CAPABILITIES, "a proposal, not a registered capability"
        assert NODE[ident].needs == parse_needs(interim), ident
        used = {name for alternative in NODE[ident].needs for name in alternative}
        assert used and not any(name.endswith(".read") for name in used), (ident, used)
    # The two screens named in the gate review, opened with only the capability they used to need.
    assert not holds({"stock.read"}, NODE["UI-12"].needs)
    assert not holds({"supplier.read"}, NODE["UI-32"].needs)
    assert not holds({"cash.close"}, NODE["UI-54"].needs)


def test_every_screen_below_the_top_is_listed_under_its_parent_within_two_steps() -> None:
    """The drill-down claim, checked as presence: a screen the role can see must be one entry (or
    one group member) under the screen that pruned it, or be the next step of a form."""
    for role in ROLES:
        tree = tree_for(role.key)
        for ident in tree.visible:
            if ident in FLOW_STEPS:
                assert ident in FLOWS[FLOW_HUB[ident]], (role.key, ident)
                continue
            if ident in tree.demoted:  # left out of the menu on purpose: a shortcut leads to it
                assert ident in {target for _, target in tree.shortcuts}, (role.key, ident)
                continue
            parent = tree.parent[ident]
            listed = tree.steps_below(parent)
            assert ident in listed and listed[ident] in {1, 2}, (role.key, parent, ident)
