"""Synthetic S10 test world: a preparer and two reviewers, synthetic medicines, suppliers, cash
accounts and staff records, and helpers that stage, validate, submit, approve and post the way
the screens do.

Every person, medicine, supplier, account and file here is invented (``syn-*`` usernames, ``SYN``
names and codes, the synthetic LCU/2 currency). No real register content is used: the sample
files are written here, row by row, and their columns are made up. Expected values in tests are
written out by hand; nothing here computes what an import should post.
"""

from __future__ import annotations

import csv
import io
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

import pytest
from django.db.models import Sum

from clinic.catalogue import services as catalogue
from clinic.catalogue.models import Item
from clinic.finance import cash, ledger
from clinic.finance.models import Account, CashAccount, JournalLine
from clinic.identity import services as identity
from clinic.identity.models import User
from clinic.identity.permissions import Authority
from clinic.imports import openings, staging
from clinic.imports.models import ColumnMapping, StagedBatch
from clinic.inventory import services as inventory
from clinic.inventory.models import Location
from clinic.operations.kernel import CommandContext, Outcome
from clinic.operations.testing import context_for, random_tag
from clinic.people import staff
from clinic.people.models import Employee
from clinic.purchasing import orders
from clinic.purchasing.models import Supplier

PREPARER_CAPABILITIES = [
    "clinic.configure",
    "catalogue.read",
    "supplier.read",
    "invoice.post",
    "money.pay",
    "credit.post",
    "payroll.read",
    "payroll.write",
    "cash.full",
    "cash.close",
]
REVIEWER_CAPABILITIES = [
    "clinic.configure",
    "catalogue.read",
    "catalogue.edit",
    "stock.read",
    "stock.adjust",
    "stock.reverse",
    "count.capture",
    "supplier.read",
    "invoice.post",
    "money.pay",
    "credit.post",
    "cash.close",
    "cash.full",
    "payroll.read",
    "payroll.approve",
    "audit.read",
    "report.finance",
]
# The S01-S08 set-up capabilities (items, suppliers, accounts, staff records).
SETUP_CAPABILITIES = [
    "catalogue.read",
    "catalogue.edit",
    "clinic.configure",
    "purchase.request",
    "payroll.read",
    "payroll.write",
]
CUTOFF = date(2026, 11, 2)

STOCK_COLUMNS = {
    "source_id": "Ref",
    "item_sku": "Code",
    "item_name": "Medicine",
    "lot": "Lot",
    "expiry": "Expiry",
    "location": "Place",
    "quantity": "Qty",
    "unit": "Unit",
    "unit_cost": "Cost",
    "counted_by": "Counted by",
}
NAME_STOCK_COLUMNS = {k: v for k, v in STOCK_COLUMNS.items() if k != "item_sku"} | {
    "strength": "Strength",
}
SUPPLIER_COLUMNS = {
    "source_id": "Ref",
    "supplier": "Supplier",
    "kind": "Kind",
    "basis": "Basis",
    "amount": "Amount",
    "reference": "Invoice",
    "due_date": "Due",
    "evidence": "Statement",
}
CASH_COLUMNS = {
    "source_id": "Ref",
    "account": "Account",
    "amount": "Amount",
    "evidence": "Counted",
}
PAY_COLUMNS = {
    "source_id": "Ref",
    "staff_code": "Staff",
    "basis": "Basis",
    "amount": "Amount",
    "reference": "Item",
    "evidence": "Signed sheet",
}
HISTORY_COLUMNS = {"source_id": "Ref", "item": "Medicine", "entry_date": "Date", "entry": "Entry"}
COLUMNS = {
    "stock": STOCK_COLUMNS,
    "supplier": SUPPLIER_COLUMNS,
    "cash": CASH_COLUMNS,
    "pay": PAY_COLUMNS,
    "history": HISTORY_COLUMNS,
}


def make_person(username: str, capabilities: list[str], at: datetime) -> User:
    user, _ = identity.console_bootstrap(
        username,
        "SYN " + username.removeprefix("syn-").replace("-", " ").title(),
        capabilities,
        reason="synthetic S10 test",
        at=at,
    )
    return user


def csv_bytes(rows: Sequence[Mapping[str, str]], headers: Sequence[str] | None = None) -> bytes:
    """A UTF-8 CSV file from synthetic rows (the header is the first row's keys)."""
    out = io.StringIO()
    names = list(headers or (rows[0].keys() if rows else []))
    writer = csv.DictWriter(out, fieldnames=names, lineterminator="\n")
    writer.writeheader()
    for row in rows:
        writer.writerow(dict(row))
    return out.getvalue().encode("utf-8")


