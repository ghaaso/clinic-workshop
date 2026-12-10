"""The task forest (A16, T23): one navigation tree per suggested role bundle.

``NODES`` is the whole forest as data, keyed by glossary ID and written to match the parent
column of docs/technical-plan/ui-state-glossary.md (a test compares them). A role's tree is
derived from it: a node is visible when the role holds the capabilities the glossary names for it
and sees its parent (``SURFACED`` screens hang from the top level instead), no level shows more
than four entries, and the later steps of a form (``FLOWS``) are reached with "Next", not from a
menu. When a level has too many entries the shortcut targets move to the shortcut bar and then
``GROUPS`` fold entries together; a group is a menu heading, one click, so every pruned detail
stays within two drill-down steps of the screen that pruned it.

Role shortcuts (Issue, Bills, Order, Receive, Count, Pay, Review) are navigation outside the
screen budget (Q-19 answers 6 and 7). The breadcrumb path is derived from the tree. Nothing here
is a screen, a route or a permission check: the server still enforces every capability on every
route.
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
from functools import cache, lru_cache
from typing import Final

from clinic.identity.capabilities import BUNDLES

ROOT: Final = "root"
MAX_ENTRIES: Final = 4  # categories per level (A16)
MAX_LEVELS: Final = 4  # screen levels for a routine task (A16 reopen trigger)
Needs = tuple[tuple[str, ...], ...]  # alternatives; each is a set of capabilities that all apply


def parse_needs(text: str) -> Needs:
    """``"a+b|c"`` means (a and b) or c; ``""`` means any signed-in person."""
    return tuple(tuple(part for part in alt.split("+") if part) for alt in text.split("|"))


def holds(capabilities: Collection[str], needs: Needs) -> bool:
    return any(all(name in capabilities for name in alt) for alt in needs)


@dataclass(frozen=True, slots=True)
class Node:
    id: str
    label: str
    parent: str
    needs: Needs
    slice: str
    provisional: bool = False  # the glossary leaves the capability "per S0x contract"; inherited


def _n(
    ident: str, label: str, parent: str, needs: str, slice_: str, *, provisional: bool = False
) -> Node:
    return Node(ident, label, parent, parse_needs(needs), slice_, provisional)


_CATALOGUE = "catalogue.read+stock.read"
_MONEY = "money.pay|expense.post|money.receive|cash.close"

NODES: Final[tuple[Node, ...]] = (
    _n("UI-01", "Overview", ROOT, "report.stock|report.finance", "S09"),
    _n("UI-02", "Review", "UI-01", "report.stock|report.finance", "S09"),
    _n("UI-03", "Stock watch", "UI-01", "report.stock", "S09"),
    _n("UI-04", "Purchasing", "UI-01", "report.stock", "S09"),
    _n("UI-05", "Money overview", "UI-01", "report.finance", "S09"),
    _n("UI-06", "Stock", ROOT, _CATALOGUE, "S01"),
    _n("UI-07", "Item", "UI-06", _CATALOGUE, "S01"),
    _n("UI-08", "Item identity", "UI-07", "catalogue.read+catalogue.edit", "S01"),
    _n("UI-09", "Item units", "UI-07", "catalogue.read+catalogue.edit", "S01"),
    _n("UI-10", "Reorder review", "UI-06", "stock.read+purchase.request", "S03"),
    _n("UI-11", "Returns and expiry", "UI-06", "stock.read", "S06"),
    _n("UI-12", "Return dispatch", "UI-11", "stock.adjust", "S06", provisional=True),
    _n("UI-13", "Expiry or damage adjustment", "UI-11", "stock.adjust", "S05"),
    _n("UI-14", "Issue", ROOT, "issue.create", "S04"),
    _n("UI-15", "Issue reference", "UI-14", "issue.create", "S04"),
    _n("UI-16", "Pending references", "UI-14", "issue.create|reference.record", "S04"),
    _n("UI-17", "Bills", "UI-06", "reference.record", "S04"),
    _n("UI-18", "Bill entry: source", "UI-17", "reference.record", "S04"),
    _n("UI-19", "Bill entry: details", "UI-17", "reference.record", "S04"),
    _n("UI-20", "Bill entry: item lines", "UI-17", "reference.record", "S04"),
    _n(
        "UI-21",
        "Purchases",
        ROOT,
        "purchase.request|receipt.create|receipt.post|receipt.verify|supplier.read",
        "S03",
    ),
    # G05-26: the address is the new-request form and its guard needs purchase.request; approval
    # happens on the record page, so purchase.approve alone does not open this screen.
    _n("UI-22", "Purchase request", "UI-21", "purchase.request", "S03"),
    _n("UI-23", "Receive: delivery", "UI-21", "receipt.create", "S03"),
    _n("UI-24", "Receive: quantities", "UI-21", "receipt.create", "S03"),
    _n("UI-25", "Receive: batch and expiry", "UI-21", "receipt.create", "S03"),
    _n("UI-26", "Receive: invoice and save", "UI-21", "receipt.create", "S03"),
    _n("UI-27", "Awaiting verification", "UI-21", "receipt.verify", "S03"),
    _n("UI-28", "Verify and post", "UI-27", "receipt.verify", "S03"),
    _n("UI-29", "Lines not supplied", "UI-21", "order.line.update", "S03"),
    _n("UI-30", "Line disposition", "UI-29", "order.line.update", "S03"),
    _n("UI-31", "Supplier", "UI-21", "supplier.read", "S03"),
    _n("UI-32", "Supplier schedule", "UI-31", "purchase.request", "S03", provisional=True),
    _n("UI-33", "Supplier invoice: identity", "UI-31", "invoice.post", "S06"),
    _n("UI-34", "Supplier invoice: matching", "UI-31", "invoice.post", "S06"),
    _n("UI-35", "Supplier credit", "UI-31", "credit.post", "S06"),
    _n("UI-36", "Counts", ROOT, "count.capture", "S05"),
    _n("UI-37", "Count: scope", "UI-36", "count.capture", "S05"),
    _n("UI-38", "Count: observations", "UI-36", "count.capture", "S05"),
    _n("UI-39", "Count review and adjustment", "UI-36", "stock.adjust", "S05"),
    _n("UI-40", "Reconciliation review", "UI-36", "reconciliation.review", "S05"),
    _n("UI-41", "Boundary lines", "UI-40", "reconciliation.review", "S05"),
    _n("UI-42", "Post count-derived usage", "UI-40", "reconciliation.review", "S05"),
    _n("UI-43", "Cases", "UI-36", "case.notify|case.close", "S05"),
    _n("UI-44", "Case follow-up", "UI-43", "case.notify|case.close", "S05"),
    _n("UI-45", "Case: notify", "UI-44", "case.notify", "S05"),
    # G05-26: S05's guard needs reference.record with a case capability (a case opens with
    # case.notify or case.close; reference.record alone does not open a case).
    _n(
        "UI-46",
        "Case: link record",
        "UI-44",
        "reference.record+case.notify|reference.record+case.close",
        "S05",
    ),
    _n("UI-47", "Case: reported cause", "UI-44", "case.close", "S05"),
    _n("UI-48", "Case: close", "UI-44", "case.close", "S05"),
    _n("UI-49", "Money", ROOT, _MONEY, "S06", provisional=True),
    _n("UI-50", "Pay supplier: payment", "UI-49", "money.pay", "S06"),
    _n("UI-51", "Pay supplier: allocations", "UI-49", "money.pay", "S06"),
    _n("UI-52", "Expense", "UI-49", "expense.post", "S07"),
    _n("UI-53", "Cash receipt", "UI-49", "money.receive", "S07"),
    _n("UI-54", "Internal transfer", "UI-49", "money.pay+money.receive", "S07", provisional=True),
    _n("UI-55", "Cash close", "UI-49", "cash.close", "S07"),
    _n("UI-56", "People", ROOT, "user.manage", "S01"),
    _n("UI-57", "Access grant", "UI-56", "user.manage", "S01"),
    _n("UI-58", "Pay", "UI-56", "payroll.read", "S08"),
    # G05-26: the view reads pay records as well as approving, so it needs both.
    _n("UI-59", "Pay accrual approval", "UI-58", "payroll.read+payroll.approve", "S08"),
    _n("UI-60", "History", ROOT, "audit.read", "S02"),
    _n("UI-61", "Document detail", "UI-60", "audit.read", "S02"),
    _n("UI-62", "Operation status", "originating form", "", "S02"),
    _n("UI-63", "Export", "UI-60", "data.export", "S09"),
    _n("UI-64", "Settings", ROOT, "clinic.configure", "S01"),
    _n("UI-65", "Clinic and locations", "UI-64", "clinic.configure", "S01"),
    _n(
        "UI-66",
        "Item mode and variance review level",
        "UI-64",
        "clinic.configure",
        "S05",
        provisional=True,
    ),
    _n("UI-67", "Return policy", "UI-64", "clinic.configure", "S06", provisional=True),
    _n("UI-68", "Import", "UI-64", "clinic.configure", "S10", provisional=True),
    # G08-26: the PROPOSED pay pages under Pay (people follow-up).
    _n("UI-69", "Staff records and periods", "UI-58", "payroll.read+payroll.write", "S08"),
    _n("UI-70", "Prepare a pay accrual", "UI-58", "payroll.read+payroll.write", "S08"),
    _n("UI-71", "Pay accrual record", "UI-58", "payroll.read", "S08"),
    _n("UI-72", "Record a payment", "UI-58", "payroll.read+payroll.pay+cash.full", "S08"),
)
NODE: Final = {node.id: node for node in NODES}

# Screens whose action changes records but whose capability the glossary leaves "per S0x contract"
# (marked ``provisional`` above). A write screen is never guarded by a read capability: each is
# guarded for now by an existing capability at least as strict as the write, and gets a PROPOSED
# capability name for the capability table (the root decides). Not in the registry, and not
# invented as a grant: ``requires`` accepts only registered names, so the interim guard is what the
# route uses until the owning slice registers the proposed name and swaps it in.
# Row: (proposed capability, interim guard from needs).
PROPOSED_CAPABILITIES: Final = {
    "UI-12": ("return.dispatch", "stock.adjust"),
    "UI-32": ("supplier.schedule", "purchase.request"),
    "UI-54": ("transfer.internal", "money.pay+money.receive"),
    "UI-66": ("item.mode", "clinic.configure"),
    "UI-67": ("return.policy", "clinic.configure"),
    "UI-68": ("import.stage", "clinic.configure"),
}
ORDER: Final = {node.id: position for position, node in enumerate(NODES)}

# Later steps of a form: reached with "Next" from the first step, never from a menu, and on the same
# level as it. UI-15 is also UI-14's glossary child; as step 2 of the issue it is a flow step.
FLOWS: Final = {
    "UI-08": ("UI-09",),
    "UI-14": ("UI-15",),
    "UI-18": ("UI-19", "UI-20"),
    "UI-23": ("UI-24", "UI-25", "UI-26"),
    "UI-33": ("UI-34",),
    "UI-37": ("UI-38",),
    "UI-50": ("UI-51",),
    # The accrual record follows the draft it opens, so Pay keeps at most four entries (G08-26).
    "UI-70": ("UI-71",),
}
FLOW_STEPS: Final = frozenset(step for steps in FLOWS.values() for step in steps)
FLOW_HUB: Final = {step: hub for hub, steps in FLOWS.items() for step in steps}

# Nodes reachable from a form's status area rather than from a menu: the page that checks a post.
OVERLAYS: Final = frozenset({"UI-62"})

# Screens a role can use without seeing their parent: Bills without the Stock list (the finance
# operator enters bill lines too) and Pay without the People list (the pay administrator).
SURFACED: Final = frozenset({"UI-17", "UI-58"})

# Last resort for a person who holds several bundles (the 2**6 - 1 mixes are tested): when the
# listed groups still leave more than four top-level entries, the last single entries fold into one
# heading with this label (owner decision USER-20: the global bar never shows more than four).
FALLBACK_GROUP: Final = "More"

# Entries that fold into a menu heading when a level would show more than four, applied in order.
GROUPS: Final = {
    ROOT: (
        ("Work", ("UI-06", "UI-14", "UI-21", "UI-36")),
        ("Admin", ("UI-56", "UI-60", "UI-64")),
        (FALLBACK_GROUP, ()),  # filled by build_tree when Work and Admin were not enough
    ),
    "UI-21": (("Deliveries", ("UI-23", "UI-27")), ("Orders", ("UI-22", "UI-29"))),
    "UI-49": (("Cash receipts and transfers", ("UI-53", "UI-54")),),
}

# Role shortcuts: (label, target). Outside the count (Q-19 answers 6 and 7); Review opens the
# Overview Review view. A role gets those whose target it can see.
SHORTCUTS: Final = (
    ("Issue", "UI-14"),
    ("Receive", "UI-23"),
    ("Count", "UI-37"),
    ("Pay", "UI-50"),
    ("Review", "UI-02"),
    ("Bills", "UI-17"),
    ("Order", "UI-10"),
)
SHORTCUT_TARGETS: Final = frozenset(target for _, target in SHORTCUTS)


@dataclass(frozen=True, slots=True)
class Role:
    key: str
    label: str
    landing: str
    capabilities: frozenset[str]


def _caps(bundle: str, *extra: str) -> frozenset[str]:
    return frozenset((*BUNDLES.get(bundle, ()), *extra))


# The suggested bundles of the contracts' role table (not staff assignments, Q-03). Beyond the
# code's bundle, each role also holds the separate or proposed grants its column of the table
# names, so that the screens that need them have a role to open them: the doctor reviewer holds
# every separate or proposed grant except payroll and infrastructure.
ROLES: Final = (
    Role("counter", "Counter", "UI-14", _caps("counter")),
    Role(
        "stock_coordinator",
        "Stock coordinator",
        "UI-06",
        _caps("stock_coordinator", "receipt.verify", "reconciliation.review", "case.notify"),
    ),
    Role("finance_operator", "Finance operator", "UI-49", _caps("finance_operator", "cash.close")),
    Role(
        "doctor_reviewer",
        "Doctor reviewer",
        "UI-01",
        _caps(
            "doctor_reviewer",
            "receipt.verify",
            "reconciliation.review",
            "case.notify",
            "case.close",
            "stock.adjust",
            "stock.reverse",
            "purchase.request",
            "purchase.approve",
            "reference.record",
            "order.line.update",
            "money.pay",
            "expense.post",
            "money.receive",
            "cash.close",
            "user.manage",
            "clinic.configure",
            "data.export",
        ),
    ),
    Role(
        "pay_administrator",
        "Pay administrator",
        "UI-58",
        frozenset(
            {
                "payroll.read",
                "payroll.write",
                "payroll.approve",
                "payroll.pay",
                "cash.full",
                "cash.close",
            }
        ),
    ),
    Role(
        "system_maintainer",
        "System maintainer",
        "UI-60",
        frozenset({"system.deploy", "system.backup", "system.recover", "audit.read"}),
    ),
)
ROLE: Final = {role.key: role for role in ROLES}


@dataclass(frozen=True, slots=True)
class Entry:
    """One line of a menu level: a screen, or a heading that opens a short list of screens."""

    label: str
    ids: tuple[str, ...]  # one screen id, or the members of a group

    @property
    def is_group(self) -> bool:
        return len(self.ids) > 1


@dataclass(frozen=True, slots=True)
class RoleTree:
    role: Role
    visible: frozenset[str]
    parent: dict[str, str]  # effective parent in this tree; ROOT for the top level
    entries: dict[str, tuple[Entry, ...]]  # per node (and ROOT): its menu lines
    demoted: frozenset[str]  # shortcut-only entries (left out of the top-level menu)
    shortcuts: tuple[tuple[str, str], ...]

    def top(self) -> tuple[Entry, ...]:
        return self.entries.get(ROOT, ())

    def children(self, node_id: str) -> tuple[str, ...]:
        """Screens one drill-down away: direct entries, the members of groups, flow steps."""
        found: list[str] = []
        for entry in self.entries.get(node_id, ()):
            found.extend(entry.ids)
        return tuple(found)

    def steps_below(self, node_id: str) -> dict[str, int]:
        """Drill-down steps from ``node_id`` to each screen under it (a group costs one step)."""
        steps: dict[str, int] = {}
        for entry in self.entries.get(node_id, ()):
            for member in entry.ids:
                steps[member] = 2 if entry.is_group else 1
        return steps

    def level(self, node_id: str) -> int:
        """Screen levels from the top menu: a top-level screen is level 1; groups and the later
        steps of a form add none."""
        node = FLOW_HUB.get(node_id, node_id)
        depth = 0
        while node != ROOT:
            depth += 1
            node = self.parent[node]
        return depth

    def reachable(self) -> frozenset[str]:
        """Screens reachable from the landing screen: the menu bar is on every screen, so the
        landing reaches the top level, then children, flow steps and shortcuts."""
        seen: set[str] = set()
        frontier = [self.role.landing, ROOT]
        frontier += [target for _, target in self.shortcuts]
        while frontier:
            current = frontier.pop()
            if current in seen:
                continue
            seen.add(current)
            frontier.extend(self.children(current))
            frontier.extend(FLOWS.get(current, ()))
        seen.discard(ROOT)
        return frozenset(seen)

    def path(self, node_id: str) -> tuple[str, ...]:
        """Screen ids from the top level down to ``node_id`` (the breadcrumb)."""
        node = FLOW_HUB.get(node_id, node_id)
        chain: list[str] = []
        while node != ROOT:
            chain.append(node)
            node = self.parent[node]
        chain.reverse()
        return (*chain, node_id) if node_id in FLOW_HUB else tuple(chain)


def visible_for(capabilities: Collection[str]) -> frozenset[str]:
    """Screens a holder of ``capabilities`` sees: those whose capabilities it holds and whose
    parent screen it sees too (a detail without its parent would have no way in), except the
    ``SURFACED`` screens, which hang from the top level when their parent is hidden."""
    seen: set[str] = set()
    for node in NODES:  # parents come before their children
        if node.id in OVERLAYS or not holds(capabilities, node.needs):
            continue
        if node.parent == ROOT or node.parent in seen or node.id in SURFACED:
            seen.add(node.id)
    return frozenset(seen)


def _fold(entries: list[Entry], groups: tuple[tuple[str, tuple[str, ...]], ...]) -> list[Entry]:
    """Fold members of each group into one heading, in order, until at most four lines remain."""
    for label, members in groups:
        if len(entries) <= MAX_ENTRIES:
            break
        present = [entry for entry in entries if entry.ids and entry.ids[0] in members]
        if len(present) < 2:
            continue
        position = entries.index(present[0])
        folded = Entry(label, tuple(entry.ids[0] for entry in present))
        entries = [entry for entry in entries if entry not in present]
        entries.insert(position, folded)
    return entries


@cache
def tree_for(role_key: str) -> RoleTree:
    return build_tree(ROLE[role_key])


@lru_cache(maxsize=512)
def tree_for_capabilities(capabilities: frozenset[str]) -> RoleTree:
    """The tree of whoever holds exactly these capabilities (a person may hold several bundles):
    the same rules as a role's tree, with no landing screen. Its top level is the global bar."""
    return build_tree(Role("person", "Signed-in person", "", capabilities))


