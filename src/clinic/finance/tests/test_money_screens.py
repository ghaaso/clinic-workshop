"""Money (UI-49), Expense (UI-52), Cash receipt (UI-53), Internal transfer (UI-54), Cash close
(UI-55) and the PROPOSED control reconciliation: region budget, flows, and refusals (T23).

The structural audit reuses the S01 checks (four regions at most, exactly the declared ones,
labelled fields, landmarks, stacked table cells); the browser test loads the same pages into
Chromium at 375 and 1280 pixels. Neither is a usability or screen-reader test.
"""

from __future__ import annotations

import re
import uuid
from typing import Any

import pytest
from django.test import Client

from clinic.finance import cash, reports
from clinic.finance.models import (
    CashClose,
    CashCorrection,
    CashReceipt,
    CashTransfer,
    Expense,
    Payment,
)
from clinic.finance.testing import CashWorld, make_person
from clinic.finance.tests.test_expenses import net
from clinic.identity.models import User
from clinic.identity.testing import Clock, enrol, sign_in_client
from clinic.operations.testing import context_for, lcu, random_tag
from clinic.ui.forest import BUILT_ROUTES
from clinic.ui.screens import BY_KEY
from clinic.ui.tests.test_browser_layout import HOST, WIDTHS, _launch, browser_problems
from clinic.ui.tests.test_screens import check_page

pytestmark = pytest.mark.django_db

ROUTES = (
    "/money/",
    "/money/expense/",
    "/money/receipt/",
    "/money/transfer/",
    "/money/cash-close/",
    "/money/reconciliation/",
)


def signed_in(user: User, password: str, clock: Clock) -> Client:
    user.set_password(password)
    user.must_change_password = False
    user.save()
    enrol(user, clock.now())
    return sign_in_client(user, password, clock)


@pytest.fixture
def poster(cash_world: CashWorld, password: str, frozen_clock: Clock) -> Client:
    return signed_in(cash_world.poster, password, frozen_clock)


@pytest.fixture
def reviewer(cash_world: CashWorld, password: str, frozen_clock: Clock) -> Client:
    return signed_in(cash_world.reviewer, password, frozen_clock)


def posted_to(response: Any) -> str:
    assert response.status_code == 302, response.content.decode()[:2000]
    location: str = response["Location"]
    assert re.fullmatch(r"/operations/[0-9a-f-]{36}/", location), location
    return location


def fund(world: CashWorld, minor: int) -> None:
    cash.receive_cash(
        world.ctx(),
        key=uuid.uuid4(),
        cash_account_id=world.till.pk,
        amount=lcu(minor),
        reference_source="bill_book",
        reference=f"SYN-BB-{random_tag(8)}",
    )


def busy(world: CashWorld) -> dict[str, str]:
    """Something on every screen: an open expense, an unclassified receipt, a transfer, a close
    awaiting review and a reviewed close with a variance left to correct."""
    fund(world, 100_000)
    cash.post_expense(
        world.ctx(),
        key=uuid.uuid4(),
        expense=cash.ExpenseInput(world.utilities.pk, "SYN Power Company", lcu(4_000)),
    )
    outcome = cash.receive_cash(world.ctx(), key=uuid.uuid4(), cash_account_id=world.till.pk,
                                amount=lcu(700))  # fmt: skip
    receipt = CashReceipt.objects.get(document_id=outcome.document_id)
    cash.transfer_cash(world.ctx(), key=uuid.uuid4(), source_id=world.till.pk,
                       target_id=world.bank.pk, amount=lcu(10_000))  # fmt: skip
    reviewed = cash.record_cash_close(world.ctx(), key=uuid.uuid4(), cash_account_id=world.till.pk,
                                      cutoff_date=world.at.date(), counted=lcu(99_000),
                                      evidence="SYN-SHEET-1")  # fmt: skip
    cash.review_cash_close(world.reviewer_ctx(), key=uuid.uuid4(),
                           close_id=reviewed.result["close_id"])  # fmt: skip
    pending = cash.record_cash_close(world.ctx(), key=uuid.uuid4(), cash_account_id=world.bank.pk,
                                     cutoff_date=world.at.date(), counted=lcu(9_000),
                                     evidence="SYN-SHEET-2")  # fmt: skip
    return {
        "receipt": str(receipt.pk),
        "reviewed": str(reviewed.result["close_id"]),
        "pending": str(pending.result["close_id"]),
    }


