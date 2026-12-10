"""S09 gate round 1 (G09-01 to G09-17): a regression test for each finding fixed in code.

G09-01 is attacked at pay size: the till funds the salary account with a distinctive amount and
a viewer without ``cash.full`` tries every money surface (pages, JSON by query and by header, the
transactions lists and the exports), every one-day window around the transfer, and the
``account`` filter with the till's and the salary account's ids. The amount must appear nowhere,
neither as a number nor as the difference of two numbers the viewer was shown.
"""

from __future__ import annotations

import itertools
import re
import uuid
from collections.abc import Callable
from datetime import date
from typing import Any

import pytest
from django.test import Client

from clinic.finance import cash
from clinic.finance.supplier_testing import SupplierWorld
from clinic.operations.testing import lcu, without_identifiers
from clinic.people.testing import PayWorld, build_pay_world
from clinic.reporting.envelope import WITHHELD
from clinic.reporting.testing import day, read
from clinic.reporting.tests.test_money_metrics import at
from clinic.ui.forest import ROLE as FOREST_ROLE

pytestmark = pytest.mark.django_db

FUNDING = 4_321_987  # the till's transfer to the salary account (minor units), on 4 November
RETURNED = 1_234_567  # money moved back from the salary account to the till, on 6 November
NET = FUNDING - RETURNED  # the till's net hidden change over the week
TOKENS = (FUNDING, RETURNED, NET)
UNTOUCHED = 77_777  # received into a bank account that never meets the salary account
FLOW_METRICS = ("cash-flow", "cash-variance", "operating-expense")  # take from and as_of
MONEY_METRICS = ("cash-flow", "cash-variance", "money-open-items", "supplier-payable",
                 "operating-expense")  # fmt: skip
DAYS = [date(2026, 11, d).isoformat() for d in range(2, 9)]


@pytest.fixture
def funded(supplier_world: SupplierWorld, frozen_clock: Any) -> tuple[SupplierWorld, PayWorld]:
    pay_world = build_pay_world(frozen_clock.now())
    world = supplier_world
    at(world, day(11, 3))
    world.fund(5_000_000)
    at(world, day(11, 4))
    cash.post_expense(
        world.cash.ctx(),
        key=uuid.uuid4(),
        expense=cash.ExpenseInput(
            category_id=world.cash.utilities.pk, payee="SYN Power", amount=lcu(321)
        ),
        pay_from=world.cash.till.pk,
    )
    cash.transfer_cash(
        world.cash.ctx(),
        key=uuid.uuid4(),
        source_id=world.cash.till.pk,
        target_id=pay_world.salary.pk,
        amount=lcu(FUNDING),
    )
    at(world, day(11, 6))
    pay_world.cash.at = day(11, 6)
    full = pay_world.cash.ctx()
    cash.transfer_cash(
        full,
        key=uuid.uuid4(),
        source_id=pay_world.salary.pk,
        target_id=world.cash.till.pk,
        amount=lcu(RETURNED),
    )
    safe = cash.open_cash_account(
        world.cash.ctx().authority, code="SYN-G01-SAFE", name="SYN Untouched bank", kind="bank"
    )
    cash.receive_cash(
        world.cash.ctx(), key=uuid.uuid4(), cash_account_id=safe.pk, amount=lcu(UNTOUCHED)
    )
    at(world, day(11, 7))
    cash.record_cash_close(
        world.cash.ctx(),
        key=uuid.uuid4(),
        cash_account_id=world.cash.till.pk,
        cutoff_date=date(2026, 11, 7),
        counted=lcu(5_000_000 - 321 - FUNDING + RETURNED - 10),
        evidence="SYN counted",
    )
    frozen_clock.current = day(11, 10)
    return world, pay_world


# Random text that is not a figure: record ids, the CSRF token, and the synthetic labels the
# fixtures build with a random hex tag ("SYN-TILL-77003a", "syn-viewer-123456", "SYN Till 770031").
# A chance run of such digits twice equalled a difference the withholding tests forbid.
NOT_FIGURES = (
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
    r'name="csrfmiddlewaretoken" value="[^"]*"',
    r"\b[A-Za-z][A-Za-z0-9]*(?:-[A-Za-z0-9]+)+\b",
    r"\bSYN(?: [A-Za-z]+)+ [0-9a-f]{6,8}\b",
)


