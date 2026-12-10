"""Synthetic volume world for the money and overview read paths (query follow-up of S11 N1).

Everything is invented (``syn-*`` people, ``SYN`` names and references, the synthetic LCU/2
currency) and posted through the application's own services, one document at a time.

``build_volume_world`` makes the people and the fixed accounts; ``add_unit`` posts one "unit" of
every kind of record the money pages read (a new cash account, expense category and supplier each
time; receipts sales, unclassified, classified and reversed; expenses paid, open, partly paid from a
visible account, and reversed; on odd units the salary funding, an expense paid in part from the
salary-paying account (its due is withheld) and one paid at once from it (its payment document is
hidden, the expense document is not); transfers; closes awaiting review, reviewed, corrected and
replaced; a supplier delivery, invoice, payment (from the till on odd units, from the bank on even
ones; supplier money is never paid from a salary-paying account, which the service refuses) and
advance, with return-policy versions for the supplier; an approved pay accrual and its payment);
``add_bulk`` posts many plain receipts and expenses, the shape S11's seeder used. The query-count
test builds two and then four units (with 20 and 80 bulk documents) and expects the same number of
queries; the measurement script (``scripts/volume_measure.py``) builds the large world in the
development database once and times and fingerprints every money page, report and export per
persona.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from clinic.catalogue.models import Item
from clinic.finance import cash, supplier_money, suppliers
from clinic.finance.models import CashAccount, CashClose, CashReceipt, Expense, SupplierInvoice
from clinic.finance.supplier_testing import SUPPLIER_CONTROLS, SupplierWorld
from clinic.finance.supplier_testing import _control as supplier_control
from clinic.finance.testing import make_person
from clinic.identity.models import User
from clinic.identity.permissions import Authority
from clinic.operations.testing import context_for, lcu, random_tag
from clinic.people.testing import PayWorld, accrue, build_pay_world
from clinic.people.testing import pay as pay_staff

START = datetime(2026, 10, 2, 8, 0, tzinfo=UTC)  # the pay world's October period has started

# Who reads the pages: one who may see everything and three who may not see the salary account.
PERSONAS: dict[str, list[str]] = {
    "full": [
        "expense.post",
        "money.pay",
        "money.receive",
        "cash.close",
        "cash.full",
        "audit.read",
        "report.finance",
        "report.stock",
        "stock.read",
        "data.export",
        "payroll.read",
    ],
    "cashier": ["expense.post", "money.receive", "money.pay", "cash.close", "report.finance"],
    "finance": [
        "expense.post",
        "money.pay",
        "money.receive",
        "cash.close",
        "audit.read",
        "report.finance",
        "data.export",
    ],
    "doctor": ["report.finance", "report.stock", "stock.read", "audit.read", "supplier.read"],
    # reads pay without cash.full: the payroll report beside withheld money figures
    "payroll": ["report.finance", "payroll.read", "audit.read", "data.export"],
}


class Moment:
    """The clock the services read while the world is built (``clinic.shared.clock.now``)."""

    def __init__(self, at: datetime) -> None:
        self.current = at

    def now(self) -> datetime:
        return self.current

    def advance(self, **delta: float) -> datetime:
        self.current += timedelta(**delta)
        return self.current


@dataclass(slots=True)
class VolumeWorld:
    pay: PayWorld
    supply: SupplierWorld
    moment: Moment
    units: int = 0
    bulk: int = 0
    tag: str = field(default_factory=lambda: random_tag(6))

    @property
    def poster(self) -> User:
        return self.pay.cash.poster

    def ctx(self, user: User | None = None) -> Any:
        return context_for(user or self.poster, self.moment.now())

    def authority(self, user: User | None = None) -> Authority:
        return Authority(user or self.poster, mfa_verified=True, at=self.moment.now())


def build_volume_world(moment: Moment, tag: str = "") -> VolumeWorld:
    tag = tag or random_tag(6)
    at = moment.now()
    pay = build_pay_world(at, tag)
    world = pay.cash
    editor = make_person(f"syn-editor-{tag}", ["catalogue.read", "catalogue.edit"], at)
    from clinic.catalogue import services as catalogue

    item = catalogue.create_item(
        Authority(editor, mfa_verified=True, at=at),
        sku=f"SYN-VOL-{tag}",
        display_name=f"SYN Volume tablet {tag}",
        strength_text="10 mg",
        dosage_form="tablet",
        base_unit="tablet",
        quantum="1",
        pack_label="strip",
        units_per_pack="10",
        effective_from=date(2026, 1, 1),
    )
    clerk = make_person(f"syn-clerk-{tag}", _supplier_caps(), at)
    checker = make_person(f"syn-checker-{tag}", _supplier_caps(), at)
    keeper = make_person(
        f"syn-keeper-{tag}", ["stock.read", "supplier.read", "purchase.request", "audit.read"], at
    )
    receiver = make_person(f"syn-receiver-{tag}", ["receipt.create", "supplier.read"], at)
    verifier = make_person(f"syn-verifier-{tag}", ["receipt.verify", "supplier.read"], at)
    configure = Authority(world.poster, mfa_verified=True, at=at)
    controls = {c: supplier_control(configure, c) for c in SUPPLIER_CONTROLS}
    from clinic.inventory.models import Location
    from clinic.purchasing import orders

    buyer = Authority(keeper, mfa_verified=True, at=at)
    first = orders.create_supplier(buyer, name=f"SYN Volume Supplier {tag}")
    other = orders.create_supplier(buyer, name=f"SYN Volume Other {tag}")
    pharmacy = Location.objects.filter(kind="usable", is_active=True).first()
    if pharmacy is None:
        pharmacy = Location.objects.create(code=f"SYN-PH-{tag}", name="SYN Pharmacy", kind="usable")
    supply = SupplierWorld(
        world, clerk, checker, keeper, receiver, verifier, first, other, item, pharmacy,
        controls, at,
    )  # fmt: skip
    volume = VolumeWorld(pay, supply, moment, tag=tag)
    # Enough cash in the till and the bank for everything the units and the bulk pay out.
    for account in (world.till, world.bank):
        cash.receive_cash(
            volume.ctx(), key=uuid.uuid4(), cash_account_id=account.pk, amount=lcu(900_000_000),
            reference_source="bill_book", reference=f"SYN-VOL-FLOAT-{tag}-{account.kind}",
        )  # fmt: skip
    return volume


def _supplier_caps() -> list[str]:
    return [
        "supplier.read",
        "invoice.post",
        "credit.post",
        "money.pay",
        "money.receive",
        "report.finance",
        "audit.read",
        "data.export",
        "cash.full",
    ]


def add_unit(volume: VolumeWorld) -> None:
    """One day of every kind of money record (see the module docstring)."""
    from clinic.operations.reversal import reverse_document
    from clinic.purchasing import orders

    volume.units += 1
    n = volume.units
    tag = f"{volume.tag}-{n}"
    moment = volume.moment
    pay, world, supply = volume.pay, volume.pay.cash, volume.supply
    till, bank, salary = world.till, world.bank, pay.salary
    moment.advance(days=1)
    supply.at = world.at = pay.at = moment.now()
    ctx = volume.ctx
    poster = volume.authority()
    side = cash.open_cash_account(
        poster, code=f"SYN-VOL-SIDE-{tag}", name=f"SYN Side {tag}", kind="bank"
    )
    category = cash.add_expense_category(
        poster,
        code=f"SYN-VOL-CAT-{tag}",
        name=f"SYN Category {tag}",
        expense_account=world.utilities.expense_account,
    )

    def receive(account: CashAccount, minor: int, source: str = "bill_book") -> Any:
        return cash.receive_cash(
            ctx(), key=uuid.uuid4(), cash_account_id=account.pk, amount=lcu(minor),
            reference_source=source if source else "",
            reference=f"SYN-VOL-{random_tag(10)}" if source else "",
        )  # fmt: skip

    def expense(cat: Any, minor: int, pay_from: CashAccount | None = None) -> Expense:
        outcome = cash.post_expense(
            ctx(), key=uuid.uuid4(), pay_from=pay_from.pk if pay_from else None,
            expense=cash.ExpenseInput(cat.pk, f"SYN Payee {n % 7}", lcu(minor)),
        )  # fmt: skip
        return Expense.objects.get(document_id=outcome.document_id)

    def pay_part(row: Expense, account: CashAccount, minor: int) -> None:
        cash.pay_expense(
            ctx(), key=uuid.uuid4(), expense_id=row.pk, cash_account_id=account.pk,
            amount=lcu(minor),
        )  # fmt: skip

    # receipts
    receive(side, 5_000_000 + n)
    receive(till, 70_001 + n)
    receive(till, 3_301 + n, source="")
    kept = receive(bank, 4_403 + n, source="")
    later = receive(till, 2_207 + n, source="")
    undone = receive(till, 1_109 + n, source="")
    receipt = CashReceipt.objects.get(document_id=later.document_id)
    cash.classify_receipt(
        ctx(), key=uuid.uuid4(), receipt_id=receipt.pk, reference_source="bill_book",
        reference=f"SYN-VOL-CL-{random_tag(10)}", reason="SYN bill found",
    )  # fmt: skip
    if kept.document_id is None or undone.document_id is None:
        raise RuntimeError("a receipt was not posted")
    reverse_document(
        ctx(), key=uuid.uuid4(), document_id=undone.document_id, reason="SYN entered twice"
    )
    if n % 2:  # the till funds the salary account (a hidden line on the till)
        cash.transfer_cash(
            ctx(), key=uuid.uuid4(), source_id=till.pk, target_id=salary.pk,
            amount=lcu(500_000 + n),
        )  # fmt: skip
    # expenses
    expense(world.utilities, 1_201 + n, pay_from=till)
    expense(category, 2_302 + n)
    part_bank = expense(category, 9_000 + n)
    pay_part(part_bank, bank, 4_000 + n)
    part_side = expense(world.cleaning, 8_000 + n)
    pay_part(part_side, side, 1_000 + n)
    if n % 2:
        part_salary = expense(category, 7_000 + n)
        pay_part(part_salary, salary, 3_000 + n)  # a hidden payer: its due is withheld
        # paid at once from the salary account: the payment is a second, linked document, which
        # is hidden; the expense document itself is not (no hidden rule names it), so operating
        # expense never withholds a category on today's services
        expense(category, 6_000 + n, pay_from=salary)
    wrong = expense(world.cleaning, 999 + n)
    reverse_document(ctx(), key=uuid.uuid4(), document_id=wrong.document_id, reason="SYN wrong")
    # transfers: bank to till, till to the side bank (reversed on even units)
    cash.transfer_cash(
        ctx(), key=uuid.uuid4(), source_id=bank.pk, target_id=till.pk, amount=lcu(50_000 + n)
    )
    moved = cash.transfer_cash(
        ctx(), key=uuid.uuid4(), source_id=till.pk, target_id=side.pk, amount=lcu(10_000 + n)
    )
    if moved.document_id is None:
        raise RuntimeError("the transfer was not posted")
    if n % 2 == 0:
        reverse_document(
            ctx(), key=uuid.uuid4(), document_id=moved.document_id, reason="SYN wrong account"
        )
    # supplier: a new supplier with an invoice, a payment (from the till on odd units, which the
    # salary account funds) and an advance; supplier money never moves a salary account
    keeper = Authority(supply.keeper, mfa_verified=True, at=moment.now())
    supplier = orders.create_supplier(keeper, name=f"SYN Volume Supplier {tag}")
    supply.supplier = supplier
    line = supply.receive("10", reference=f"SYN-DN-{tag}", delivery_date=moment.now().date())
    draft = suppliers.start_invoice(
        supply.authority(), supplier=supplier, reference=f"SYN-INV-{tag}",
        invoice_date=moment.now().date(), stated_total=lcu(60_000 + n),
    )  # fmt: skip
    suppliers.add_line(
        supply.authority(), draft.pk, draft.version, amount=lcu(60_000 + n),
        receipt_line_id=line.pk, quantity="10",
    )  # fmt: skip
    supply.post_invoice(draft)
    # return-policy versions: a confirmed 90 days (none on every fourth unit, so some stock has
    # an unknown policy), on even units a second version of the same date with 60 days (the
    # higher version wins), on every third unit an "unknown" version effective after the
    # delivery (not in force for it)
    if n % 4 != 3:
        orders.record_return_policy(
            poster, supplier, status="confirmed", effective_from=date(2026, 1, 1),
            duration_days=90, evidence=f"SYN-POLICY-{tag}",
        )  # fmt: skip
        if n % 2 == 0:
            orders.record_return_policy(
                poster, supplier, status="confirmed", effective_from=date(2026, 1, 1),
                duration_days=60, evidence=f"SYN-POLICY-B-{tag}",
            )  # fmt: skip
    if n % 3 == 0:
        orders.record_return_policy(
            poster, supplier, status="unknown",
            effective_from=moment.now().date() + timedelta(days=1),
        )  # fmt: skip
    obligation = SupplierInvoice.objects.get(pk=draft.pk).obligation
    if obligation is None:
        raise RuntimeError("the invoice has no obligation")
    supplier_money.pay_supplier(
        supply.ctx(), key=uuid.uuid4(), supplier_id=supplier.pk,
        cash_account_id=(till if n % 2 else bank).pk, amount=lcu(20_000 + n),
        allocations=[(obligation.pk, lcu(20_000 + n))],
    )  # fmt: skip
    supplier_money.pay_supplier(
        supply.ctx(), key=uuid.uuid4(), supplier_id=supplier.pk, cash_account_id=bank.pk,
        amount=lcu(3_000 + n), advance=True,
    )  # fmt: skip
    # pay: a new staff record's approved accrual, paid in part from the salary account
    from clinic.people import staff

    maker = Authority(pay.maker, mfa_verified=True, at=moment.now())
    employee = staff.create_employee(
        maker, staff_code=f"SYN-EMP-V-{tag}", label=f"SYN Staff V {tag}"
    )
    period = staff.add_period(
        maker, employee_id=employee.pk, start=date(2026, 10, 1), end=date(2026, 10, 31)
    )
    original = accrue(pay, 40_000 + n, source=f"SYN-PAYSHEET-{tag}", period=period)
    pay_staff(pay, original, 30_000 + n)
    # closes: on odd units the till's close is reviewed and partly corrected, on even units it is
    # left awaiting review; each unit's close replaces the one before; the side bank's close is
    # reviewed with nothing left; the bank's waits for review (and is replaced the next day)
    moment.advance(hours=6)
    supply.at = world.at = pay.at = moment.now()
    today = moment.now().date()
    till_close = _close(volume, till, today, -(70 + n))
    reviewer = context_for(world.reviewer, moment.now())
    if n % 2:
        cash.review_cash_close(reviewer, key=uuid.uuid4(), close_id=till_close.pk, note="SYN ok")
        cash.correct_cash(
            reviewer, key=uuid.uuid4(), close_id=till_close.pk, amount=lcu(30 + n),
            reason="SYN slip found", source="SYN-SLIP",
            expected_remaining=till_close.variance_minor,
        )  # fmt: skip
    side_close = _close(volume, side, today, 0)
    cash.review_cash_close(reviewer, key=uuid.uuid4(), close_id=side_close.pk, note="SYN ok")
    _close(volume, bank, today, 11 + n)
    moment.advance(hours=12)


def _close(volume: VolumeWorld, account: CashAccount, cutoff: date, off: int) -> CashClose:
    recorded = cash.recorded_balance(account)
    outcome = cash.record_cash_close(
        volume.ctx(), key=uuid.uuid4(), cash_account_id=account.pk, cutoff_date=cutoff,
        counted=lcu(recorded + off), evidence="SYN count sheet",
    )  # fmt: skip
    return CashClose.objects.get(document_id=outcome.document_id)


def add_bulk(volume: VolumeWorld, documents: int, *, per_day: int = 2000) -> None:
    """``documents`` plain postings, half receipts and half expenses, S11's shape: receipts with
    a bill reference into the till (one in 25 unclassified), expenses paid from the till (one in
    ten left open, one in 50 paid in part from the bank)."""
    world = volume.pay.cash
    till, bank = world.till, world.bank
    categories = [world.utilities, world.cleaning]
    for _ in range(documents):
        volume.bulk += 1
        k = volume.bulk
        if k % per_day == 0:
            volume.moment.advance(days=1)
        else:
            volume.moment.advance(seconds=5)
        ctx = volume.ctx()
        if k % 2:
            plain = k % 25 == 1
            cash.receive_cash(
                ctx, key=uuid.uuid4(), cash_account_id=till.pk, amount=lcu(1_000 + k % 9_000),
                reference_source="" if plain else "bill_book",
                reference="" if plain else f"SYN-BULK-{volume.tag}-{k:07d}",
            )  # fmt: skip
            continue
        open_one = k % 20 == 0
        outcome = cash.post_expense(
            ctx, key=uuid.uuid4(), pay_from=None if open_one or k % 100 == 2 else till.pk,
            expense=cash.ExpenseInput(
                categories[k % 2 and 1].pk, f"SYN Bulk payee {k % 40}", lcu(500 + k % 6_000)
            ),
        )  # fmt: skip
        if k % 100 == 2:
            row = Expense.objects.get(document_id=outcome.document_id)
            cash.pay_expense(
                ctx, key=uuid.uuid4(), expense_id=row.pk, cash_account_id=bank.pk,
                amount=lcu(100),
            )  # fmt: skip


# --- measuring (development database only) -----------------------------------------------------

UUID_RE = re.compile(
    r"[0-9a-fA-F]{8}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{12}"
)
STAMP_RE = re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(\.\d+)?([+-]\d{2}:?\d{2}|Z)?")
CSRF_RE = re.compile(r'(name="csrfmiddlewaretoken" value=")[^"]*(")')
NONCE_RE = re.compile(r'nonce="[^"]*"')
VIEWER_RE = re.compile(r"(syn-measure-[a-z]+)-[a-z]{6}|(SYN Measure [A-Z][a-z]+) [A-Z][a-z]{5}")


def normalise(text: str) -> str:
    """A response body without what changes from one request to the next: CSRF tokens, nonces,
    fresh idempotency keys and other identifiers, time stamps (the moment a report was
    generated) and the measuring viewer's random name tag. Dates and every figure stay."""
    text = CSRF_RE.sub(r"\1\2", text)
    text = NONCE_RE.sub('nonce=""', text)
    text = STAMP_RE.sub("<stamp>", text)
    text = VIEWER_RE.sub(lambda m: m.group(1) or m.group(2), text)
    return UUID_RE.sub("<id>", text)