def pages(ids: dict[str, str]) -> dict[str, str]:
    """Registry key -> address, as the poster can open them."""
    return {
        "money": "/money/",
        "expense": "/money/expense/",
        "cash_receipt": "/money/receipt/",
        "internal_transfer": "/money/transfer/",
        "cash_close": "/money/cash-close/",
        "cash_close_detail": f"/money/cash-close/?close={ids['reviewed']}",
        "control_reconciliation": "/money/reconciliation/",
    }


def test_the_money_screens_stay_within_their_declared_regions(
    cash_world: CashWorld, poster: Client, reviewer: Client
) -> None:
    ids = busy(cash_world)
    for key, address in pages(ids).items():
        response = poster.get(address)
        assert response.status_code == 200, (key, address)
        check_page(response.content.decode(), BY_KEY[key].regions)
    # The classify mode and the review mode are the same screens in another state.
    classify = poster.get(f"/money/receipt/?classify={ids['receipt']}")
    check_page(classify.content.decode(), BY_KEY["cash_receipt"].regions)
    review = reviewer.get(f"/money/cash-close/?close={ids['pending']}")
    check_page(review.content.decode(), BY_KEY["cash_close_detail"].regions)
    assert "Record review" in review.content.decode()
    as_maker = poster.get(f"/money/cash-close/?close={ids['pending']}").content.decode()
    assert "another person with cash close access reviews it" in as_maker
    assert "Record review" not in as_maker


def test_the_built_routes_are_the_money_addresses_and_money_is_in_the_bar(
    cash_world: CashWorld, poster: Client
) -> None:
    assert {k: BUILT_ROUTES[k] for k in ("UI-49", "UI-52", "UI-53", "UI-54", "UI-55")} == {
        "UI-49": "/money/",
        "UI-52": "/money/expense/",
        "UI-53": "/money/receipt/",
        "UI-54": "/money/transfer/",
        "UI-55": "/money/cash-close/",
    }
    page = poster.get("/money/").content.decode()
    assert 'href="/money/"' in page and "/prototype/" not in page
    for address in ROUTES[1:]:
        assert f'href="{address}"' in page, address


def test_every_s07_route_refuses_anonymous_and_unauthorized_callers(
    cash_world: CashWorld, password: str, frozen_clock: Clock
) -> None:
    anonymous = Client()
    for address in ROUTES:
        for method in ("get", "post"):
            response = getattr(anonymous, method)(address)
            assert response.status_code == 302, (method, address)
            assert response["Location"].startswith("/login/?next="), address
            json = getattr(anonymous, method)(address, headers={"accept": "application/json"})
            assert json.status_code == 401, (method, address)
    outsider = signed_in(make_person("syn-outsider", ["audit.read"], cash_world.at), password,
                         frozen_clock)  # fmt: skip
    for address in ROUTES:
        for method in ("get", "post"):
            assert getattr(outsider, method)(address).status_code == 403, (method, address)
    # Each screen's own capability: holding the others is not enough.
    needs = {
        "/money/expense/": "expense.post",
        "/money/receipt/": "money.receive",
        "/money/transfer/": "money.pay",
        "/money/cash-close/": "cash.close",
        "/money/reconciliation/": "report.finance",
    }
    from clinic.finance.testing import CASH_CAPABILITIES

    for address, capability in needs.items():
        held = [c for c in CASH_CAPABILITIES if c != capability]
        person = make_person(f"syn-no-{capability.replace('.', '-')}", held, cash_world.at)
        client = signed_in(person, password, frozen_clock)
        assert client.get(address).status_code == 403, address
        assert client.post(address, {"key": str(uuid.uuid4())}).status_code == 403, address