@dataclass(slots=True)
class ImportWorld:
    at: datetime
    setup: User
    preparer: User
    reviewer: User
    second_reviewer: User
    tablets: Item
    amoxil_250: Item
    amoxil_500: Item
    pharmacy: Location
    hold: Location
    supplier_a: Supplier
    supplier_b: Supplier
    till: CashAccount
    salary: CashAccount
    employee: Employee
    other_employee: Employee
    accounts: dict[str, Account] = field(default_factory=dict)
    mappings: dict[str, ColumnMapping] = field(default_factory=dict)

    def authority(self, user: User | None = None, at: datetime | None = None) -> Authority:
        return Authority(user or self.preparer, mfa_verified=True, at=at or self.at)

    def ctx(self, user: User | None = None, at: datetime | None = None) -> CommandContext:
        return context_for(user or self.reviewer, at or self.at)

    def mapping(
        self, target: str, columns: Mapping[str, str] | None = None, code: str = ""
    ) -> ColumnMapping:
        """The source's mapping (one per target, made on first use), or a new version."""
        if columns is None and target in self.mappings:
            return self.mappings[target]
        made = staging.create_mapping(
            self.authority(),
            source_code=code or f"SYN-{target.upper()}-SHEET",
            target=target,
            columns=columns or COLUMNS[target],
            date_format="YYYY-MM-DD",
            source_form=f"SYN {target} sheet (synthetic sample, REPORTED form unknown)",
        )
        if columns is None:
            self.mappings[target] = made
        return made

    def stage(
        self,
        target: str,
        rows: Sequence[Mapping[str, str]],
        *,
        name: str = "",
        cutoff: date = CUTOFF,
        chosen: ColumnMapping | None = None,
        user: User | None = None,
    ) -> StagedBatch:
        return staging.stage(
            self.authority(user),
            mapping_id=(chosen or self.mapping(target)).pk,
            content=csv_bytes(rows),
            name=name or f"SYN-{target}-{random_tag(6)}.csv",
            cutoff_date=cutoff,
        )

    def validate(self, batch: StagedBatch, user: User | None = None) -> dict[str, int]:
        batch.refresh_from_db()
        return staging.validate(self.authority(user), batch.pk, batch.version)

    def submit(self, batch: StagedBatch) -> StagedBatch:
        batch.refresh_from_db()
        return staging.submit(self.authority(), batch.pk, batch.version)

    def approve(
        self,
        batch: StagedBatch,
        control: Mapping[str, Any],
        *,
        user: User | None = None,
        key: uuid.UUID | None = None,
    ) -> Outcome:
        batch.refresh_from_db()
        return openings.approve(
            self.ctx(user),
            key=key or uuid.uuid4(),
            batch_id=batch.pk,
            version=batch.version,
            control=control,
        )

    def post(
        self, batch: StagedBatch, *, user: User | None = None, key: uuid.UUID | None = None
    ) -> Outcome:
        batch.refresh_from_db()
        return openings.post(
            self.ctx(user), key=key or uuid.uuid4(), batch_id=batch.pk, version=batch.version
        )

    def run(
        self,
        target: str,
        rows: Sequence[Mapping[str, str]],
        control: Mapping[str, Any],
        **options: Any,
    ) -> StagedBatch:
        """Stage, validate, submit, approve and post, as preparer then reviewer."""
        batch = self.stage(target, rows, **options)
        self.validate(batch)
        self.submit(batch)
        self.approve(batch, control)
        self.post(batch)
        batch.refresh_from_db()
        return batch


def stock_row(
    ref: str,
    qty: str,
    *,
    code: str = "",
    lot: str = "SYN-LOT-1",
    expiry: str = "2027-06-30",
    place: str = "SYN-PH",
    unit: str = "tablet",
    cost: str = "",
    name: str = "",
    counted: str = "SYN Counter",
) -> dict[str, str]:
    return {
        "Ref": ref,
        "Code": code,
        "Medicine": name,
        "Lot": lot,
        "Expiry": expiry,
        "Place": place,
        "Qty": qty,
        "Unit": unit,
        "Cost": cost,
        "Counted by": counted,
    }


def supplier_row(
    ref: str,
    supplier: str,
    amount: str,
    *,
    kind: str = "payable",
    basis: str = "aggregate",
    invoice: str = "",
    due: str = "",
    statement: str = "SYN statement 2026-11-02",
) -> dict[str, str]:
    return {
        "Ref": ref,
        "Supplier": supplier,
        "Kind": kind,
        "Basis": basis,
        "Amount": amount,
        "Invoice": invoice,
        "Due": due,
        "Statement": statement,
    }


