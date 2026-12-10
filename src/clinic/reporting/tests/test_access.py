"""T12 for S09: every role attacks every report page, JSON report and export, and no response may
carry a pay figure, a pay label, a salary account's name or balance, or a total from which wages
could be inferred; unauthorized fields are absent, not zero.

The world has restricted figures with distinctive minor-unit amounts (so a leak is searchable in
every rendering): a salary-paying account funded with 9 999 900, a pay accrual of 7 654 300 and a
pay payment of 7 000 000. The visible money (a till, a supplier, two expenses) uses small amounts.
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Callable
from typing import Any

import pytest
from django.test import Client

from clinic.finance import cash, supplier_money, suppliers
from clinic.finance.models import Obligation, SupplierInvoice
from clinic.finance.supplier_testing import SupplierWorld
from clinic.operations.testing import lcu, without_identifiers
from clinic.people.testing import PayWorld, accrue, build_pay_world
from clinic.people.testing import pay as pay_salary
from clinic.reporting import registry
from clinic.reporting.testing import day
from clinic.ui.forest import ROLE as FOREST_ROLE

pytestmark = pytest.mark.django_db

SALARY_FUNDING, ACCRUAL, PAID = 9_999_900, 7_654_300, 7_000_000
TILL_FUNDING = 2_468_013  # moved from the till to the salary account: a distinctive amount
SALARY_BALANCE = SALARY_FUNDING - PAID + TILL_FUNDING  # the salary account's close: expected
AMOUNTS = (SALARY_FUNDING, ACCRUAL, PAID, ACCRUAL - PAID, TILL_FUNDING, SALARY_BALANCE)


def _shown(minor: int) -> str:
    return f"{minor // 100:,}.{minor % 100:02d}"


# every way these amounts and the pay vocabulary could appear in a page, JSON or CSV: the pay
# figures, the money moved from the till, and the salary account's balance and close (G09 round 2)
FORBIDDEN_TOKENS = [
    *(str(amount) for amount in AMOUNTS), *(_shown(amount) for amount in AMOUNTS),
    "SYN Staff", "SYN-EMP", "Salary account", "SYN-SAL", "payroll_expense", "payroll_payable",
]  # fmt: skip
# The contracts' role table exactly as the forest records it (ui/forest.py ROLES, which is the
# code's bundle plus each role's separate grants; G09-06), and the same roles given the separate
# export grant, which only the doctor reviewer holds there. None of them holds a pay grant.
ROLES = {
    **{key: sorted(FOREST_ROLE[key].capabilities) for key in (
        "counter", "stock_coordinator", "finance_operator", "doctor_reviewer", "system_maintainer",
    )},
    **{f"{key}+export": sorted(FOREST_ROLE[key].capabilities | {"data.export"}) for key in (
        "counter", "stock_coordinator", "finance_operator", "system_maintainer",
    )},
}  # fmt: skip


@pytest.fixture
def world(supplier_world: SupplierWorld, frozen_clock: Any) -> tuple[SupplierWorld, PayWorld]:
    world = supplier_world
    pay_world = build_pay_world(frozen_clock.now())
    world.at = world.cash.at = day(11, 3)
    world.fund(2_000 + TILL_FUNDING)
    pay_world.fund(SALARY_FUNDING)
    original = accrue(pay_world, ACCRUAL)
    pay_salary(pay_world, original, PAID)
    for category, amount in ((world.cash.utilities, 50), (world.cash.cleaning, 30)):
        cash.post_expense(
            world.cash.ctx(),
            key=uuid.uuid4(),
            expense=cash.ExpenseInput(
                category_id=category.pk, payee="SYN Payee", amount=lcu(amount)
            ),
        )
    line = world.receive("10")
    draft = suppliers.start_invoice(
        world.authority(), supplier=world.supplier, reference="SYN-INV-1",
        invoice_date=day(11, 3).date(), stated_total=lcu(1_000),
    )  # fmt: skip
    suppliers.add_line(world.authority(), draft.pk, draft.version, amount=lcu(1_000),
                       receipt_line_id=line.pk, quantity="10")  # fmt: skip
    draft.refresh_from_db()
    world.post_invoice(draft)
    owed = SupplierInvoice.objects.get(pk=draft.pk).obligation
    assert isinstance(owed, Obligation)
    supplier_money.pay_supplier(
        world.ctx(), key=uuid.uuid4(), supplier_id=world.supplier.pk,
        cash_account_id=world.cash.till.pk, amount=lcu(400), allocations=[(owed.pk, lcu(400))],
    )  # fmt: skip
    # money moved to the salary account, a close of it, and an unclassified receipt into it
    cash.transfer_cash(
        world.cash.ctx(), key=uuid.uuid4(), source_id=world.cash.till.pk,
        target_id=pay_world.salary.pk, amount=lcu(TILL_FUNDING),
    )  # fmt: skip
    cash.record_cash_close(
        pay_world.cash.ctx(), key=uuid.uuid4(), cash_account_id=pay_world.salary.pk,
        cutoff_date=day(11, 3).date(), counted=lcu(SALARY_BALANCE),
        evidence="SYN salary count",
    )  # fmt: skip
    frozen_clock.current = day(11, 10)
    return world, pay_world


def all_addresses() -> list[str]:
    keys = [m for m in sorted(registry.REGISTRY)] or [k for k in registry.REGISTRY]
    pages = ["/overview/", "/overview/review/", "/overview/stock/", "/overview/purchasing/",
             "/overview/money/", "/history/export/"]  # fmt: skip
    addresses = list(pages)
    for key in keys:
        addresses += [
            f"/reports/{key}/",
            f"/reports/{key}/?format=json",
            f"/reports/{key}/?view=transactions",
            f"/reports/{key}/?view=transactions&format=json",
            f"/history/export/?metric={key}",
        ]
    return addresses


ATTACK_DAYS = ("2026-11-03", "2026-11-04", "2026-11-10")


def narrowed(world: tuple[SupplierWorld, PayWorld]) -> list[dict[str, str]]:
    """The narrowing queries an attacker would try (G09-06): one-day periods, and every filter
    with the ids of what they may and may not see (the salary account's id included)."""
    base, pay_world = world
    queries: list[dict[str, str]] = [{"from": d, "as_of": d} for d in ATTACK_DAYS]
    ids = {
        "account": [str(base.cash.till.pk), str(pay_world.salary.pk)],
        "supplier": [str(base.supplier.pk)],
        "category": [str(base.cash.utilities.pk), "none"],
    }
    for name, values in ids.items():
        for value in values:
            queries += [{name: value, "from": d, "as_of": d} for d in ATTACK_DAYS[:2]]
            queries.append({name: value})
    return queries


def attack(
    client: Client, world: tuple[SupplierWorld, PayWorld] | None = None
) -> list[tuple[str, int, str]]:
    registry.get("on-hand")  # loads the registry
    found = []

    def keep(label: str, response: Any) -> None:
        found.append(
            (
                label,
                response.status_code,
                without_identifiers(response.content.decode(errors="replace")),
            )
        )

    for address in all_addresses():
        keep(address, client.get(address))
    for key in registry.REGISTRY:
        keep(f"POST export {key}", client.post("/history/export/", {"metric": key}))
        keep(
            f"POST export {key} transactions",
            client.post("/history/export/", {"metric": key, "view": "transactions"}),
        )
    if world is None:
        return found
    for key, metric in registry.REGISTRY.items():
        for query in narrowed(world):
            wanted = {k: v for k, v in query.items() if k != "from" or metric.flow}
            if any(k not in {"as_of", "from"} | {p.name for p in metric.params} for k in wanted):
                continue  # a filter the metric does not take is refused before anything is read
            for view in ("summary", "transactions") if metric.transactions else ("summary",):
                params = {**wanted, "view": view}
                label = f"{key} {params}"
                keep(label, client.get(f"/reports/{key}/", params))
                keep(f"{label} accept-json", client.get(
                    f"/reports/{key}/", params, HTTP_ACCEPT="application/json"
                ))  # fmt: skip
                keep(f"POST export {label}", client.post(
                    "/history/export/", {"metric": key, **params}
                ))  # fmt: skip
    return found


@pytest.mark.parametrize("role", sorted(ROLES))
def test_no_role_without_the_pay_grants_ever_sees_a_pay_figure_or_a_salary_account(
    role: str,
    world: tuple[SupplierWorld, PayWorld],
    client_for: Callable[..., Client],
) -> None:
    client = client_for(*ROLES[role])
    leaks = []
    for address, status, body in attack(client, world):
        for token in FORBIDDEN_TOKENS:
            if token in body:
                leaks.append((role, address, status, token))
    assert not leaks, leaks[:10]


def test_a_maintainer_reaches_no_report_at_all(
    world: tuple[SupplierWorld, PayWorld], client_for: Callable[..., Client]
) -> None:
    for role in ("system_maintainer", "system_maintainer+export"):
        client = client_for(*ROLES[role])
        for address, status, body in attack(client):
            if address == "/history/export/" and role.endswith("+export"):
                # the export grant opens UI-63 itself, which lists no report to this person
                assert status == 200 and "No report is open to you for export." in body
                continue
            assert status == 403, (role, address, status)


def test_the_doctor_without_pay_sees_permitted_figures_and_no_all_expense_total(
    world: tuple[SupplierWorld, PayWorld], client_for: Callable[..., Client]
) -> None:
    client = client_for(*ROLES["doctor_reviewer"])
    body = client.get("/reports/operating-expense/", {"format": "json"}).json()
    figures = {f["key"]: f["value"] for f in body["figures"]}
    assert figures["permitted_total"] == "80"  # utilities 50 + cleaning 30: pay is not in it
    assert "Pay is not part of these figures" in body["permissions_scope"]["omitted"]
    cash_flow = client.get("/reports/cash-flow/", {"format": "json"}).json()
    names = [row["account"] for row in cash_flow["rows"]]
    assert not any("Salary" in name for name in names)
    # the salary account's close, and the money moved to it, do not show to this viewer
    variance = client.get(
        "/reports/cash-variance/", {"format": "json", "from": "2026-11-01"}
    ).json()
    assert all("Salary" not in row["account"] for row in variance["rows"])
    # the unauthorized payroll metric is not a zero: it does not exist for this viewer
    pay = client.get("/reports/payroll/", {"format": "json"})
    assert pay.status_code == 403
    assert "figures" not in pay.json() and "value" not in json.dumps(pay.json())


def test_a_pay_reader_sees_pay_only_in_its_own_metric_and_never_in_an_export(
    world: tuple[SupplierWorld, PayWorld], client_for: Callable[..., Client]
) -> None:
    client = client_for("payroll.read", "report.finance", "audit.read", "data.export")
    pay = client.get("/reports/payroll/", {"format": "json"}).json()
    assert {f["key"]: f["value"] for f in pay["figures"]} == {
        "approved": str(ACCRUAL), "paid": str(PAID), "outstanding": str(ACCRUAL - PAID)
    }  # fmt: skip
    # not in the other money figures
    for key in ("operating-expense", "cash-flow", "supplier-payable", "money-open-items"):
        text = without_identifiers(
            client.get(f"/reports/{key}/", {"format": "json"}).content.decode()
        )
        assert str(ACCRUAL) not in text and str(PAID) not in text, key
    # an export of pay is refused, and the refusal records the proposed grant name
    from clinic.identity.models import IdentityEvent

    refused = client.post("/history/export/", {"metric": "payroll"})
    assert refused.status_code == 403
    assert "never exported" in refused.content.decode()
    assert "payroll.export" not in refused.content.decode()  # the internal name stays in the log
    assert IdentityEvent.objects.filter(action="export.refused").count() == 1
    event = IdentityEvent.objects.get(action="export.refused")
    assert (
        event.detail["proposed_grant"] == "payroll.export" and event.detail["registered"] is False
    )
    from clinic.identity.capabilities import CAPABILITIES

    assert "payroll.export" not in CAPABILITIES


def test_a_viewer_without_the_pay_grant_gets_the_same_answer_for_pay_as_for_an_unknown_report(
    world: tuple[SupplierWorld, PayWorld], client_for: Callable[..., Client]
) -> None:
    client = client_for("report.finance", "audit.read", "data.export")
    for template in ("/reports/{}/?format=json", "/history/export/?metric={}"):
        pay = client.get(template.format("payroll"))
        nothing = client.get(template.format("no-such-metric"))
        assert pay.status_code == nothing.status_code == 403
        a, b = pay.content.decode(), nothing.content.decode()
        scrub = re.compile(
            r'"request_id": ?"[^"]*"|request_id[^<]*|value="[A-Za-z0-9]{32,}"'
            r"|reference [0-9a-f]{32}"
        )
        assert scrub.sub("", a) == scrub.sub("", b)


def test_nothing_is_reachable_without_signing_in(world: tuple[SupplierWorld, PayWorld]) -> None:
    anonymous = Client()
    registry.get("on-hand")
    for address in all_addresses():
        response = anonymous.get(address)
        if "format=json" in address:
            assert response.status_code == 401, address
        else:
            assert response.status_code == 302 and response["Location"].startswith("/login/"), (
                address
            )
    for key in registry.REGISTRY:
        assert anonymous.post("/history/export/", {"metric": key}).status_code in {302, 401}


def test_the_leak_scan_would_see_a_leak_if_there_were_one(
    world: tuple[SupplierWorld, PayWorld], client_for: Callable[..., Client]
) -> None:
    """The scan above is not vacuous: for a person who holds the pay grants the same tokens do
    appear (in the pay metric), so a missing token elsewhere means the figure is absent."""
    client = client_for("payroll.read", "cash.full", "report.finance", "audit.read", "data.export")
    found = {
        token
        for address, _status, body in attack(client)
        if address.startswith("/reports/payroll/")
        for token in FORBIDDEN_TOKENS
        if token in body
    }
    assert str(ACCRUAL) in found and str(PAID) in found
    # and a cash.full holder finds the money moved and the salary account's close
    lines = {
        token
        for address, _status, body in attack(client)
        if address.startswith(("/reports/cash-flow/", "/reports/cash-variance/"))
        for token in FORBIDDEN_TOKENS
        if token in body
    }
    assert str(TILL_FUNDING) in lines and str(SALARY_BALANCE) in lines