def test_posting_an_expense_and_paying_it_from_the_screen(
    cash_world: CashWorld, poster: Client
) -> None:
    fund(cash_world, 10_000)
    form = {
        "category": str(cash_world.utilities.pk),
        "payee": "SYN Water Board",
        "amount": "45.00",
        "due_date": "",
        "account": str(cash_world.till.pk),
        "key": str(uuid.uuid4()),
    }
    posted_to(poster.post("/money/expense/", {**form, "action": "accrue"}))
    expense = Expense.objects.get(payee__name="SYN Water Board")
    assert expense.amount_minor == 4_500 and not Payment.objects.exists()
    page = poster.get(f"/money/expense/?account={cash_world.till.pk}").content.decode()
    assert expense.document.number in page
    pay = {"action": "pay_open", "expense": str(expense.pk), "account": str(cash_world.till.pk),
           "amount_minor": "4500",
           "key": str(uuid.uuid4())}  # fmt: skip
    posted_to(poster.post("/money/expense/", pay))
    assert Payment.objects.get().amount_minor == 4_500
    posted_to(poster.post("/money/expense/", pay))  # a retry of the same button replays
    assert Payment.objects.count() == 1
    assert net(cash_world.till.account) == 10_000 - 4_500
    # Combined: two linked documents from one button.
    posted_to(poster.post("/money/expense/", {**form, "action": "pay", "payee": "SYN Gas",
                                              "key": str(uuid.uuid4())}))  # fmt: skip
    assert Payment.objects.count() == 2 and net(cash_world.till.account) == 1_000


def test_a_refused_payment_is_shown_on_the_form_and_nothing_is_posted(
    cash_world: CashWorld, poster: Client
) -> None:
    fund(cash_world, 1_000)
    response = poster.post(
        "/money/expense/",
        {"action": "pay", "category": str(cash_world.utilities.pk), "payee": "SYN Gas",
         "amount": "45.00", "account": str(cash_world.till.pk), "key": str(uuid.uuid4())},
    )  # fmt: skip
    assert response.status_code == 200
    html = response.content.decode()
    assert "More than the account&#x27;s recorded cash." in html
    assert "10.00" not in html  # the recorded balance is not disclosed
    assert not Expense.objects.exists()


def test_receiving_classifying_and_transferring_from_the_screens(
    cash_world: CashWorld, poster: Client
) -> None:
    posted_to(poster.post("/money/receipt/", {"amount": "12.50", "reference_source": "",
                                              "reference": "", "account": str(cash_world.till.pk),
                                              "key": str(uuid.uuid4())}))  # fmt: skip
    receipt = CashReceipt.objects.get()
    assert receipt.classification == "unclassified"
    assert receipt.document.number in poster.get("/money/receipt/").content.decode()
    classify = {"reference_source": "bill_book", "reference": "SYN-BB-77", "reason": "SYN found",
                "key": str(uuid.uuid4())}  # fmt: skip
    posted_to(poster.post(f"/money/receipt/?classify={receipt.pk}", classify))
    assert cash.current_class(receipt) == "sales"
    retry = poster.post(f"/money/receipt/?classify={receipt.pk}", classify)
    assert retry["Location"] == f"/operations/{classify['key']}/"  # replays, not 403 (G07-07)
    assert poster.get(f"/money/receipt/?classify={receipt.pk}").status_code == 403
    duplicate = poster.post("/money/receipt/", {"amount": "1.00", "reference_source": "bill_book",
                                                "reference": "syn-bb-77",
                                                "account": str(cash_world.till.pk),
                                                "key": str(uuid.uuid4())})  # fmt: skip
    assert duplicate.status_code == 200 and CashReceipt.objects.count() == 1
    move = {"source": str(cash_world.till.pk), "target": str(cash_world.bank.pk),
            "amount": "10.00", "key": str(uuid.uuid4())}  # fmt: skip
    posted_to(poster.post("/money/transfer/", move))
    assert CashTransfer.objects.get().amount_minor == 1_000
    assert net(cash_world.till.account) + net(cash_world.bank.account) == 1_250