def numbers(text: str) -> set[int]:
    """Every whole number in a response, as minor units and as a displayed amount (1,234.56),
    after removing what ``NOT_FIGURES`` names."""
    for pattern in NOT_FIGURES:
        text = re.sub(pattern, " ", text)
    found = {int(n) for n in re.findall(r"(?<![\d.,])-?\d+(?![\d.,]*\d)", text)}
    for shown in re.findall(r"-?\d{1,3}(?:,\d{3})*\.\d{2}", text):
        found.add(int(shown.replace(",", "").replace(".", "")))
    return {abs(n) for n in found}


def test_numbers_reads_figures_and_ignores_identifiers_and_synthetic_labels() -> None:
    text = (
        '<a href="/history/31b79923-2eb8-486b-b765-8e9f9852a4ae/">SYN Till 770031</a> '
        "(SYN-TILL-77003a) by syn-viewer-123456, ref SYN-BB-1234abcd: LCU 1,234.56 and -500 "
        'on 2026-11-05 <input type="hidden" name="csrfmiddlewaretoken" value="a1b2c3d4e5f6">'
    )
    assert numbers(text) == {123456, 500, 2026, 11, 5}


def surfaces(world: tuple[SupplierWorld, PayWorld]) -> list[tuple[str, dict[str, str]]]:
    base, pay_world = world
    accounts = [{}, {"account": str(base.cash.till.pk)}, {"account": str(pay_world.salary.pk)}]
    queries: list[tuple[str, dict[str, str]]] = []
    windows: list[dict[str, str]] = [
        {},
        *({"from": d, "as_of": d} for d in DAYS),
        {"from": DAYS[0], "as_of": DAYS[-1]},
    ]
    for metric in MONEY_METRICS:
        if metric in FLOW_METRICS:
            asked = windows
        elif metric == "supplier-payable":  # a position: each day as a cutoff, no "from"
            asked = [{}, *({"as_of": d} for d in DAYS)]
        else:  # money-open-items is current state only: no date at all
            asked = [{}]
        for window in asked:
            query = dict(window)
            for extra in accounts if metric == "cash-flow" else [{}]:
                for view in (
                    ("summary", "transactions")
                    if metric in {"cash-flow", "supplier-payable", "operating-expense"}
                    else ("summary",)
                ):
                    queries.append((metric, {**query, **extra, "view": view}))
    return queries


@pytest.mark.parametrize(
    "capabilities",
    [
        sorted(FOREST_ROLE["finance_operator"].capabilities | {"data.export", "audit.read"}),
        sorted(FOREST_ROLE["doctor_reviewer"].capabilities),
    ],
    ids=["finance_operator+export+audit", "doctor_reviewer"],
)
def test_the_salary_funding_cannot_be_rebuilt_from_any_money_surface(
    funded: tuple[SupplierWorld, PayWorld],
    client_for: Callable[..., Client],
    capabilities: list[str],
) -> None:
    client = client_for(*capabilities)
    shown: set[int] = set()
    for metric, query in surfaces(funded):
        for response in (
            client.get(f"/reports/{metric}/", {**query, "format": "json"}),
            client.get(f"/reports/{metric}/", query, HTTP_ACCEPT="application/json"),
            client.get(f"/reports/{metric}/", query),
            client.post("/history/export/", {"metric": metric, **query}),
        ):
            # every query asked is a valid one, so every one is read (G09 round 2)
            assert response.status_code == 200, (metric, query, response.status_code)
            body = response.content.decode()
            values = numbers(body)
            assert not values & set(TOKENS), (metric, query)
            shown |= values
    for page in ("/overview/", "/overview/money/"):
        values = numbers(client.get(page).content.decode())
        assert not values & set(TOKENS), page
        shown |= values
    # nor as the difference of any two numbers this person was shown, anywhere
    differences = {abs(a - b) for a, b in itertools.combinations(shown, 2)}
    assert not differences & set(TOKENS)