def build_tree(role: Role) -> RoleTree:
    visible = visible_for(role.capabilities)
    parent = {
        node_id: NODE[node_id].parent if NODE[node_id].parent in visible else ROOT
        for node_id in visible
    }
    entries: dict[str, tuple[Entry, ...]] = {}
    demoted: set[str] = set()
    for holder in (ROOT, *sorted(visible, key=ORDER.__getitem__)):
        below = sorted(
            (n for n in visible if parent[n] == holder and n not in FLOW_STEPS),
            key=ORDER.__getitem__,
        )
        lines = [Entry(NODE[n].label, (n,)) for n in below]
        if holder == ROOT:
            for line in [x for x in lines if x.ids[0] in SHORTCUT_TARGETS - {role.landing}]:
                if len(lines) > MAX_ENTRIES:
                    lines.remove(line)
                    demoted.add(line.ids[0])
        lines = _fold(lines, GROUPS.get(holder, ()))
        if holder == ROOT and len(lines) > MAX_ENTRIES:
            singles = [line for line in lines if not line.is_group]
            tail = singles[MAX_ENTRIES - 1 - (len(lines) - len(singles)) :]
            folded = Entry(FALLBACK_GROUP, tuple(line.ids[0] for line in tail))
            lines = [line for line in lines if line not in tail] + [folded]
        if lines:
            entries[holder] = tuple(lines)
    shortcuts = tuple((label, target) for label, target in SHORTCUTS if target in visible)
    return RoleTree(role, visible, parent, entries, frozenset(demoted), shortcuts)


