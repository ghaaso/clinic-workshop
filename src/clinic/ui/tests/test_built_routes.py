"""The guards and breadcrumbs of every built screen with a fixed address (``BUILT_ROUTES``).

These replace what the prototype route tests proved for the prototype addresses, now over the real
screens: a signed-out caller goes to sign-in, a signed-in person is let in by exactly the
capabilities the forest names for the screen and refused without them, a privileged capability
without the second step opens nothing, and a breadcrumb never links to a screen the viewer cannot
open. The screens' own tests cover what each screen does; this module covers the shared rule.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path

import pytest
from django.http.response import HttpResponseBase
from django.test import Client
from django.urls import Resolver404, resolve

from clinic.ui.forest import BUILT_ROUTES, NODE, holds, parse_needs

SETTINGS_DIR = Path(__file__).resolve().parents[2] / "settings"

pytestmark = pytest.mark.django_db
Make = Callable[[str, list[str]], Client]


def _opens(response: HttpResponseBase) -> bool:
    """The screen itself answered: a page, or a step to the record it needs first; never a refusal
    or a detour to sign-in or the second-step setup."""
    if response.status_code == 200:
        return True
    location = response["Location"] if response.status_code in (301, 302, 303, 307, 308) else ""
    return bool(location) and not location.startswith(("/login/", "/mfa/"))


def _crumb_links(html: str) -> list[str]:
    nav = html.split('aria-label="Breadcrumb"')[1].split("</nav>")[0]
    return re.findall(r'href="([^"]+)"', nav)


def _crumb_labels(html: str) -> list[str]:
    nav = html.split('aria-label="Breadcrumb"')[1].split("</nav>")[0]
    return [t.strip() for t in re.findall(r">([^<>]+)<", nav) if t.strip() not in {"", "/"}]


def _by_needs() -> dict[tuple[tuple[str, ...], ...], list[tuple[str, str]]]:
    """The built (glossary id, address) pairs grouped by what the forest says opens them."""
    groups: dict[tuple[tuple[str, ...], ...], list[tuple[str, str]]] = {}
    for glossary_id, address in BUILT_ROUTES.items():
        groups.setdefault(NODE[glossary_id].needs, []).append((glossary_id, address))
    return groups


def test_every_built_route_belongs_to_a_forest_node_that_names_its_capabilities() -> None:
    for glossary_id in BUILT_ROUTES:
        assert NODE[glossary_id].needs, glossary_id
    assert all(address.startswith("/") for address in BUILT_ROUTES.values())


def test_every_built_route_sends_a_signed_out_caller_to_sign_in() -> None:
    anonymous = Client()
    for address in BUILT_ROUTES.values():
        response = anonymous.get(address)
        assert response.status_code == 302, address
        assert response["Location"].startswith("/login/?next="), address
        assert response["Cache-Control"] == "no-store", address
    first = next(iter(BUILT_ROUTES.values()))
    assert anonymous.get(first, headers={"Accept": "application/json"}).status_code == 401


def test_a_signed_in_person_with_no_grants_is_forbidden_on_every_built_route(
    person: Make,
) -> None:
    client = person("syn-plain", [])
    for address in BUILT_ROUTES.values():
        assert client.get(address).status_code == 403, address


def test_each_built_screen_opens_for_exactly_the_capabilities_the_forest_names(
    person: Make, everything: list[str]
) -> None:
    """For every distinct requirement: a person holding every capability except those it names is
    refused, and a person holding just one of its alternatives is let in (a page, or a step to the
    record the screen needs first; never a refusal or a detour to sign-in)."""
    for number, (needs, addresses) in enumerate(_by_needs().items()):
        used = {name for alternative in needs for name in alternative}
        refused = person(f"syn-short{number}", [n for n in everything if n not in used])
        for _glossary_id, address in addresses:
            assert refused.get(address).status_code == 403, (address, needs)
        for position, alternative in enumerate(needs):
            admitted = person(f"syn-alt{number}x{position}", list(alternative))
            for glossary_id, address in addresses:
                # G05-26: the forest and the screens agree now, so the differences recorded when
                # the prototypes were retired (two stricter screens, three breadcrumbs) are gone:
                # every alternative the forest names opens the screen.
                opened = _opens(admitted.get(address))
                assert opened, (glossary_id, address, alternative)


def test_ui22_the_new_request_form_needs_purchase_request_and_approval_alone_does_not_open_it(
    person: Make,
) -> None:
    """G05-26 (UI-22): the forest allowed purchase.request or purchase.approve; the address is the
    new-request form, which only a requester can fill (approval is on the record page)."""
    assert NODE["UI-22"].needs == parse_needs("purchase.request")
    assert _opens(person("syn-requester", ["purchase.request"]).get("/purchases/request/"))
    approver = person("syn-approver", ["purchase.approve"])
    assert approver.get("/purchases/request/").status_code == 403


def test_ui59_the_approvals_screen_needs_pay_records_as_well_as_approval(person: Make) -> None:
    """G05-26 (UI-59): the forest named payroll.approve; the view also reads the pay records."""
    assert NODE["UI-59"].needs == parse_needs("payroll.read+payroll.approve")
    payer = person("syn-payer", ["payroll.read", "payroll.approve"])
    assert payer.get("/pay/approvals/").status_code == 200
    only_approves = person("syn-approver-only", ["payroll.approve"])
    assert only_approves.get("/pay/approvals/").status_code == 403
    only_reads = person("syn-reader-only", ["payroll.read"])
    assert only_reads.get("/pay/approvals/").status_code == 403


def test_ui46_the_forest_names_the_case_capability_the_link_screen_needs() -> None:
    """G05-26 (UI-46): the link screen opens with reference.record together with case.notify or
    case.close (reference.record alone does not open a case). S05 tests the guard itself in
    reconciliation/tests/test_review_round1.py (test_r13); the address carries a case id, so it is
    outside BUILT_ROUTES and this checks the forest's side."""
    needs = NODE["UI-46"].needs
    assert needs == parse_needs("reference.record+case.notify|reference.record+case.close")
    assert not holds({"reference.record"}, needs)
    assert holds({"reference.record", "case.notify"}, needs)
    assert holds({"reference.record", "case.close"}, needs)
    assert not holds({"case.notify", "case.close"}, needs)