def test_the_scan_finds_the_funding_where_it_may_be_shown(
    funded: tuple[SupplierWorld, PayWorld], client_for: Callable[..., Client]
) -> None:
    """The scan above is not vacuous: for a holder of ``cash.full`` the same reading finds the
    amount in a one-day window of the till's lines, as JSON and as a page."""
    client = client_for("report.finance", "cash.full")
    query = {"from": "2026-11-04", "as_of": "2026-11-04", "view": "transactions"}
    assert FUNDING in numbers(
        client.get("/reports/cash-flow/", {**query, "format": "json"}).content.decode()
    )
    assert FUNDING in numbers(client.get("/reports/cash-flow/", query).content.decode())


def test_the_tills_figures_that_would_include_the_funding_are_withheld_in_every_window(
    funded: tuple[SupplierWorld, PayWorld], viewer: Callable[..., Any]
) -> None:
    world, _ = funded
    seeing = viewer("report.finance", "audit.read")
    for d in DAYS:
        report = read(seeing, "cash-flow", {"from": d, "as_of": d})
        till = next(r for r in report.rows if r.cells["account"] == world.cash.till.account.name)
        # the same cells are withheld every day, so the withholding marks no date
        assert [till.cells[k] for k in ("opening", "cash_in", "cash_out", "closing")] == [
            WITHHELD,
            WITHHELD,
            WITHHELD,
            WITHHELD,
        ], d
        assert report.coverage == "incomplete" and report.withheld_count == 1
        listed = read(seeing, "cash-flow", {"from": d, "as_of": d, "view": "transactions"})
        assert "Lines of documents you may not see" in listed.omitted  # every day alike
        assert listed.withheld_note == report.withheld_note
    variance = read(seeing, "cash-variance", {"from": DAYS[0], "as_of": DAYS[-1]})
    [close] = variance.rows
    assert close.cells["expected"] is WITHHELD and close.cells["counted"] is WITHHELD
    # D09-25 (S07 review finding 1): the variance was shown here; a person who records a close
    # types the count, so counted less the variance gave the recorded cash. Now withheld too.
    assert close.cells["variance"] is WITHHELD
    assert variance.figures[0].value is WITHHELD
    # an account that never met a hidden line keeps every figure, and its rows add up as before
    week = read(seeing, "cash-flow", {"from": DAYS[0], "as_of": DAYS[-1]})
    safe = next(r for r in week.rows if r.cells["account"] == "SYN Untouched bank")
    assert [safe.cells[k] for k in ("opening", "cash_in", "cash_out", "closing")] == [
        0,
        UNTOUCHED,
        0,
        UNTOUCHED,
    ]
    assert week.withheld_count == 1  # the till alone is withheld, not the untouched bank
    from clinic.finance.models import CashAccount

    safe_id = CashAccount.objects.get(account__name="SYN Untouched bank").pk
    alone = read(seeing, "cash-flow", {"from": DAYS[0], "as_of": DAYS[-1], "account": str(safe_id)})
    assert alone.coverage == "complete" and alone.withheld_count == 0
    assert [f.value for f in alone.figures] == [UNTOUCHED, 0]
    # a holder of cash.full sees every figure (D08-14) and the lines themselves
    day4 = {"from": "2026-11-04", "as_of": "2026-11-04"}
    full = read(viewer("report.finance", "cash.full"), "cash-flow", day4)
    till = next(r for r in full.rows if r.cells["account"] == world.cash.till.account.name)
    assert till.cells["transfers_out"] == FUNDING and full.withheld_count == 0


def test_the_salary_account_filter_answers_like_an_account_with_nothing(
    funded: tuple[SupplierWorld, PayWorld], viewer: Callable[..., Any]
) -> None:
    _, pay_world = funded
    seeing = viewer("report.finance")
    for view in ("summary", "transactions"):
        report = read(
            seeing,
            "cash-flow",
            {"from": DAYS[0], "account": str(pay_world.salary.pk), "view": view},
        )
        assert report.rows == []
        assert all(f.value in (0, None) or str(f.value) == "none" for f in report.figures)
        nowhere = read(
            seeing, "cash-flow", {"from": DAYS[0], "account": str(uuid.uuid4()), "view": view}
        )
        assert [f.value for f in report.figures] == [f.value for f in nowhere.figures]