# --- routes and breadcrumbs -------------------------------------------------------------------

# Screens with a fixed address that exist today; a screen about one record has no fixed address and
# is linked from its list.
BUILT_ROUTES: Final = {
    "UI-06": "/stock/",
    "UI-56": "/people/",
    "UI-64": "/settings/",
    "UI-65": "/settings/clinic/",
    "UI-08": "/stock/items/new/",
    "UI-09": "/stock/items/new/units/",
    "UI-60": "/history/",  # S02 (merged 3 November 2026)
    "UI-10": "/stock/reorder/",  # S03
    "UI-21": "/purchases/",  # S03
    "UI-22": "/purchases/request/",  # S03
    "UI-23": "/purchases/receive/",  # S03
    "UI-27": "/purchases/awaiting-verification/",  # S03
    "UI-29": "/purchases/not-supplied/",  # S03
    "UI-49": "/money/",  # S07
    "UI-52": "/money/expense/",
    "UI-53": "/money/receipt/",
    "UI-54": "/money/transfer/",
    "UI-55": "/money/cash-close/",
    "UI-14": "/issue/",  # S04
    "UI-16": "/issue/pending/",
    "UI-17": "/bills/",
    "UI-18": "/bills/new/",
    "UI-11": "/stock/returns/",  # S06
    "UI-12": "/stock/returns/dispatch/",
    "UI-50": "/money/pay/",
    "UI-67": "/settings/return-policy/",
    "UI-13": "/stock/adjust/",  # S05
    "UI-36": "/counts/",
    "UI-37": "/counts/new/",
    "UI-43": "/cases/",
    "UI-66": "/settings/item-mode/",
    "UI-58": "/pay/",  # S08
    "UI-59": "/pay/approvals/",
    "UI-69": "/pay/staff/",  # G08-26 (UI-71, the accrual record, carries an id)
    "UI-70": "/pay/accruals/new/",
    "UI-72": "/pay/payments/new/",
    "UI-01": "/overview/",  # S09
    "UI-02": "/overview/review/",
    "UI-03": "/overview/stock/",
    "UI-04": "/overview/purchasing/",
    "UI-05": "/overview/money/",
    "UI-63": "/history/export/",
    "UI-68": "/settings/import/",  # S10
}