def cash_row(ref: str, account: str, amount: str) -> dict[str, str]:
    return {"Ref": ref, "Account": account, "Amount": amount, "Counted": "SYN counted by two"}


def pay_row(
    ref: str, code: str, amount: str, *, basis: str = "aggregate", item: str = ""
) -> dict[str, str]:
    return {
        "Ref": ref,
        "Staff": code,
        "Basis": basis,
        "Amount": amount,
        "Item": item,
        "Signed sheet": "SYN pay sheet signed",
    }


def balance(category: str, *, restricted: bool | None = None, **filters: Any) -> int:
    """Debits less credits on accounts of ``category``, read straight from journal lines (an
    independent oracle, not the services' figures)."""
    lines = JournalLine.objects.filter(account__category=category, **filters)
    if restricted is not None:
        lines = lines.filter(account__restricted=restricted)
    totals = lines.aggregate(d=Sum("debit_minor"), c=Sum("credit_minor"))
    return int(totals["d"] or 0) - int(totals["c"] or 0)


def _account(authority: Authority, category: str, *, restricted: bool = False) -> Account:
    existing = Account.objects.filter(
        category=category, is_active=True, restricted=restricted
    ).first()
    return existing or ledger.create_account(
        authority,
        code=f"SYN-{category}{'-R' if restricted else ''}"[:32],
        name=f"SYN {category}",
        category=category,
        restricted=restricted,
    )


def build_import_world(at: datetime) -> ImportWorld:
    tag = random_tag(6)
    setup = make_person(f"syn-setup-{tag}", SETUP_CAPABILITIES, at)
    preparer = make_person(f"syn-preparer-{tag}", PREPARER_CAPABILITIES, at)
    reviewer = make_person(f"syn-reviewer-{tag}", REVIEWER_CAPABILITIES, at)
    second = make_person(f"syn-second-{tag}", REVIEWER_CAPABILITIES, at)
    authority = Authority(setup, mfa_verified=True, at=at)

    def item(sku: str, name: str, strength: str, *, pack: bool = False) -> Item:
        return catalogue.create_item(
            authority,
            sku=sku,
            display_name=name,
            strength_text=strength,
            dosage_form="tablet",
            base_unit="tablet",
            quantum="1",
            pack_label="strip" if pack else "",
            units_per_pack="10" if pack else "",
            effective_from=date(2026, 1, 1),
        )

    tablets = item(f"SYN-PCM-{tag}", f"SYN Paracetamol {tag}", "500 mg", pack=True)
    amoxil_250 = item(f"SYN-AMX250-{tag}", f"SYN Amoxa {tag}", "250 mg")
    amoxil_500 = item(f"SYN-AMX500-{tag}", f"SYN Amoxa {tag}", "500 mg")
    pharmacy = inventory.pharmacy_location() or inventory.configure_pharmacy_location(
        authority, code="SYN-PH", name="SYN Pharmacy"
    )
    accounts = {
        category: _account(authority, category)
        for category in ("opening_control", "supplier_payable", "supplier_advance")
    }
    for category in ("payroll_expense", "payroll_payable"):
        accounts[category] = _account(authority, category, restricted=True)
    accounts["opening_control_restricted"] = openings.configure_restricted_control(authority)
    till = cash.open_cash_account(authority, code=f"SYN-TILL-{tag}", name="SYN Till", kind="till")
    salary = cash.open_cash_account(
        authority, code=f"SYN-SAL-{tag}", name="SYN Salary bank", kind="bank", pays_salaries=True
    )
    employee = staff.create_employee(authority, staff_code=f"SYN-EMP-A-{tag}", label="SYN Staff A")
    other = staff.create_employee(authority, staff_code=f"SYN-EMP-B-{tag}", label="SYN Staff B")
    supplier_a = orders.create_supplier(authority, name=f"SYN Supplier A {tag}")
    supplier_b = orders.create_supplier(authority, name=f"SYN Supplier B {tag}")
    return ImportWorld(
        at=at,
        setup=setup,
        preparer=preparer,
        reviewer=reviewer,
        second_reviewer=second,
        tablets=tablets,
        amoxil_250=amoxil_250,
        amoxil_500=amoxil_500,
        pharmacy=pharmacy,
        hold=inventory.hold_location(),
        supplier_a=supplier_a,
        supplier_b=supplier_b,
        till=till,
        salary=salary,
        employee=employee,
        other_employee=other,
        accounts=accounts,
    )


@pytest.fixture
def import_world(frozen_clock: Any) -> ImportWorld:
    return build_import_world(frozen_clock.now())


__all__ = ["ImportWorld", "build_import_world", "csv_bytes", "import_world"]