def test_a_cash_full_holder_without_the_pay_grant_sees_pay_payments_on_screen_not_in_files(
    funded: tuple[SupplierWorld, PayWorld], client_for: Callable[..., Client]
) -> None:
    """Recorded exposure (G09-06, Q-03): D08-14 lets ``cash.full`` see the salary account and its
    lines, so a holder without ``payroll.read`` reads each pay payment's number, date and amount in
    the cash drill-down. Files never carry it (D09-08)."""
    from clinic.people.testing import accrue
    from clinic.people.testing import pay as pay_salary

    _, pay_world = funded
    pay_world.at = pay_world.cash.at = day(11, 8)  # the pay is recorded on 8 November
    pay_world.fund(1_000_000)
    original = accrue(pay_world, 765_432)
    pay_salary(pay_world, original, 654_321)
    client = client_for("report.finance", "cash.full", "audit.read", "data.export")
    query = {"from": DAYS[0], "account": str(pay_world.salary.pk), "view": "transactions"}
    on_screen = client.get("/reports/cash-flow/", {**query, "format": "json"}).json()
    assert "654321" in [row["cash_out"] for row in on_screen["rows"]]  # the exposure, as it is
    in_file = without_identifiers(
        client.post("/history/export/", {"metric": "cash-flow", **query}).content.decode()
    )
    assert "654321" not in in_file and pay_world.salary.account.name not in in_file


def test_a_pay_administrator_reads_pay_only_in_its_own_report_and_exports_none(
    funded: tuple[SupplierWorld, PayWorld], client_for: Callable[..., Client]
) -> None:
    client = client_for(*sorted(FOREST_ROLE["pay_administrator"].capabilities))
    assert client.get("/reports/payroll/", {"format": "json"}).status_code == 200
    for metric in MONEY_METRICS:  # no report.finance: the money reports do not exist for them
        assert client.get(f"/reports/{metric}/", {"format": "json"}).status_code == 403, metric
    assert client.get("/overview/").status_code == 403
    assert client.post("/history/export/", {"metric": "payroll"}).status_code == 403  # no grant


# --- G09-02 and G09-03: the preview is the file's report; the file is kept ----------------------


def test_the_export_preview_reads_what_the_file_will_hold(
    funded: tuple[SupplierWorld, PayWorld], client_for: Callable[..., Client]
) -> None:
    _, pay_world = funded
    client = client_for("report.finance", "cash.full", "audit.read", "data.export")
    query = {"metric": "cash-flow", "from": DAYS[0]}
    page = client.get("/history/export/", query)
    html = page.content.decode()
    # the preview is narrowed like the file: no cash.full in its scope, the salary account left out
    assert "cash.full" not in html.split("Filters applied")[0]
    assert pay_world.salary.account.name not in html
    assert "Coverage" in html and "Incomplete" in html
    body = client.post("/history/export/", query).content.decode()
    assert pay_world.salary.account.name not in body


def test_an_export_keeps_its_file_and_the_latest_recording_time_it_was_read_through(
    funded: tuple[SupplierWorld, PayWorld], client_for: Callable[..., Client], frozen_clock: Any
) -> None:
    import hashlib

    from clinic.operations.models import PostedDocument
    from clinic.reporting.models import ReportExport

    world, _ = funded
    client = client_for("report.finance", "audit.read", "data.export")
    query = {"metric": "operating-expense", "from": DAYS[0], "as_of": DAYS[-1]}
    first = client.post("/history/export/", query)
    stored = ReportExport.objects.get()
    assert stored.content == first.content.decode()
    assert stored.sha256 == hashlib.sha256(first.content).hexdigest()
    latest = PostedDocument.objects.order_by("-posted_at").first()
    assert latest is not None and stored.posted_through == latest.posted_at
    assert stored.manifest["posted_through_utc"] == latest.posted_at.isoformat()
    # an expense recorded later but dated inside the exported period changes a new export, not
    # the stored one
    at(world, day(11, 9))
    cash.post_expense(
        world.cash.ctx(),
        key=uuid.uuid4(),
        expense=cash.ExpenseInput(
            category_id=world.cash.utilities.pk, payee="SYN Late", amount=lcu(77)
        ),
        posting_date=date(2026, 11, 5),
    )
    frozen_clock.current = day(11, 10, 12)
    second = client.post("/history/export/", query)
    assert second.content != first.content
    older, newer = ReportExport.objects.order_by("generated_at")
    assert older.content == first.content.decode() and newer.content == second.content.decode()
    assert newer.posted_through is not None and stored.posted_through is not None
    assert newer.posted_through > stored.posted_through