def breadcrumb(
    node_id: str,
    urls: dict[str, str] | None = None,
    capabilities: Collection[str] | None = None,
) -> list[dict[str, str]]:
    """The path to a screen as breadcrumb entries, the last one without a link.

    ``urls`` maps glossary IDs to further addresses that exist (a screen about one record passes
    its own); an ancestor without an address is shown as plain text. Without ``capabilities``
    this is the global path through the glossary's parents. With them it is the path in that
    person's tree: it climbs only through ancestors the person sees (the same rule as
    ``visible_for``), so no entry leads to a screen they cannot open.
    """
    known = {**BUILT_ROUTES, **(urls or {})}
    chain: list[str] = []
    node = FLOW_HUB.get(node_id, node_id)
    while node in NODE and node != ROOT:
        chain.append(node)
        node = NODE[node].parent if NODE[node].parent in NODE else ROOT
    chain.reverse()
    if node_id in FLOW_HUB:
        chain.append(node_id)
    if capabilities is not None:
        visible = visible_for(capabilities)
        kept = [node_id]
        for ancestor in reversed(chain[:-1]):
            if ancestor not in visible:
                break
            kept.append(ancestor)
        chain = list(reversed(kept))
    crumbs = [
        {"label": NODE[ident].label, **({"url": known[ident]} if ident in known else {})}
        for ident in chain
    ]
    if crumbs:
        crumbs[-1] = {"label": crumbs[-1]["label"]}
    return crumbs
