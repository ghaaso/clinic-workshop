"""S06 screens: supplier invoice (UI-33, UI-34), credit (UI-35), pay (UI-50, UI-51), returns
(UI-11, UI-12), return policy (UI-67) and the supplier page's statement (UI-31).

Every route refuses anonymous and unauthorized callers; every page stays in its registered
regions (the S01 structural audit); and the flows work through the views the way a person would
use them, ending in Operation status. Everything is synthetic (SYN- names, LCU/2); this is
server-rendered HTML, not a usability test.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from html.parser import HTMLParser
from typing import Any

import pytest
from django.test import Client

from clinic.finance import supplier_money, supplier_statement, suppliers
from clinic.finance.models import (
    ReturnSettlementLink,
    SupplierCredit,
    SupplierInvoice,
)
from clinic.finance.supplier_testing import (
    FINANCE_CAPABILITIES,
    STOCK_CAPABILITIES,
    SupplierWorld,
)
from clinic.finance.testing import CASH_CAPABILITIES, make_person
from clinic.identity.models import User
from clinic.identity.testing import Clock, enrol, sign_in_client
from clinic.inventory import ledger as stock_ledger
from clinic.operations.testing import lcu
from clinic.purchasing import orders, returns
from clinic.purchasing.models import DeliveryCheckLine, SupplierReturnLine
from clinic.ui.forest import BUILT_ROUTES
from clinic.ui.screens import BY_KEY
from clinic.ui.tests.test_screens import check_page

pytestmark = pytest.mark.django_db

ANY = uuid.UUID(int=1)
EVERYTHING = sorted({*FINANCE_CAPABILITIES, *STOCK_CAPABILITIES, *CASH_CAPABILITIES})
# (address with a placeholder id, the capability that screen needs, registry key)
ROUTES = [
    (f"/suppliers/{ANY}/invoice/", "invoice.post", "supplier_invoice_identity"),
    (f"/suppliers/invoices/{ANY}/", "invoice.post", "supplier_invoice_matching"),
    (f"/suppliers/{ANY}/credit/", "credit.post", "supplier_credit"),
    ("/money/pay/", "money.pay", "pay_supplier"),
    ("/money/pay/allocate/", "money.pay", "pay_allocations"),
    ("/stock/returns/", "stock.read", "returns"),
    ("/stock/returns/dispatch/", "stock.adjust", "return_dispatch"),
    ("/settings/return-policy/", "clinic.configure", "return_policy"),
]


def signed_in(user: User, password: str, clock: Clock) -> Client:
    user.set_password(password)
    user.must_change_password = False
    user.save()
    enrol(user, clock.now())
    return sign_in_client(user, password, clock)


@dataclass
class Crew:
    clerk: Client  # invoice.post, credit.post, money.pay, supplier.read
    reviewer: Client  # the same capabilities: the second person who reviews a variance
    keeper: Client  # stock.read, stock.adjust, supplier.read
    receiver: Client  # receipt.create, supplier.read only
    poster: Client  # clinic.configure, money.pay, no supplier.read
    power: Client  # every capability


@pytest.fixture
def world(supplier_world: SupplierWorld) -> SupplierWorld:
    return supplier_world


@pytest.fixture
def crew(world: SupplierWorld, password: str, frozen_clock: Clock) -> Crew:
    power = make_person("syn-power", EVERYTHING, world.at)
    return Crew(
        clerk=signed_in(world.clerk, password, frozen_clock),
        reviewer=signed_in(world.reviewer, password, frozen_clock),
        keeper=signed_in(world.keeper, password, frozen_clock),
        receiver=signed_in(world.receiver, password, frozen_clock),
        poster=signed_in(world.cash.poster, password, frozen_clock),
        power=signed_in(power, password, frozen_clock),
    )


def hidden(html: str, name: str) -> str:
    found = re.findall(rf'name="{name}" value="([^"]*)"', html)
    assert found, f"no hidden {name}"
    return str(found[0])


def operation_of(response: Any) -> str:
    assert response.status_code == 302, response.content.decode()[:3000]
    location: str = response["Location"]
    assert re.fullmatch(r"/operations/[0-9a-f-]{36}/", location), location
    return location


def page(client: Client, address: str, key: str) -> str:
    response = client.get(address)
    assert response.status_code == 200, (address, response.status_code)
    html = response.content.decode()
    check_page(html, BY_KEY[key].regions)
    return html


@dataclass
class Scanned:
    """One ``<form>`` of a rendered page: how it sends, what it carries and what is visible."""

    method: str
    action: str
    hidden: dict[str, str] = field(default_factory=dict)
    visible: list[str] = field(default_factory=list)
    steps: list[str] = field(default_factory=list)


class _Scan(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.forms: list[Scanned] = []
        self._open: Scanned | None = None
        self._label = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = {k: v or "" for k, v in attrs}
        if tag == "form":
            self._open = Scanned(a.get("method", "get").lower(), a.get("action", ""))
            self.forms.append(self._open)
        elif self._open is None:
            return
        elif tag == "input":
            kind = a.get("type", "text").lower()
            if kind == "hidden":
                self._open.hidden[a.get("name", "")] = a.get("value", "")
            elif kind not in ("submit", "button"):
                self._open.visible.append(a.get("name", ""))
        elif tag in ("select", "textarea"):
            self._open.visible.append(a.get("name", ""))
        elif tag == "p" and "step-label" in a.get("class", ""):
            self._label = True

    def handle_data(self, data: str) -> None:
        if self._label and self._open is not None:
            self._open.steps.append(data.split(":")[0])
            self._label = False

    def handle_endtag(self, tag: str) -> None:
        if tag == "form":
            self._open = None


def scan_forms(html: str) -> list[Scanned]:
    scanner = _Scan()
    scanner.feed(html)
    return scanner.forms


def stepped(html: str) -> Scanned:
    """The one form of the page that is a step of a task (the page has exactly one)."""
    found = [f for f in scan_forms(html) if f.steps]
    assert len(found) == 1, [f.steps for f in found]
    return found[0]


def step_label(html: str) -> str:
    return stepped(html).steps[0]


def go(client: Client, path: str, html: str, **values: str) -> tuple[Any, dict[str, str]]:
    """Fill the page's step form as a browser would (its hidden values plus the entered ones)
    and send it the way the form says: a GET to the same page, or a POST to its action."""
    form = stepped(html)
    data = {**form.hidden, **values}
    if form.method == "get":
        return client.get(path, data), data
    return client.post(form.action, data), data


def posted_invoice(
    world: SupplierWorld,
    total: int = 12_000,
    reference: str = "SYN-INV-1",
    qty: str = "10",
    lot: str = "SYN-LOT-A",
) -> Any:
    """A receipt of ``qty`` and the standing invoice for all of it (maker: the clerk; its
    price is the delivery's first, so the reviewer posts it)."""
    line = world.receive(qty, lot=lot)
    draft = suppliers.start_invoice(
        world.authority(), supplier=world.supplier, reference=reference,
        invoice_date=date(2026, 11, 3), stated_total=lcu(total),
    )  # fmt: skip
    suppliers.add_line(world.authority(), draft.pk, draft.version, amount=lcu(total),
                       receipt_line_id=line.pk, quantity=qty)  # fmt: skip
    world.post_invoice(draft)
    return SupplierInvoice.objects.get(pk=draft.pk).obligation


# --- access -----------------------------------------------------------------------------------


@pytest.mark.parametrize(("address", "capability", "key"), ROUTES, ids=lambda v: str(v)[:40])
def test_a_route_refuses_anonymous_and_unauthorized_callers(
    world: SupplierWorld, password: str, frozen_clock: Clock, address: str, capability: str,
    key: str,
) -> None:  # fmt: skip
    anonymous = Client()
    for method in ("get", "post"):
        response = getattr(anonymous, method)(address)
        assert response.status_code == 302, (method, address)
        assert response["Location"].startswith("/login/?next="), address
        as_json = getattr(anonymous, method)(address, headers={"accept": "application/json"})
        assert as_json.status_code == 401, (method, address)
    outsider = signed_in(make_person("syn-outsider", ["audit.read"], world.at), password,
                         frozen_clock)  # fmt: skip
    # Holding every other capability is not enough: each screen needs its own.
    held = [c for c in EVERYTHING if c != capability]
    lacking = signed_in(make_person("syn-without", held, world.at), password, frozen_clock)
    for client in (outsider, lacking):
        for method in ("get", "post"):
            response = getattr(client, method)(address, {"key": str(uuid.uuid4())})
            assert response.status_code == 403, (method, address)
            assert "FORBIDDEN" in response.content.decode()


def test_the_registry_and_built_routes_name_the_s06_screens(crew: Crew) -> None:
    assert {k: BUILT_ROUTES[k] for k in ("UI-11", "UI-12", "UI-50", "UI-67")} == {
        "UI-11": "/stock/returns/",
        "UI-12": "/stock/returns/dispatch/",
        "UI-50": "/money/pay/",
        "UI-67": "/settings/return-policy/",
    }
    glossary = {BY_KEY[k].glossary_id for _, _, k in ROUTES}
    assert glossary == {"UI-33", "UI-34", "UI-35", "UI-50", "UI-51", "UI-11", "UI-12", "UI-67"}
    # The Pay shortcut appears for someone who may pay, and leads to UI-50.
    home = crew.clerk.get("/money/pay/").content.decode()
    assert 'href="/money/pay/"' in home and "/prototype/" not in home


def test_the_read_only_pages_refuse_other_methods(crew: Crew, world: SupplierWorld) -> None:
    for address in ("/stock/returns/", "/money/pay/"):
        assert crew.power.post(address, {}).status_code == 405, address


# --- every page within its regions ------------------------------------------------------------


def test_every_s06_screen_renders_with_exactly_its_declared_regions(
    world: SupplierWorld, crew: Crew
) -> None:
    obligation = posted_invoice(world)
    draft = suppliers.start_invoice(
        world.authority(), supplier=world.supplier, reference="SYN-INV-DRAFT",
        invoice_date=date(2026, 11, 3), stated_total=lcu(13_000),
    )  # fmt: skip
    line = world.receive("10", lot="SYN-LOT-B")
    suppliers.add_line(world.authority(), draft.pk, draft.version, amount=lcu(12_000),
                       receipt_line_id=line.pk, quantity="10")  # fmt: skip
    draft.refresh_from_db()
    suppliers.add_line(world.authority(), draft.pk, draft.version, amount=lcu(1_000),
                       description="SYN delivery fee")  # fmt: skip
    world.fund(100_000)
    sid = world.supplier.pk
    pay_query = f"supplier={sid}&cash_account={world.cash.till.pk}&amount=100.00&paid_date="
    rendered = {
        f"/suppliers/{sid}/invoice/": "supplier_invoice_identity",
        f"/suppliers/invoices/{draft.pk}/": "supplier_invoice_matching",
        f"/suppliers/{sid}/credit/": "supplier_credit",
        "/money/pay/": "pay_supplier",
        f"/money/pay/allocate/?{pay_query}": "pay_allocations",
        "/stock/returns/": "returns",
        f"/stock/returns/?supplier={sid}": "returns",
        "/stock/returns/dispatch/": "return_dispatch",
        f"/stock/returns/dispatch/?supplier={sid}": "return_dispatch",
        "/settings/return-policy/": "return_policy",
        f"/settings/return-policy/?supplier={sid}": "return_policy",
        f"/suppliers/{sid}/": "supplier",
    }
    for address, key in rendered.items():
        page(crew.power, address, key)
    # The same draft seen by the second person, who edits nothing and may post a variance.
    reviewer_view = page(crew.reviewer, f"/suppliers/invoices/{draft.pk}/",
                         "supplier_invoice_matching")  # fmt: skip
    assert "Add receipt line" not in reviewer_view and "Post supplier invoice" in reviewer_view
    assert obligation is not None


# --- UI-33 and UI-34: the invoice -------------------------------------------------------------


def test_an_invoice_that_matches_exactly_is_entered_and_posted_through_the_screens(
    world: SupplierWorld, crew: Crew
) -> None:
    """10 of 20 tablets were billed at 120.00 (the delivery's first price); the other 10 at
    120.00 match it exactly, so the clerk posts them alone."""
    receipt = world.receive("20")
    earlier = suppliers.start_invoice(
        world.authority(), supplier=world.supplier, reference="SYN-INV-099",
        invoice_date=date(2026, 11, 3), stated_total=lcu(12_000),
    )  # fmt: skip
    suppliers.add_line(world.authority(), earlier.pk, earlier.version, amount=lcu(12_000),
                       receipt_line_id=receipt.pk, quantity="10")  # fmt: skip
    world.post_invoice(earlier)
    start = f"/suppliers/{world.supplier.pk}/invoice/"
    html = page(crew.clerk, start, "supplier_invoice_identity")
    assert "Step 1 of 2" in html and "Printed total" in html
    refused = crew.clerk.post(start, {"reference": "SYN-INV-100", "invoice_date": "2026-11-03",
                                      "stated_total": "0.00"})  # fmt: skip
    assert refused.status_code == 200 and SupplierInvoice.objects.count() == 1
    made = crew.clerk.post(start, {"reference": "SYN-INV-100", "invoice_date": "2026-11-03",
                                   "stated_total": "120.00", "due_date": "2026-12-01"})  # fmt: skip
    draft = SupplierInvoice.objects.get(reference="SYN-INV-100")
    assert made["Location"] == f"/suppliers/invoices/{draft.pk}/"
    address = made["Location"]
    html = page(crew.clerk, address, "supplier_invoice_matching")
    assert "Zero tolerance" in html and "SYN-INV-100" in html
    assert "Add the invoice&#x27;s lines first." in html or "Add the invoice's lines first." in html
    add = {"action": "add_line", "line_receipt": str(receipt.pk), "line_quantity": "10",
           "line_amount": "119.00", "line_version": str(draft.version)}  # fmt: skip
    assert crew.clerk.post(address, add)["Location"] == address
    html = page(crew.clerk, address, "supplier_invoice_matching")
    assert "difference LCU 1.00" in html and "short of the printed total" in html
    # A wrong amount is taken out again and the right one added.
    line = draft.lines.get()
    draft.refresh_from_db()
    gone = crew.clerk.post(address, {"action": "remove", "version": str(draft.version),
                                     "line": str(line.pk)})  # fmt: skip
    assert gone["Location"] == address and not draft.lines.exists()
    draft.refresh_from_db()
    add.update(line_amount="120.00", line_version=str(draft.version))
    assert crew.clerk.post(address, add)["Location"] == address
    html = page(crew.clerk, address, "supplier_invoice_matching")
    assert "add up to the printed total exactly" in html and "Needs a second person" not in html
    assert hidden(html, "variance_seen") == "charges=0;over=0"
    post = {"action": "post", "key": hidden(html, "key"), "version": hidden(html, "version"),
            "variance_seen": hidden(html, "variance_seen")}  # fmt: skip
    location = operation_of(crew.clerk.post(address, post))
    assert crew.clerk.post(address, post)["Location"] == location  # a retry of the same key
    invoice = SupplierInvoice.objects.get(reference="SYN-INV-100")
    assert invoice.status == "posted" and invoice.reviewed_by is None
    assert invoice.obligation is not None and invoice.obligation.amount_minor == 12_000
    # The posted invoice is shown on the supplier's page, not as a draft.
    assert crew.clerk.get(address)["Location"] == f"/suppliers/{world.supplier.pk}/"
    timeline = crew.clerk.get(f"/suppliers/{world.supplier.pk}/").content.decode()
    assert "Invoice SYN-INV-100" in timeline and "Payable up; no stock, no cash" in timeline


def test_a_variance_needs_a_second_person_who_confirms_what_they_saw(
    world: SupplierWorld, crew: Crew
) -> None:
    receipt = world.receive("10")
    draft = suppliers.start_invoice(
        world.authority(), supplier=world.supplier, reference="SYN-INV-VAR",
        invoice_date=date(2026, 11, 3), stated_total=lcu(13_000),
    )  # fmt: skip
    address = f"/suppliers/invoices/{draft.pk}/"
    version = draft.version
    assert crew.clerk.post(address, {
        "action": "add_line", "line_receipt": str(receipt.pk), "line_quantity": "10",
        "line_amount": "120.00", "line_version": str(version),
    })["Location"] == address  # fmt: skip
    draft.refresh_from_db()
    assert crew.clerk.post(address, {
        "action": "add_charge", "charge_description": "SYN delivery fee",
        "charge_amount": "10.00", "charge_version": str(draft.version),
    })["Location"] == address  # fmt: skip
    maker_view = page(crew.clerk, address, "supplier_invoice_matching")
    assert (
        "Needs a second person" in maker_view
        and "charges without a receipt of LCU 10.00" in maker_view
    )
    assert "A second person who may post supplier invoices reviews it" in maker_view
    # The reason must be given by the maker before the second person can post.
    draft.refresh_from_db()
    seen = page(crew.reviewer, address, "supplier_invoice_matching")
    assert "gives the mismatch reason first" in seen
    forced = crew.clerk.post(address, {
        "action": "post", "key": str(uuid.uuid4()), "version": str(draft.version),
        "variance_seen": "charges=1000;over=0",
    })  # fmt: skip
    assert forced.status_code == 200 and "give the mismatch reason first" in forced.content.decode()
    reason = {"action": "set_reason", "mismatch_reason": "SYN supplier added a delivery fee",
              "reason_version": str(draft.version)}  # fmt: skip
    assert crew.clerk.post(address, reason)["Location"] == address
    # Forced by hand, the maker is still refused, with the rule shown on the page.
    draft.refresh_from_db()
    forced = crew.clerk.post(address, {
        "action": "post", "key": str(uuid.uuid4()), "version": str(draft.version),
        "variance_seen": "charges=1000;over=0",
    })  # fmt: skip
    assert forced.status_code == 200 and "second person who reviews it" in forced.content.decode()
    assert SupplierInvoice.objects.get().status == "draft"
    seen = page(crew.reviewer, address, "supplier_invoice_matching")
    assert "SYN supplier added a delivery fee" in seen
    assert "a first price on line 1, with no expected cost recorded" in seen
    confirmed = hidden(seen, "variance_seen")
    assert confirmed == "charges=1000;over=0;price=1:first"
    assert '<button type="button" disabled>Post supplier invoice' not in seen
    stale = {"action": "post", "key": hidden(seen, "key"), "version": hidden(seen, "version"),
             "variance_seen": "charges=0;over=0"}  # fmt: skip
    refused = crew.reviewer.post(address, stale)
    assert (
        refused.status_code == 200
        and "variance changed since you reviewed it" in refused.content.decode()
    )
    assert SupplierInvoice.objects.get().status == "draft"
    good = {**stale, "variance_seen": confirmed}
    operation_of(crew.reviewer.post(address, good))
    invoice = SupplierInvoice.objects.get()
    assert invoice.status == "posted" and invoice.reviewed_by is not None
    assert invoice.reviewed_by.pk == world.reviewer.pk and invoice.created_by.pk == world.clerk.pk


def test_only_the_maker_edits_a_draft_and_a_duplicate_reference_is_warned_about(
    world: SupplierWorld, crew: Crew
) -> None:
    posted_invoice(world, reference="SYN-INV-DUP")
    draft = suppliers.start_invoice(
        world.authority(), supplier=world.supplier, reference="syn inv dup",
        invoice_date=date(2026, 11, 3), stated_total=lcu(5_000),
    )  # fmt: skip
    address = f"/suppliers/invoices/{draft.pk}/"
    html = page(crew.clerk, address, "supplier_invoice_matching")
    assert "is already posted as" in html and "cannot be posted under it" in html
    charge = {"action": "add_charge", "charge_description": "SYN fee", "charge_amount": "50.00",
              "charge_version": str(draft.version)}  # fmt: skip
    assert crew.reviewer.post(address, charge).status_code == 403
    assert not draft.lines.exists()
    bad = crew.clerk.post(address, {**charge, "charge_amount": "-1"})
    assert bad.status_code == 200 and not draft.lines.exists()
    stale = crew.clerk.post(address, {**charge, "charge_version": "99"})
    assert stale.status_code == 200 and "Someone else changed this draft" in stale.content.decode()
    assert crew.clerk.get(f"/suppliers/invoices/{ANY}/").status_code == 403


# --- UI-35: the credit ------------------------------------------------------------------------


def test_a_credit_is_recorded_applied_to_an_invoice_and_linked_to_a_returned_line(
    world: SupplierWorld, crew: Crew
) -> None:
    obligation = posted_invoice(world, reference="SYN-INV-C", lot="SYN-LOT-R")
    assert obligation is not None
    receipt = DeliveryCheckLine.objects.get(lot="SYN-LOT-R")
    layer = suppliers.receipt_layer(receipt)
    assert layer is not None
    returns.dispatch_return(
        world.ctx(world.keeper), key=uuid.uuid4(), supplier_id=world.supplier.pk,
        dispatch_date=date(2026, 11, 3), reference="SYN-RN-C", reason="damaged",
        lines=[returns.ReturnLineInput(layer.pk, "4", "SYN supplier agreed by phone")],
    )  # fmt: skip
    line = SupplierReturnLine.objects.get()
    address = f"/suppliers/{world.supplier.pk}/credit/"
    html = page(crew.clerk, address, "supplier_credit")
    assert "Dispatch is not credit" in html and "Step 1 of 3" in html
    assert [f.method for f in scan_forms(html) if f.steps] == ["get"]
    head = {"reference": "SYN-CN-1", "credit_date": "2026-11-03", "amount": "48.00",
            "basis": "return"}  # fmt: skip
    evidence = {"evidence": "SYN credit note 1", "invoice": str(obligation.pk),
                "applied_amount": "30.00"}  # fmt: skip
    # Step 1 is revalidated: a bad amount keeps the person on step 1.
    bad = crew.clerk.get(address, {**head, "amount": "abc", "step": "2"})
    assert bad.status_code == 200 and step_label(bad.content.decode()) == "Step 1 of 3"
    # Step 2 -> 3: the invoice and its amount are chosen together, and not above the credit.
    second = crew.clerk.get(address, {**head, "step": "2"}).content.decode()
    check_page(second, BY_KEY["supplier_credit"].regions)
    assert step_label(second) == "Step 2 of 3" and "SYN-CN-1" in str(stepped(second).hidden)
    half, _ = go(crew.clerk, address, second, **{**evidence, "applied_amount": ""})
    assert half.status_code == 200 and "together" in half.content.decode()
    assert step_label(half.content.decode()) == "Step 2 of 3"
    over, _ = go(crew.clerk, address, second, **{**evidence, "applied_amount": "50.00"})
    assert over.status_code == 200 and "more than the credit" in over.content.decode()
    third_response, _ = go(crew.clerk, address, second, **evidence)
    third = third_response.content.decode()
    assert step_label(third) == "Step 3 of 3" and "SYN-RN-C" in third
    final = stepped(third)
    assert final.method == "post" and final.action == address and "key" in final.hidden
    assert {"reference", "credit_date", "amount", "basis", "evidence", "invoice",
            "applied_amount"} <= set(final.hidden)  # fmt: skip
    half = go(crew.clerk, address, third, return_line=str(line.pk), return_quantity="")[0]
    assert half.status_code == 200 and not SupplierCredit.objects.exists()
    assert "together" in half.content.decode()
    posted_response, form = go(crew.clerk, address, third, return_line=str(line.pk),
                               return_quantity="4")  # fmt: skip
    location = operation_of(posted_response)
    assert crew.clerk.post(address, form)["Location"] == location  # a retry of the same key
    credit = SupplierCredit.objects.get()
    assert (credit.amount_minor, credit.basis, credit.evidence) == (
        4_800,
        "return",
        "SYN credit note 1",
    )
    assert ReturnSettlementLink.objects.get().return_line_id == line.pk
    totals = supplier_statement.totals(world.supplier)
    assert (totals.gross_payable, totals.credits, totals.net) == (9_000, 1_800, 7_200)
    assert totals.reconciled
    # The settled return line is no longer offered; the same reference is not recorded twice.
    again = crew.clerk.post(
        address,
        {**form, "key": str(uuid.uuid4()), "return_line": "", "return_quantity": ""},
    )
    assert again.status_code == 200 and "already recorded" in again.content.decode().lower()
    assert step_label(again.content.decode()) == "Step 1 of 3"  # the reference belongs to step 1
    assert SupplierCredit.objects.count() == 1


# --- UI-50 and UI-51: paying a supplier -------------------------------------------------------


def test_paying_a_supplier_takes_three_steps_and_records_the_remainder_as_an_advance(
    world: SupplierWorld, crew: Crew
) -> None:
    obligation = posted_invoice(world, reference="SYN-INV-P")
    world.fund(100_000)
    first = page(crew.clerk, "/money/pay/", "pay_supplier")
    assert "actual cash event" in first and world.cash.till.account.name in first
    assert step_label(first) == "Step 1 of 3"
    carried = {"supplier": str(world.supplier.pk), "cash_account": str(world.cash.till.pk),
               "amount": "100.00", "paid_date": ""}  # fmt: skip
    broken = crew.clerk.get("/money/pay/", {**carried, "amount": "0"})
    assert broken.status_code == 200 and "Please correct" in broken.content.decode()
    moved = crew.clerk.get("/money/pay/", carried)
    assert moved.status_code == 302
    allocate = moved["Location"]
    assert allocate.startswith("/money/pay/allocate/?") and "amount=100.00" in allocate
    path = "/money/pay/allocate/"
    html = page(crew.clerk, allocate, "pay_allocations")
    assert "SYN-INV-P" in html and "LCU 120.00 still due" in html
    assert "Unallocated remainder: LCU 100.00" in html
    assert step_label(html) == "Step 2 of 3" and stepped(html).method == "get"
    assert len(stepped(html).visible) == 4
    # Step 2 -> 3: the first allocation is carried in hidden fields.
    inv = str(obligation.pk)
    step3_response, _ = go(crew.clerk, path, html, alloc1_invoice=inv, alloc1_amount="60.00",
                           alloc2_invoice="", alloc2_amount="")  # fmt: skip
    step3 = step3_response.content.decode()
    check_page(step3, BY_KEY["pay_allocations"].regions)
    assert step_label(step3) == "Step 3 of 3" and "Unallocated remainder: LCU 40.00" in step3
    final = stepped(step3)
    assert final.method == "post" and final.action == path and "key" in final.hidden
    assert len(final.visible) == 3 and final.hidden["alloc1_amount"] == "60.00"
    assert final.hidden["amount"] == "100.00" and final.hidden["supplier"] == str(world.supplier.pk)
    # Half an allocation or a repeated invoice sends the person back to step 2.
    half, _ = go(crew.clerk, path, html, alloc1_invoice=inv, alloc1_amount="")
    assert half.status_code == 200 and "together" in half.content.decode()
    assert step_label(half.content.decode()) == "Step 2 of 3"
    flag = {"alloc3_invoice": "", "alloc3_amount": "", "advance": "on"}
    without_flag, _ = go(crew.clerk, path, step3, **{**flag, "advance": ""})
    text = without_flag.content.decode()
    assert without_flag.status_code == 200 and "not allocated to an invoice" in text
    assert step_label(text) == "Step 3 of 3"
    body = {**final.hidden, **flag}
    too_much = crew.clerk.post(path, {**body, "amount": "500.00", "alloc1_amount": "130.00"})
    assert "ALLOCATION_EXCEEDS_DUE" in too_much.content.decode()
    twice = crew.clerk.post(path, {**body, "alloc3_invoice": inv, "alloc3_amount": "5.00"})
    assert "Choose each invoice once" in twice.content.decode()
    assert supplier_statement.totals(world.supplier).advances == 0
    posted_response, form = go(crew.clerk, path, step3, **flag)
    location = operation_of(posted_response)
    assert crew.clerk.post(path, form)["Location"] == location  # same key: no second payment
    totals = supplier_statement.totals(world.supplier)
    assert (totals.gross_payable, totals.advances, totals.net) == (6_000, 4_000, 2_000)
    assert totals.reconciled
    # A step after the first without valid step 1 values goes back to step 1.
    back = crew.clerk.get(path, {**carried, "amount": "abc"})
    assert back.status_code == 302 and back["Location"].startswith("/money/pay/?")
    assert crew.clerk.post(path, {"key": str(uuid.uuid4())})["Location"].startswith("/money/pay/?")


def test_a_salary_paying_account_is_not_offered_for_supplier_money(
    world: SupplierWorld, crew: Crew
) -> None:
    from clinic.finance import cash

    cash.open_cash_account(
        world.cash.ctx().authority, code="SYN-PAYROLL", name="SYN Payroll Account", kind="bank",
        pays_salaries=True,
    )  # fmt: skip
    assert "SYN Payroll Account" not in crew.power.get("/money/pay/").content.decode()


# --- UI-11, UI-12 and UI-67: returns and the policy -------------------------------------------


def test_stock_is_dispatched_back_to_a_supplier_and_waits_for_its_settlement(
    world: SupplierWorld, crew: Crew
) -> None:
    receipt = world.receive("10", lot="SYN-LOT-X")
    layer = suppliers.receipt_layer(receipt)
    assert layer is not None
    listing = page(crew.keeper, "/stock/returns/", "returns")
    assert "SYN-LOT-X" in listing and "Return policy unknown" in listing
    assert "three months after delivery" in listing
    # S05 built UI-13 (root link at the S05 merge, gate G05-07): the keeper holds stock.adjust.
    assert "Adjust expiry or damage" in listing and 'href="/stock/adjust/"' in listing
    address = f"/stock/returns/dispatch/?supplier={world.supplier.pk}"
    html = page(crew.keeper, address, "return_dispatch")
    assert "Settlement pending" in html and "Return policy unknown for 1" in html
    assert step_label(html) == "Step 1 of 2" and stepped(html).method == "get"
    path = "/stock/returns/dispatch/"
    note = {"reference": "SYN-RN-9", "reason": "expired", "dispatch_date": "2026-11-03"}
    step2_response, _ = go(crew.keeper, path, html, **note)
    step2 = step2_response.content.decode()
    check_page(step2, BY_KEY["return_dispatch"].regions)
    assert step_label(step2) == "Step 2 of 2" and stepped(step2).method == "post"
    assert stepped(step2).hidden["supplier"] == str(world.supplier.pk)
    assert stepped(step2).hidden["reference"] == "SYN-RN-9" and "key" in stepped(step2).hidden
    # A bad note stays on step 1 (its values are revalidated on the way to step 2).
    bad = crew.keeper.get(path, {"supplier": str(world.supplier.pk), "step": "2", **note,
                                 "dispatch_date": "soon"})  # fmt: skip
    assert step_label(bad.content.decode()) == "Step 1 of 2"
    stock = {"layer": str(layer.pk), "quantity": "4", "evidence": ""}
    refused, _ = go(crew.keeper, path, step2, **stock)
    assert refused.status_code == 200 and "the policy is unknown" in refused.content.decode()
    assert step_label(refused.content.decode()) == "Step 2 of 2"
    assert not SupplierReturnLine.objects.exists()
    stock["evidence"] = "SYN supplier agreed by phone"
    posted_response, form = go(crew.keeper, path, refused.content.decode(), **stock)
    location = operation_of(posted_response)
    assert form["key"] == stepped(step2).hidden["key"]  # the retry kept its key
    assert crew.keeper.post(path, form)["Location"] == location
    line = SupplierReturnLine.objects.get()
    assert line.quantity == Decimal(4)
    assert stock_ledger.on_hand(layer.batch, layer.location) == Decimal(6)
    listing = page(crew.keeper, "/stock/returns/", "returns")
    assert "SYN-RN-9, line 1" in listing and "4 tablet" in listing


def test_the_dispatch_action_is_unavailable_without_stock_adjust(
    world: SupplierWorld, crew: Crew, password: str, frozen_clock: Clock
) -> None:
    reader = signed_in(make_person("syn-reader", ["stock.read"], world.at), password,
                       frozen_clock)  # fmt: skip
    html = reader.get("/stock/returns/").content.decode()
    check_page(html, BY_KEY["returns"].regions)
    # P-02: the plain refusal, the capability as a trailing reference.
    assert "Record return dispatch" in html
    assert "Your access does not include stock adjustments (stock.adjust)." in html
    assert 'href="/stock/returns/dispatch/' not in html


def test_a_confirmed_return_policy_gives_the_layers_a_deadline(
    world: SupplierWorld, crew: Crew
) -> None:
    world.receive("10", lot="SYN-LOT-Y", delivery_date=date(2026, 10, 1))
    address = f"/settings/return-policy/?supplier={world.supplier.pk}"
    html = page(crew.poster, address, "return_policy")
    assert world.supplier.name in html and "Return policy unknown" in html
    assert "SYN Other Supplier" in html and "three months after delivery" in html
    path = "/settings/return-policy/"
    assert step_label(html) == "Step 1 of 2" and stepped(html).method == "get"
    step2_response, _ = go(crew.poster, path, html, status="confirmed", effective_from="2026-01-01")
    step2 = step2_response.content.decode()
    check_page(step2, BY_KEY["return_policy"].regions)
    assert step_label(step2) == "Step 2 of 2" and stepped(step2).method == "post"
    assert stepped(step2).hidden["supplier"] == str(world.supplier.pk)
    assert stepped(step2).hidden["status"] == "confirmed"
    form = {"supplier": str(world.supplier.pk), "status": "confirmed",
            "effective_from": "2026-01-01", "duration_days": "", "evidence": "",
            "eligible_items": ""}  # fmt: skip
    missing, _ = go(crew.poster, path, step2, duration_days="", evidence="", eligible_items="")
    assert missing.status_code == 200 and "needs its duration" in missing.content.decode()
    assert step_label(missing.content.decode()) == "Step 2 of 2"
    assert orders.current_policy(world.supplier, date(2026, 11, 3)) is None
    form.update(duration_days="90", evidence="SYN supplier letter 2026")
    done, _ = go(crew.poster, path, step2, duration_days="90", evidence="SYN supplier letter 2026",
                 eligible_items="")  # fmt: skip
    assert done["Location"] == f"/settings/return-policy/?supplier={world.supplier.pk}&recorded=1"
    html = page(crew.poster, done["Location"], "return_policy")
    assert "version 1 recorded" in html and "Confirmed: 90 days from delivery" in html
    policy = orders.current_policy(world.supplier, date(2026, 11, 3))
    assert policy is not None and policy.status == "confirmed" and policy.duration_days == 90
    # Gate G06-13: the same page sent again does not record a second version.
    again, _ = go(crew.poster, path, step2, duration_days="90", evidence="SYN supplier letter 2026",
                  eligible_items="")  # fmt: skip
    assert again.status_code == 200 and "changed since this page" in again.content.decode()
    assert world.supplier.policies.count() == 1
    listing = crew.keeper.get("/stock/returns/").content.decode()
    assert "Return by 30 Dec 2026" in listing
    assert (
        crew.poster.post("/settings/return-policy/", {**form, "supplier": str(ANY)}).status_code
        == 403
    )


# --- UI-31: the supplier page shows the statement ---------------------------------------------


def test_the_supplier_page_shows_the_timeline_the_totals_and_the_actions_the_viewer_may_use(
    world: SupplierWorld, crew: Crew
) -> None:
    obligation = posted_invoice(world, reference="SYN-INV-S")
    assert obligation is not None
    world.fund(100_000)
    supplier_money.pay_supplier(
        world.ctx(), key=uuid.uuid4(), supplier_id=world.supplier.pk,
        cash_account_id=world.cash.till.pk, amount=lcu(15_000),
        allocations=[(obligation.pk, lcu(12_000))], advance=True,
    )  # fmt: skip
    address = f"/suppliers/{world.supplier.pk}/"
    html = page(crew.clerk, address, "supplier")
    for text in (
        "Goods received",
        "Invoice SYN-INV-S",
        "Payment from",
        "Payable up; no stock, no cash",
        "Cash out; payable or advance",
        "LCU 120.00",
        "LCU 150.00",
    ):
        assert text in html, text
    assert "Gross payable LCU 0.00; advances LCU 30.00; credits LCU 0.00; net -LCU 30.00" in html
    assert "Reconciled with the supplier control accounts." in html
    assert "Return policy unknown" in html and "three months after delivery" in html
    assert f'href="/suppliers/{world.supplier.pk}/invoice/"' in html
    assert f'href="/suppliers/{world.supplier.pk}/credit/"' in html
    assert "Supplier invoices arrive with S06" not in html and "not tracked until" not in html
    # Someone who may only read suppliers sees both actions unavailable, with their reasons.
    narrow = page(crew.receiver, address, "supplier")
    # P-02: plain refusals with the capability in brackets.
    assert "does not include posting supplier invoices (invoice.post)." in narrow
    assert "does not include recording supplier credits (credit.post)." in narrow
    assert "/invoice/" not in narrow and "/credit/" not in narrow


# --- one step, at most four fields, per request (G06-05) ---------------------------------------


def test_every_form_of_every_step_of_every_s06_screen_has_at_most_four_visible_fields(
    world: SupplierWorld, crew: Crew
) -> None:
    posted_invoice(world, reference="SYN-INV-F")
    draft = suppliers.start_invoice(
        world.authority(), supplier=world.supplier, reference="SYN-INV-FD",
        invoice_date=date(2026, 11, 3), stated_total=lcu(13_000),
    )  # fmt: skip
    line = world.receive("10", lot="SYN-LOT-F")
    suppliers.add_line(world.authority(), draft.pk, draft.version, amount=lcu(12_000),
                       receipt_line_id=line.pk, quantity="10")  # fmt: skip
    world.fund(100_000)
    sid = str(world.supplier.pk)
    start = {"supplier": sid, "cash_account": str(world.cash.till.pk), "amount": "100.00",
             "paid_date": ""}  # fmt: skip
    credit_head = {"reference": "SYN-CN-F", "credit_date": "2026-11-03", "amount": "10.00",
                   "basis": "return"}  # fmt: skip
    credit_more = {**credit_head, "evidence": "SYN note", "invoice": "", "applied_amount": ""}
    note = {"supplier": sid, "reference": "SYN-RN-F", "reason": "expired",
            "dispatch_date": "2026-11-03"}  # fmt: skip
    policy = {"supplier": sid, "status": "confirmed", "effective_from": "2026-01-01"}
    # (client, address, query, registry key, the step label each step form must carry)
    cases: list[tuple[Client, str, dict[str, str], str, list[str]]] = [
        (crew.clerk, f"/suppliers/{sid}/invoice/", {}, "supplier_invoice_identity", []),
        (crew.clerk, f"/suppliers/invoices/{draft.pk}/", {}, "supplier_invoice_matching", []),
        (crew.reviewer, f"/suppliers/invoices/{draft.pk}/", {}, "supplier_invoice_matching", []),
        (crew.clerk, f"/suppliers/{sid}/credit/", {}, "supplier_credit", ["Step 1 of 3"]),
        (crew.clerk, f"/suppliers/{sid}/credit/", {**credit_head, "step": "2"},
         "supplier_credit", ["Step 2 of 3"]),
        (crew.clerk, f"/suppliers/{sid}/credit/", {**credit_more, "step": "3"},
         "supplier_credit", ["Step 3 of 3"]),
        (crew.clerk, "/money/pay/", {}, "pay_supplier", ["Step 1 of 3"]),
        (crew.clerk, "/money/pay/allocate/", start, "pay_allocations", ["Step 2 of 3"]),
        (crew.clerk, "/money/pay/allocate/", {**start, "step": "3"}, "pay_allocations",
         ["Step 3 of 3"]),
        (crew.keeper, "/stock/returns/", {}, "returns", []),
        (crew.keeper, "/stock/returns/dispatch/", {}, "return_dispatch", []),
        (crew.keeper, "/stock/returns/dispatch/", {"supplier": sid}, "return_dispatch",
         ["Step 1 of 2"]),
        (crew.keeper, "/stock/returns/dispatch/", {**note, "step": "2"}, "return_dispatch",
         ["Step 2 of 2"]),
        (crew.poster, "/settings/return-policy/", {}, "return_policy", []),
        (crew.poster, "/settings/return-policy/", {"supplier": sid}, "return_policy",
         ["Step 1 of 2"]),
        (crew.poster, "/settings/return-policy/", {**policy, "step": "2"}, "return_policy",
         ["Step 2 of 2"]),
        (crew.clerk, f"/suppliers/{sid}/", {}, "supplier", []),
    ]  # fmt: skip
    for client, address, query, key, labels in cases:
        response = client.get(address, query)
        assert response.status_code == 200, (address, query, response.status_code)
        html = response.content.decode()
        check_page(html, BY_KEY[key].regions)
        found = scan_forms(html)
        for form in found:
            assert len(form.visible) <= 4, (address, query, form.visible)
        steps = [form for form in found if form.steps]
        if labels:  # a screen of several steps: exactly one step, the right one, per request
            assert [s for f in steps for s in f.steps] == labels, (address, query)
            assert steps[0].method == ("post" if labels[0] in ("Step 3 of 3", "Step 2 of 2")
                                       else "get") or key == "pay_supplier"  # fmt: skip
        # Nowhere does a page repeat a step label for different forms (UI-34's three forms are
        # alternatives within its one step 2 of 2).
        if key != "supplier_invoice_matching":
            texts = [s for f in steps for s in f.steps]
            assert len(texts) == len(set(texts)), (address, query, texts)
    # The posting form (and only it) carries the operation key; earlier steps are GET forms.
    final = stepped(crew.clerk.get(f"/suppliers/{sid}/credit/", {**credit_more, "step": "3"})
                    .content.decode())  # fmt: skip
    earlier = stepped(crew.clerk.get(f"/suppliers/{sid}/credit/", {**credit_head, "step": "2"})
                      .content.decode())  # fmt: skip
    assert final.method == "post" and "key" in final.hidden
    assert earlier.method == "get" and "key" not in earlier.hidden


# --- the settlement notice, the cut-off list and the policy label (G06-12, 16, 17) -------------


def test_the_return_screens_say_where_a_return_is_settled_and_what_is_not_on_a_screen_yet(
    world: SupplierWorld, crew: Crew
) -> None:
    for html in (
        page(crew.keeper, "/stock/returns/", "returns"),
        page(crew.clerk, f"/suppliers/{world.supplier.pk}/", "supplier"),
        page(crew.clerk, f"/suppliers/{world.supplier.pk}/credit/", "supplier_credit"),
    ):
        assert "linked on the credit screen" in html
        assert "refund or a replacement delivery is not yet on a screen" in html
        assert "needs the command (proposal P-06)" in html
        assert "stay listed as pending" in html


def test_the_pending_list_filters_before_it_limits_and_says_when_it_is_cut(
    world: SupplierWorld, crew: Crew, monkeypatch: pytest.MonkeyPatch
) -> None:
    from clinic.finance import return_views

    for index, day in enumerate((date(2026, 11, 1), date(2026, 11, 2), date(2026, 11, 3))):
        layer = suppliers.receipt_layer(
            world.receive("10", lot=f"SYN-LOT-P{index}", delivery_date=date(2026, 10, 1))
        )
        assert layer is not None
        returns.dispatch_return(
            world.ctx(world.keeper), key=uuid.uuid4(), supplier_id=world.supplier.pk,
            dispatch_date=day, reference=f"SYN-RN-P{index}", reason="damaged",
            lines=[returns.ReturnLineInput(layer.pk, "2", "SYN supplier agreed by phone")],
        )  # fmt: skip
    monkeypatch.setattr(return_views, "SHOWN", 2)
    html = page(crew.keeper, "/stock/returns/", "returns")
    assert "Showing the first 2 of 3 returned lines awaiting settlement" in html
    assert "SYN-RN-P2, line 1" in html and "SYN-RN-P1, line 1" in html
    assert "SYN-RN-P0, line 1" not in html
    monkeypatch.setattr(return_views, "SHOWN", 3)
    html = page(crew.keeper, "/stock/returns/", "returns")
    assert "Showing the first" not in html and "SYN-RN-P0, line 1" in html


def test_a_confirmed_policy_is_labelled_by_the_statement_function_on_every_return_screen(
    world: SupplierWorld, crew: Crew
) -> None:
    from django.utils.html import escape

    from clinic.shared import clock

    orders.record_return_policy(
        world.authority(world.cash.poster), world.supplier, status="confirmed",
        effective_from=date(2026, 1, 1),
        duration_days=90, eligible_items="SYN tablets only", evidence="SYN supplier letter",
    )  # fmt: skip
    label = escape(supplier_statement.policy_label(world.supplier, clock.local_date()))
    sid = world.supplier.pk
    for client, address, key in (
        (crew.keeper, f"/stock/returns/?supplier={sid}", "returns"),
        (crew.keeper, f"/stock/returns/dispatch/?supplier={sid}", "return_dispatch"),
        (crew.poster, f"/settings/return-policy/?supplier={sid}", "return_policy"),
    ):
        assert label in page(client, address, key), address