# --- G09-04 and G09-10: the valuation drills to its layers; exact cost; reversal by cutoff ----


def test_the_valuation_drills_to_its_layers_and_never_to_a_refusal(
    supplier_world: SupplierWorld, viewer: Callable[..., Any], frozen_clock: Any
) -> None:
    from clinic.reporting import registry
    from clinic.reporting.tests.test_stock_metrics import invoice_part

    world = supplier_world
    at(world, day(11, 3))
    line = world.receive("100")
    invoice_part(world, line, 1_000, "40", "SYN-INV-A")
    frozen_clock.current = day(11, 10)
    finance_only = viewer("report.finance", "audit.read")
    summary = read(finance_only, "valuation", {})
    [row] = summary.rows
    assert row.link.startswith("/reports/valuation/?") and "view=transactions" in row.link
    assert registry.openable(finance_only, row.link)
    assert not registry.openable(finance_only, "/reports/on-hand/?view=transactions")
    assert not registry.openable(finance_only, "/overview/stock/")
    layers = read(finance_only, "valuation", {"view": "transactions", "item": str(world.item.pk)})
    [layer] = layers.rows
    assert layer.cells["remaining"] == 100 and layer.cells["matched_qty"] == 40
    assert layer.cells["matched_amount"] == 1_000 and layer.cells["unit_cost"] == 25
    assert layer.cells["basis"] == "Invoice matches" and layer.link.startswith("/history/")
    assert layer.cells["value"] == 2_500 and row.cells["value"] == 2_500


def test_a_large_quantity_is_valued_from_the_exact_ratio_and_rounded_once(
    supplier_world: SupplierWorld, viewer: Callable[..., Any], frozen_clock: Any
) -> None:
    from clinic.reporting.tests.test_stock_metrics import invoice_part

    world = supplier_world
    at(world, day(11, 3))
    line = world.receive("3000000")
    invoice_part(world, line, 1_000_000, "3000000", "SYN-INV-BIG")
    frozen_clock.current = day(11, 10)
    report = read(viewer("report.finance"), "valuation", {})
    assert report.rows[0].cells["value"] == 1_000_000  # not 999 999 (a rounded unit cost)
    assert report.figures[0].value == 1_000_000


def test_an_invoice_reversal_changes_the_valuation_only_from_its_own_date(
    supplier_world: SupplierWorld, viewer: Callable[..., Any], frozen_clock: Any
) -> None:
    from clinic.finance.models import SupplierInvoice
    from clinic.operations.reversal import reverse_document
    from clinic.reporting.tests.test_stock_metrics import invoice_part

    world = supplier_world
    at(world, day(11, 3))
    line = world.receive("100")
    at(world, day(11, 4))
    invoice_part(world, line, 1_300, "100", "SYN-INV-R")
    invoice = SupplierInvoice.objects.get(reference="SYN-INV-R")
    assert invoice.posted_document_id is not None
    at(world, day(11, 6))
    reverse_document(
        world.ctx(),
        key=uuid.uuid4(),
        document_id=invoice.posted_document_id,
        reason="SYN entered against the wrong delivery",
    )
    frozen_clock.current = day(11, 10)
    seeing = viewer("report.finance")
    values = [
        read(seeing, "valuation", {"as_of": d}).rows[0].cells["value"]
        for d in ("2026-11-03", "2026-11-05", "2026-11-07")
    ]
    assert values == [None, 1_300, None]  # unknown, then known, then unknown again


