"""Breadcrumbs built with the viewer's capabilities (wave board G05-26).

A screen that writes its own trail names its parents by address. A parent the viewer cannot open
(a person who may add an item but not read stock has no Stock screen) must not be a link, so the
trail climbs only through screens the person's own tree shows, as ``forest.breadcrumb`` does with
``capabilities=`` and as ``issuing.views`` does for its screens.
"""

from __future__ import annotations

import re
from collections.abc import Collection
from typing import Final

from clinic.ui import forest

# A record page has no fixed address in the forest; its screen is the node named here.
_RECORD_PAGES: Final = ((re.compile(r"^/stock/items/[0-9a-f-]{36}/$"), "UI-07"),)


def _node_at(url: str) -> str | None:
    path = url.split("?", 1)[0]
    for node, address in forest.BUILT_ROUTES.items():
        if address == path:
            return node
    return next((node for pattern, node in _RECORD_PAGES if pattern.match(path)), None)


def climbable(capabilities: Collection[str], crumbs: list[dict[str, str]]) -> list[dict[str, str]]:
    """The trail from the current page up, stopping at the first parent the viewer cannot open.

    A parent that is a screen the forest knows is kept when the viewer holds that screen's own
    requirement (``forest.holds`` on its ``needs``), which is what its guard checks. It is not
    tested with ``forest.visible_for``: that also demands that the screen's own parent be visible,
    and a person who may open Lines not supplied but not Purchases would lose a working link.

    A crumb whose address the forest does not know (a record page such as a supplier) is kept
    without a check: this helper cannot tell what that page's guard asks, so the view that writes
    such a crumb leaves the address out itself for a viewer who may not open it (the purchasing
    views do so for the supplier page, which needs ``supplier.read``, D03-25). Only the screens
    in ``BUILT_ROUTES`` and the item page are filtered.
    """
    kept = crumbs[-1:]
    for crumb in reversed(crumbs[:-1]):
        node = _node_at(crumb["url"]) if "url" in crumb else None
        if node is not None and not forest.holds(capabilities, forest.NODE[node].needs):
            break
        kept.insert(0, crumb)
    return kept