def test_closing_reviewing_and_correcting_from_the_screens(
    cash_world: CashWorld, poster: Client, reviewer: Client
) -> None:
    fund(cash_world, 10_000)
    posted_to(poster.post("/money/cash-close/", {
        "cutoff_date": cash_world.at.date().isoformat(), "counted": "96.00",
        "evidence": "SYN-SHEET-9", "account": str(cash_world.till.pk),
        "key": str(uuid.uuid4())}))  # fmt: skip
    close = CashClose.objects.get()
    assert (close.expected_minor, close.counted_minor, close.variance_minor) == (
        10_000,
        9_600,
        -400,
    )
    address = f"/money/cash-close/?close={close.pk}"
    assert poster.post(address, {"note": "", "key": str(uuid.uuid4())}).status_code == 409
    note = {"note": "SYN recounted", "key": str(uuid.uuid4())}
    posted_to(reviewer.post(address, note))
    assert reviewer.post(address, note)["Location"] == f"/operations/{note['key']}/"
    assert "Post correction" not in poster.get(address).content.decode()  # the maker
    too_much = reviewer.post(address, {"amount": "5.00", "reason": "SYN", "source": "SYN-SLIP",
                                       "remaining_minor": "-400",
                                       "key": str(uuid.uuid4())})  # fmt: skip
    assert too_much.status_code == 200 and not CashCorrection.objects.exists()
    page = reviewer.get(address).content.decode()
    assert 'name="remaining_minor" value="-400"' in page and "lowering recorded cash" in page
    stale = {"amount": "4.00", "reason": "SYN", "source": "SYN-SLIP", "remaining_minor": "400",
             "key": str(uuid.uuid4())}  # fmt: skip
    assert reviewer.post(address, stale).status_code == 200  # drawn for the other direction
    assert not CashCorrection.objects.exists()
    milk = {"amount": "4.00", "reason": "SYN paid out for milk", "source": "SYN-SLIP-3",
            "remaining_minor": "-400", "key": str(uuid.uuid4())}  # fmt: skip
    posted_to(reviewer.post(address, milk))
    # A retry of the same correction goes to its Operation status, not to a refusal (G07-07).
    assert reviewer.post(address, milk)["Location"] == f"/operations/{milk['key']}/"
    correction = CashCorrection.objects.get()
    assert (correction.amount_minor, correction.reason, correction.source) == (
        -400,
        "SYN paid out for milk",
        "SYN-SLIP-3",
    )
    page = poster.get(address).content.decode()
    assert "SYN paid out for milk" in page and "SYN-SLIP-3" in page
    assert net(cash_world.till.account) == 9_600


def test_a_salary_paying_account_is_not_offered_without_cash_full(
    cash_world: CashWorld, password: str, frozen_clock: Clock
) -> None:
    payroll = cash.open_cash_account(cash_world.ctx().authority, code="SYN-PAYROLL",
                                     name="SYN Payroll Account", kind="bank",
                                     pays_salaries=True)  # fmt: skip
    from clinic.finance.testing import CASH_CAPABILITIES

    held = [c for c in CASH_CAPABILITIES if c != "cash.full"]
    client = signed_in(make_person("syn-no-full", held, cash_world.at), password, frozen_clock)
    for address in ("/money/", "/money/receipt/", "/money/transfer/", "/money/cash-close/",
                    "/money/reconciliation/"):  # fmt: skip
        assert "SYN Payroll Account" not in client.get(address).content.decode(), address
    refused = client.post("/money/receipt/", {"amount": "1.00", "account": str(payroll.pk),
                                              "key": str(uuid.uuid4())})  # fmt: skip
    assert refused.status_code == 403 and not CashReceipt.objects.exists()


def crumbs(page: str) -> str:
    return page.split('aria-label="Breadcrumb"', 1)[1].split("</nav>", 1)[0]