def test_a_near_expiry_row_opens_its_own_batch(
    stock_world: Any, viewer: Callable[..., Any], frozen_clock: Any
) -> None:
    from clinic.reporting.testing import receive

    world = stock_world
    receive(world, "10", at=day(11, 2), batch=world.batch_a)
    receive(world, "5", at=day(11, 2), batch=world.batch_b)
    frozen_clock.current = day(11, 4)
    seeing = viewer("report.stock")
    report = read(seeing, "near-expiry", {"horizon_days": "730"})
    for row in report.rows:
        assert "batch=" in row.link
        batch = row.link.split("batch=")[1].split("&")[0]
        moves = read(seeing, "on-hand", {"view": "transactions", "batch": batch})
        assert {r.cells["lot"] for r in moves.rows} == {row.cells["lot"]}


# --- G09-07 and G09-08: one recorded-time basis for variance; stale periods outside the window --


def test_a_correction_recorded_later_but_dated_earlier_does_not_change_an_earlier_report(
    supplier_world: SupplierWorld, viewer: Callable[..., Any], frozen_clock: Any
) -> None:
    from clinic.finance.models import CashClose
    from clinic.finance.testing import make_person
    from clinic.operations.testing import context_for

    world = supplier_world
    at(world, day(11, 3))
    world.fund(2_000)
    at(world, day(11, 5))
    cash.record_cash_close(
        world.cash.ctx(), key=uuid.uuid4(), cash_account_id=world.cash.till.pk,
        cutoff_date=date(2026, 11, 5), counted=lcu(1_990), evidence="SYN counted",
    )  # fmt: skip
    close = CashClose.objects.get()
    reviewer = make_person("syn-g07-reviewer", ["cash.close", "cash.full"], day(11, 3))
    cash.review_cash_close(
        context_for(reviewer, day(11, 5, 12)), key=uuid.uuid4(), close_id=close.pk, note="SYN"
    )
    # recorded on 8 November, dated 5 November
    cash.correct_cash(
        context_for(reviewer, day(11, 8)), key=uuid.uuid4(), close_id=close.pk,
        amount=lcu(10), reason="SYN counted short", source="SYN till slip",
        posting_date=date(2026, 11, 5),
    )  # fmt: skip
    frozen_clock.current = day(11, 10)
    seeing = viewer("report.finance")
    then = read(seeing, "cash-variance", {"from": "2026-11-01", "as_of": "2026-11-05"})
    assert then.rows[0].cells["status"] == "Reviewed, difference left to correct"
    now = read(seeing, "cash-variance", {"from": "2026-11-01", "as_of": "2026-11-09"})
    assert now.rows[0].cells["status"] == "Reviewed"


def test_a_confirmed_period_that_went_stale_outside_the_window_is_counted_as_excluded(
    period_world: Any, viewer: Callable[..., Any], frozen_clock: Any
) -> None:
    from clinic.reconciliation import periods
    from clinic.reconciliation.models import ReconciliationPeriod
    from clinic.reconciliation.testing import day as rday
    from clinic.reconciliation.testing import local
    from clinic.reporting.tests.test_review_purchasing_metrics import rec01

    w = period_world
    rec01(w, frozen_clock)
    period = ReconciliationPeriod.objects.get()
    frozen_clock.current = rday(10, 9)
    periods.acknowledge(w.ctx(w.reviewer), key=uuid.uuid4(), period_id=period.pk)
    frozen_clock.current = rday(12, 20)
    seeing = viewer("report.stock", name="syn-g08-viewer", at=rday(9, 1))
    # R11: an older period that is confirmed and still current waits for nobody
    quiet = read(seeing, "reconciliations-awaiting-review", {"window_days": "60"})
    assert quiet.rows == [] and quiet.excluded_count == 0
    w.bill(local(10, 4), "1")  # a bill line recorded after the acknowledgment: stale
    assert periods.compute(period).state == "stale"
    near = read(seeing, "reconciliations-awaiting-review", {"window_days": "60"})
    assert near.rows == [] and near.excluded_count == 1  # confirmed once, waiting again
    wide = read(seeing, "reconciliations-awaiting-review", {})
    assert len(wide.rows) == 1 and wide.excluded_count == 0