def test_a_screen_whose_parent_the_viewer_cannot_open_has_no_link_to_it(person: Make) -> None:
    """G05-26: the trail of Add an item, Reorder review and Lines not supplied climbs only through
    screens the viewer can open, and still shows the parent to someone who can."""
    adder = person("syn-adder", ["catalogue.read", "catalogue.edit"])
    assert _crumb_labels(adder.get("/stock/items/new/").content.decode()) == ["Add an item"]
    stock_adder = person("syn-stock-adder", ["catalogue.read", "catalogue.edit", "stock.read"])
    page = stock_adder.get("/stock/items/new/").content.decode()
    assert _crumb_labels(page) == ["Stock", "Add an item"]
    assert _crumb_links(page) == ["/stock/"]

    orderer = person("syn-orderer", ["stock.read", "purchase.request"])
    assert _crumb_labels(orderer.get("/stock/reorder/").content.decode()) == ["Reorder review"]
    full = person("syn-orderer-stock", ["catalogue.read", "stock.read", "purchase.request"])
    page = full.get("/stock/reorder/").content.decode()
    assert _crumb_labels(page) == ["Stock", "Reorder review"]

    updater = person("syn-updater", ["order.line.update"])
    page = updater.get("/purchases/not-supplied/").content.decode()
    assert _crumb_labels(page) == ["Lines not supplied"]
    buyer = person("syn-buyer", ["order.line.update", "purchase.request"])
    page = buyer.get("/purchases/not-supplied/").content.decode()
    assert _crumb_labels(page) == ["Purchases", "Lines not supplied"]
    assert _crumb_links(page) == ["/purchases/"]


def test_a_restricted_capability_without_the_second_step_opens_nothing(
    password: str, frozen_clock: object
) -> None:
    from clinic.identity import services as identity

    user, _ = identity.console_bootstrap(
        "syn-nomfa",
        "SYN Nomfa",
        ["cash.close"],
        reason="synthetic",
        at=frozen_clock.now(),  # type: ignore[attr-defined]
    )
    user.set_password(password)
    user.must_change_password = False
    user.save()
    assert not user.mfa_enrolled
    client = Client()
    client.post("/login/", {"username": "syn-nomfa", "password": password})
    response = client.get("/money/cash-close/")  # UI-55, built by S07 (cash.close)
    # The session guard sends a privileged account without the second step to set it up first.
    assert response.status_code == 302 and response["Location"] == "/mfa/setup/"


def test_a_breadcrumb_links_only_to_screens_the_viewer_can_open(
    person: Make,
) -> None:
    """Gate finding U4: the path is the viewer's tree, not the glossary's global parents. For each
    distinct requirement, a person holding one alternative opens every built screen it names and
    every address in that page's breadcrumb must open for the same person (G05-26 removed the
    three recorded exceptions)."""
    checked = 0
    broken: list[tuple[str, tuple[str, ...], str]] = []
    for number, (needs, addresses) in enumerate(_by_needs().items()):
        client = person(f"syn-crumb{number}", list(needs[0]))
        for _glossary_id, address in addresses:
            response = client.get(address)
            if response.status_code != 200 or b'aria-label="Breadcrumb"' not in response.content:
                continue  # a redirecting screen, or one without a trail, has no path to check
            checked += 1
            broken += [
                (address, needs[0], href)
                for href in _crumb_links(response.content.decode())
                if client.get(href).status_code != 200
            ]
    assert broken == [], broken
    # 39 of the 40 built addresses then (S09 added six: UI-01 to UI-05, UI-63; S10 added UI-68),
    # measured 5 November 2026; it was 38 until G05-26 made the first alternative of UI-59
    # (payroll.read with payroll.approve) open its screen; the other address has no breadcrumb.
    # 42 of the 43 since G08-26 gave UI-69, UI-70 and UI-72 fixed addresses (6 November 2026).
    assert checked == 42, "pages with a breadcrumb that were opened and checked"
    finance = person("syn-fin", ["reference.record", "report.finance", "supplier.read"])
    html = finance.get("/bills/").content.decode()  # UI-17
    crumbs = _crumb_labels(html)
    assert crumbs == ["Bills"], "a finance operator without Stock access gets no Stock crumb"


def test_the_prototype_screens_are_gone() -> None:
    """The prototype mechanism was retired (UI track, 4 November 2026): no route, no setting."""
    for path in ("/prototype/", "/prototype/counts/", "/prototype/stock/adjust/"):
        with pytest.raises(Resolver404):
            resolve(path)
    # Not hasattr(settings, ...): that was already true under the test settings (the flag lived in
    # dev.py). Scan every settings module, so the flag cannot come back in any of them.
    for module in sorted(SETTINGS_DIR.glob("*.py")):
        assert "PROTOTYPE" not in module.read_text(encoding="utf-8"), module.name