def test_a_salary_paying_account_stays_out_of_history_without_payroll_read(
    cash_world: CashWorld, password: str, frozen_clock: Clock
) -> None:
    """Gate G07-03: the doctor-reviewer bundle (audit.read and report.finance, no cash.full)
    cannot open a salary-paying account's documents or read their lines in History, nor rebuild
    the account from the reconciliation or the open expenses."""
    payroll = cash.open_cash_account(cash_world.ctx().authority, code="SYN-PAYROLL",
                                     name="SYN Payroll Account", kind="bank",
                                     pays_salaries=True)  # fmt: skip
    receipt = cash.receive_cash(cash_world.ctx(), key=uuid.uuid4(), cash_account_id=payroll.pk,
                                amount=lcu(5_000))  # fmt: skip
    accrued = cash.post_expense(cash_world.ctx(), key=uuid.uuid4(),
                                expense=cash.ExpenseInput(cash_world.utilities.pk, "SYN Cleaner",
                                                          lcu(3_000)))  # fmt: skip
    expense = Expense.objects.get(document_id=accrued.document_id)
    paid = cash.pay_expense(cash_world.ctx(), key=uuid.uuid4(), expense_id=expense.pk,
                            cash_account_id=payroll.pk, amount=lcu(1_000))  # fmt: skip
    viewer = signed_in(make_person("syn-doctor", ["audit.read", "report.finance"], cash_world.at),
                       password, frozen_clock)  # fmt: skip
    for document_id in (receipt.document_id, paid.document_id):
        assert viewer.get(f"/history/{document_id}/").status_code in (403, 404)
        assert "SYN Payroll Account" not in viewer.get("/history/").content.decode()
    expense_page = viewer.get(f"/history/{expense.document_id}/").content.decode()
    assert expense.document.number in expense_page and "SYN Payroll Account" not in expense_page
    page = viewer.get("/money/reconciliation/").content.decode()
    assert "Expense payable" not in page and "SYN Payroll Account" not in page
    assert 'href="/money/"' not in crumbs(page)  # no breadcrumb to a refused page (G07-16)
    assert 'href="/money/"' in crumbs(signed_in(cash_world.poster, password, frozen_clock)
                                      .get("/money/reconciliation/").content.decode())  # fmt: skip
    clerk = make_person("syn-clerk", ["expense.post", "money.pay"], cash_world.at)
    assert reports.open_expenses(context_for(clerk, cash_world.at).authority) == [(expense, None)]
    shown = signed_in(clerk, password, frozen_clock).get("/money/expense/").content.decode()
    # D07-27: the due is labelled "Withheld" (S09's word, D09-23) where it said "Not shown"; the
    # amount is still absent.
    assert "Withheld: paid in part" in shown and "20.00" not in shown


def test_the_read_only_money_pages_refuse_other_methods(poster: Client) -> None:
    for address in ("/money/", "/money/reconciliation/"):
        assert poster.post(address, {}).status_code == 405, address


def test_the_money_screens_fit_phone_and_laptop_width_in_a_real_browser(
    cash_world: CashWorld, poster: Client, reviewer: Client
) -> None:
    from playwright.sync_api import sync_playwright

    from clinic.ui.tests.test_browser_layout import CSS

    ids = busy(cash_world)
    rendered: dict[str, tuple[str, tuple[str, ...]]] = {}
    for key, address in pages(ids).items():
        response = poster.get(address)
        assert response.status_code == 200, address
        rendered[address] = (response.content.decode(), BY_KEY[key].regions)
    classify = f"/money/receipt/?classify={ids['receipt']}"
    rendered[classify] = (poster.get(classify).content.decode(), BY_KEY["cash_receipt"].regions)
    review = f"/money/cash-close/?close={ids['pending']}"
    rendered[review] = (reviewer.get(review).content.decode(), BY_KEY["cash_close_detail"].regions)
    stylesheet = CSS.read_bytes()
    problems: list[str] = []

    def serve(route: Any) -> None:
        path = route.request.url.removeprefix(HOST)
        if path.startswith("/static/clinic/app.css"):
            route.fulfill(status=200, content_type="text/css", body=stylesheet)
        elif path in rendered:
            route.fulfill(
                status=200, content_type="text/html; charset=utf-8", body=rendered[path][0]
            )
        else:
            route.fulfill(status=404, content_type="text/plain", body="")

    with sync_playwright() as playwright:
        browser = _launch(playwright)
        try:
            for width in WIDTHS:
                context = browser.new_context(viewport={"width": width, "height": 900})
                page = context.new_page()
                page.route("**/*", serve)
                for path, (_html, regions) in rendered.items():
                    page.goto(HOST + path)
                    problems += browser_problems(page, f"{width}px {path}", width, regions)
                context.close()
        finally:
            browser.close()
    assert not problems, "\n".join(problems[:25])