# --- G09-13 and G09-17: breadcrumbs from the forest; a refusal records the report's own grant ---


def test_breadcrumbs_follow_the_persons_own_tree(
    supplier_world: SupplierWorld, client_for: Callable[..., Client]
) -> None:
    finance = client_for("report.finance")
    stock = client_for("report.stock")

    def crumbs(client: Client, url: str) -> list[tuple[str, str]]:
        response = client.get(url)
        assert response.status_code == 200, url
        return [(c["label"], c.get("url", "")) for c in response.context["breadcrumb"]]

    assert crumbs(finance, "/overview/money/") == [("Overview", "/overview/"),
                                                  ("Money overview", "")]  # fmt: skip
    # the valuation estimate is filed under Stock watch, which a finance viewer does not see
    assert crumbs(finance, "/reports/valuation/") == [("Overview", "/overview/"),
                                                     ("Valuation estimate", "")]  # fmt: skip
    stock_crumbs = crumbs(stock, "/reports/on-hand/")
    assert stock_crumbs[:2] == [("Overview", "/overview/"), ("Stock watch", "/overview/stock/")]
    assert crumbs(finance, "/overview/") == [("Overview", "")]


def test_a_refused_pay_report_records_the_pay_grant(
    supplier_world: SupplierWorld, client_for: Callable[..., Client]
) -> None:
    from clinic.identity.models import IdentityEvent

    client = client_for("report.finance")
    assert client.get("/reports/payroll/").status_code == 403
    assert client.get("/reports/no-such-report/").status_code == 403
    recorded = {
        event.detail["path"]: event.capability
        for event in IdentityEvent.objects.filter(action="access.denied")
    }
    assert recorded == {
        "/reports/payroll/": "payroll.read",
        "/reports/no-such-report/": "report.stock,report.finance",
    }


# --- G09-15: none, withheld and unknown each mean one thing ----------------------------------


def test_an_open_amount_paid_in_part_from_a_hidden_account_is_withheld_not_unknown(
    supplier_world: SupplierWorld, viewer: Callable[..., Any], frozen_clock: Any
) -> None:
    from clinic.finance.models import Expense
    from clinic.reporting.envelope import NOTHING

    world = supplier_world
    at(world, day(11, 3))
    ctx = world.cash.ctx()
    payroll = cash.open_cash_account(ctx.authority, code="SYN-G15", name="SYN Payroll",
                                     kind="bank", pays_salaries=True)  # fmt: skip
    cash.receive_cash(ctx, key=uuid.uuid4(), cash_account_id=payroll.pk, amount=lcu(5_000))
    accrued = cash.post_expense(ctx, key=uuid.uuid4(), expense=cash.ExpenseInput(
        world.cash.utilities.pk, "SYN Cleaner", lcu(3_000)))  # fmt: skip
    expense = Expense.objects.get(document_id=accrued.document_id)
    cash.pay_expense(ctx, key=uuid.uuid4(), expense_id=expense.pk, cash_account_id=payroll.pk,
                     amount=lcu(1_000))  # fmt: skip
    frozen_clock.current = day(11, 10)
    report = read(viewer("report.finance"), "money-open-items", {})
    rows = {row.cells["what"]: row.cells for row in report.rows}
    assert rows["Expenses awaiting payment"]["count"] == 1
    assert rows["Expenses awaiting payment"]["amount"] is WITHHELD
    assert rows["Cash closes awaiting review"]["amount"] is NOTHING  # an empty line: "none"
    assert report.withheld_count == 1 and report.coverage == "incomplete"
    assert report.unknown_count == 0
    full = read(viewer("report.finance", "cash.full", name="syn-g15-full"), "money-open-items", {})
    assert {r.cells["what"]: r.cells for r in full.rows}["Expenses awaiting payment"][
        "amount"
    ] == 2_000


