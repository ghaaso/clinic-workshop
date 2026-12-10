"""Template context: the global navigation bar, role shortcuts and the account menu.

The bar is the top level of the signed-in person's task forest (A16, owner decision USER-20): at
most four items for every role and every mix of roles, taken from ``forest.tree_for_capabilities``.
An item is a screen, or a heading ("Work", "Admin") that opens a short list of screens when a level
would otherwise show more than four. Only screens that exist and have an address today are listed
(deny by default: what the person's capabilities do not show is not there). Everything else a
signed-in person needs sits outside the bar and outside the screen budget: role shortcuts (Issue,
Receive, Count, Pay, Review, Bills, Order) and the account menu under the person's name ("Your
cover", "Sign out").
"""

from __future__ import annotations

from typing import Any

from django.http import HttpRequest

MAX_BAR_ITEMS = 4
# Addresses that belong under a bar item without starting with its address: a supplier page is
# part of Purchases (P-18).
ALSO_UNDER = {"/purchases/": ("/suppliers/",)}


def _address(target: str) -> str | None:
    """The address a screen has today (``BUILT_ROUTES``), so a page never links to a screen that
    does not exist."""
    from clinic.ui.forest import BUILT_ROUTES

    return BUILT_ROUTES.get(target)


def shortcuts_for(capabilities: frozenset[str]) -> list[dict[str, str]]:
    """Role shortcuts: navigation outside the screen budget and outside the bar. A person gets
    those whose screen the forest shows for what they hold and that have an address today."""
    from clinic.ui.forest import SHORTCUTS, visible_for

    visible = visible_for(capabilities)
    found = []
    for label, target in SHORTCUTS:
        address = _address(target)
        if target in visible and address:
            found.append({"label": label, "url": address})
    return found


def bar_for(capabilities: frozenset[str], path: str) -> list[dict[str, Any]]:
    """The global bar for these capabilities: at most four items, each either a link
    (``url``) or a heading with its ``members`` (links). Items with no address yet are left out;
    a heading with one addressable member is shown as that member's link."""
    from clinic.ui.forest import NODE, tree_for_capabilities

    def link(target: str) -> dict[str, Any] | None:
        address = _address(target)
        if address is None:
            return None
        current = path.startswith((address, *ALSO_UNDER.get(address, ())))
        return {"label": NODE[target].label, "url": address, "current": current}

    items: list[dict[str, Any]] = []
    for entry in tree_for_capabilities(capabilities).top():
        links = [made for target in entry.ids if (made := link(target)) is not None]
        if not links:
            continue
        if len(entry.ids) == 1 or len(links) == 1:
            items.append(links[0])
        else:
            items.append(
                {
                    "label": entry.label,
                    "members": links,
                    "current": any(member["current"] for member in links),
                }
            )
    return items


def account_for(username: str, path: str) -> dict[str, Any]:
    """The menu under the person's name: cover, and signing out (outside the bar)."""
    return {
        "name": username,
        "items": [{"label": "Your cover", "url": "/covers/", "current": path == "/covers/"}],
    }


def navigation(request: HttpRequest) -> dict[str, object]:
    authority = getattr(request, "authority", None)
    bar: list[dict[str, Any]] = []
    shortcuts: list[dict[str, str]] = []
    account: dict[str, Any] | None = None
    if authority is not None and authority.authenticated:
        held = frozenset(authority.capabilities)
        shortcuts = shortcuts_for(held)
        bar = bar_for(held, request.path)
        account = account_for(authority.user.username, request.path)
    return {
        "nav_items": bar,
        "shortcuts": shortcuts,
        "account": account,
        "authority": authority,
        # D11-18: the "synthetic data only" marks show only while no real data is authorized.
        "synthetic_only": _AskedOnce(),
    }


class _AskedOnce:
    """True while no real data is authorized (``realdata.synthetic_everywhere``), asked once per
    page and only if the page tests it."""

    def __init__(self) -> None:
        self._answer: bool | None = None

    def __bool__(self) -> bool:
        if self._answer is None:
            from clinic.operations.realdata import synthetic_everywhere

            self._answer = synthetic_everywhere()
        return self._answer