def money_metrics() -> list[Any]:
    from clinic.reporting import registry

    registry.get("money-open-items")  # loads the registry
    return [m for m in registry.REGISTRY.values() if m.group == "money"]


def busiest_account() -> str:
    """The cash account with the most closes (the front till of the volume world)."""
    from django.db.models import Count

    row = (
        CashClose.objects.values("cash_account_id")
        .annotate(n=Count("id"))
        .order_by("-n", "cash_account_id")
        .first()
    )
    return str(row["cash_account_id"]) if row else ""


def last_posting_day() -> str:
    """The latest posting date in the journal (the bulk documents' day), or "" when none."""
    from clinic.finance.models import Journal

    day = Journal.objects.order_by("-posting_date").values_list("posting_date", flat=True).first()
    return day.isoformat() if day else ""


# Exports of a whole transactions list beyond ``exports.ROW_CAP`` rows are refused (422); the
# lists that exceed it at volume are also exported for one day, which stays under it.
DAY_EXPORTS = ("cash-flow", "operating-expense")


def page_list(
    persona: str, busiest: str = "", day: str = ""
) -> list[tuple[str, str, dict[str, str]]]:
    """(method, path, data) for every page, JSON report and export this measurement covers.

    Not covered: the close detail page (``/money/cash-close/?close=<id>``), whose
    ``cash.carried_makers`` asks one query per earlier open close; it is shared with the posting
    path and stays as it is (query follow-up R3)."""
    wide = {"start": "2026-10-01"}
    pages: list[tuple[str, str, dict[str, str]]] = [
        ("GET", "/money/", {}),
        ("GET", "/money/", wide),
        ("GET", "/money/expense/", {}),
        ("GET", "/money/receipt/", {}),
        ("GET", "/money/cash-close/", {}),
        ("GET", "/money/cash-close/", {"account": busiest, **wide}),
        ("GET", "/money/reconciliation/", {}),
        ("GET", "/money/transfer/", {}),
        ("GET", "/overview/", {}),
        ("GET", "/overview/money/", {}),
    ]
    for metric in money_metrics():
        base = f"/reports/{metric.key}/"
        pages.append(("GET", base, {}))
        pages.append(("JSON", base, {}))
        if metric.flow:
            pages.append(("GET", base, {"from": "2026-10-01"}))
        if metric.transactions:
            pages.append(("GET", base, {"view": "transactions"}))
            extra = {"from": "2026-10-01"} if metric.flow else {}
            pages.append(("JSON", base, {"view": "transactions", **extra}))
        if metric.exportable and "data.export" in PERSONAS[persona]:
            pages.append(("EXPORT", "/history/export/", {"metric": metric.key}))
            if metric.transactions:
                pages.append(
                    ("EXPORT", "/history/export/", {"metric": metric.key, "view": "transactions"})
                )
            if day and metric.key in DAY_EXPORTS:
                one_day = {"from": day, "as_of": day}
                pages.append(
                    (
                        "EXPORT",
                        "/history/export/",
                        {"metric": metric.key, "view": "transactions", **one_day},
                    )
                )
    return pages