# --- G09-11: a summary figure drills to the lines it is made of ------------------------------


def test_summary_figures_open_their_own_lines_with_the_same_period_and_filters(
    funded: tuple[SupplierWorld, PayWorld], viewer: Callable[..., Any]
) -> None:
    from urllib.parse import parse_qs, urlsplit

    world, _ = funded
    seeing = viewer("report.finance", "cash.full", name="syn-g11-full")
    query = {"from": "2026-11-02", "as_of": "2026-11-08", "account": str(world.cash.till.pk)}
    flow = read(seeing, "cash-flow", query)
    links = {f.key: f.link for f in flow.figures}
    assert links["cash_in"] == links["cash_out"]
    sent = parse_qs(urlsplit(links["cash_in"]).query)
    assert {k: v[0] for k, v in sent.items()} == {**query, "view": "transactions"}
    lines = read(seeing, "cash-flow", {**query, "view": "transactions"})
    listed = {f.key: f.value for f in lines.figures}
    shown = {f.key: f.value for f in flow.figures}
    # the lines include the transfers, which the summary shows in their own columns
    [till] = flow.rows
    assert listed["listed_in"] == shown["cash_in"] + till.cells["transfers_in"]
    assert listed["listed_out"] == shown["cash_out"] + till.cells["transfers_out"]
    expense = read(seeing, "operating-expense", {"from": "2026-11-01"})
    assert "view=transactions" in expense.figures[0].link
    payable = read(seeing, "supplier-payable", {})
    assert "view=transactions" in payable.figures[0].link


# --- G09-17: unlike counts, inactive stock, the clinic zone, the valuation link -------------


def test_a_dashboard_does_not_add_counts_of_unlike_things(
    funded: tuple[SupplierWorld, PayWorld], client_for: Callable[..., Client]
) -> None:
    response = client_for("report.stock", "report.finance").get("/overview/")
    top = response.context["report"]
    assert top.unknown_count == 0 and top.excluded_count == 0
    assert "reports below leave something unknown, withheld or excluded" in top.coverage_text
    assert "each one says what" in response.content.decode()


def test_an_inactive_medicine_that_still_holds_stock_is_listed_for_counting(
    stock_world: Any, viewer: Callable[..., Any], frozen_clock: Any
) -> None:
    from clinic.reporting.testing import receive

    world = stock_world
    receive(world, "10", at=day(11, 2), batch=world.batch_a)
    world.item.is_active = False
    world.item.save(update_fields=["is_active"])
    frozen_clock.current = day(11, 4)
    report = read(viewer("report.stock"), "last-count", {})
    assert [row.cells["status"] for row in report.rows] == ["Never counted"]
    assert report.excluded_count == 0


def test_cutoffs_and_dates_use_the_clinic_zone_whatever_zone_is_active(
    stock_world: Any, viewer: Callable[..., Any], frozen_clock: Any
) -> None:
    from django.utils import timezone

    from clinic.reporting.base import clinic_zone, local_day_end
    from clinic.reporting.testing import receive

    world = stock_world
    receive(world, "10", at=day(11, 2), batch=world.batch_a)
    frozen_clock.current = day(11, 4)
    seeing = viewer("report.stock")
    expected = read(seeing, "on-hand", {"as_of": "2026-11-02"})
    end = local_day_end(date(2026, 11, 2))
    with timezone.override("Pacific/Kiritimati"):  # fourteen hours ahead of UTC
        assert local_day_end(date(2026, 11, 2)) == end
        moved = read(seeing, "on-hand", {"as_of": "2026-11-02"})
    assert end.tzinfo == clinic_zone()
    assert [r.cells for r in moved.rows] == [r.cells for r in expected.rows]
    assert moved.clinic_timezone == str(clinic_zone())


def test_the_valuation_estimate_is_linked_from_the_money_overview(
    supplier_world: SupplierWorld, client_for: Callable[..., Client]
) -> None:
    page = client_for("report.finance").get("/overview/money/").content.decode()
    assert 'href="/reports/valuation/"' in page