def _request(client: Any, method: str, path: str, data: dict[str, str]) -> Any:
    if method == "JSON":
        return client.get(path, data, HTTP_ACCEPT="application/json")
    if method == "EXPORT":
        return client.post(path, data)
    return client.get(path, data)


def measure(
    out: Path,
    *,
    repeats: int,
    label: str,
    say: Callable[[str], None],
    personas: tuple[str, ...] = (),
    only_day: bool = False,
) -> list[dict[str, Any]]:
    """Every page per persona: status, queries, median time and the normalised body's digest;
    the bodies go to ``out/<label>/`` so two runs can be compared file by file. ``personas``
    limits the run to those personas; ``only_day`` to the one-day exports."""
    from django.db import connection

    from clinic.identity.testing import enrol, sign_in_client
    from clinic.operations.models import PostedDocument
    from clinic.shared import clock

    last = PostedDocument.objects.order_by("-posted_at").values_list("posted_at", flat=True)
    latest = last.first() or START
    moment = Moment(datetime.combine(latest.date() + timedelta(days=1), datetime.min.time(), UTC))
    moment.advance(hours=9)
    clock.now = moment.now
    bodies = out / label
    bodies.mkdir(parents=True, exist_ok=True)
    rows = []
    busiest = busiest_account()
    day = last_posting_day()
    counted = [0]

    def count(execute: Any, sql: Any, params: Any, many: Any, context: Any) -> Any:
        counted[0] += 1  # every statement, however many (the debug log stops at 9000)
        return execute(sql, params, many, context)

    for persona, capabilities in PERSONAS.items():
        if personas and persona not in personas:
            continue
        user = make_person(f"syn-measure-{persona}-{random_tag(6)}", capabilities, moment.now())
        secret = "SYN-" + random_tag(16)
        user.set_password(secret)
        user.must_change_password = False
        user.save()
        enrol(user, moment.now())
        client = sign_in_client(user, secret, moment)  # type: ignore[arg-type]
        for method, path, data in page_list(persona, busiest, day):
            if only_day and "as_of" not in data:
                continue
            _request(client, method, path, data)  # warm-up
            times, counts, body, status = [], [], "", 0
            for _ in range(repeats):
                counted[0] = 0
                with connection.execute_wrapper(count):
                    started = time.perf_counter()
                    response = _request(client, method, path, data)
                    times.append(time.perf_counter() - started)
                counts.append(counted[0])
                status = response.status_code
                body = normalise(response.content.decode())
            name = re.sub(
                r"[^a-z0-9]+", "_", f"{persona} {method} {path} {sorted(data.items())}".lower()
            )
            (bodies / f"{name.strip('_')}.txt").write_text(body, encoding="utf-8", newline="")
            times.sort()
            rows.append(
                {
                    "persona": persona,
                    "method": method,
                    "path": path,
                    "data": data,
                    "status": status,
                    "queries": counts[-1],
                    "queries_min": min(counts),
                    "median_ms": round(times[len(times) // 2] * 1000),
                    "max_ms": round(times[-1] * 1000),
                    "digest": hashlib.sha256(body.encode()).hexdigest(),
                }
            )
            say(f"{persona:8} {method:6} {path} {data} {rows[-1]['queries']} q "
                f"{rows[-1]['median_ms']} ms")  # fmt: skip
    (out / f"{label}.json").write_text(json.dumps(rows, indent=1), encoding="utf-8", newline="")
    return rows


def census() -> dict[str, int]:
    from clinic.finance.models import Allocation, JournalLine, Payment
    from clinic.operations.models import PostedDocument
    from clinic.purchasing.models import Supplier

    return {
        "documents": PostedDocument.objects.count(),
        "journal_lines": JournalLine.objects.count(),
        "expenses": Expense.objects.count(),
        "receipts": CashReceipt.objects.count(),
        "allocations": Allocation.objects.count(),
        "payments": Payment.objects.count(),
        "cash_accounts": CashAccount.objects.count(),
        "closes": CashClose.objects.count(),
        "suppliers": Supplier.objects.count(),
        "items": Item.objects.count(),
    }
