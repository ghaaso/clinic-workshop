"""S10 supplier, cash and pay openings: S06 opening documents for suppliers (aggregate or
detailed, never both), opening cash per account, already-accrued unpaid pay as an opening
obligation with no current-period expense (T11), and T08 control-account reconciliation with
the opening control disclosed, never a plug.

All data is synthetic (``SYN`` labels, LCU/2 minor units); expected amounts are written out.
"""

from __future__ import annotations

import uuid
from datetime import date

import pytest
from django.db.models import Sum

from clinic.finance.models import JournalLine, Obligation, SupplierOpening
from clinic.imports import staging
from clinic.imports.models import (
    CashOpening,
    PayOpening,
    SourceFile,
    SourceIdentity,
    StagedRow,
)
from clinic.imports.testing import (
    CUTOFF,
    ImportWorld,
    balance,
    cash_row,
    make_person,
    pay_row,
    supplier_row,
)
from clinic.operations.models import PostedDocument
from clinic.operations.testing import lcu
from clinic.people import accruals, payments, staff
from clinic.shared.errors import ClinicError, ErrorCode

pytestmark = pytest.mark.django_db

# Every document type that may put a line on an opening control account (T08 disclosure).
OPENING_TYPES = {
    "finance.supplier_opening",
    "imports.cash_opening",
    "imports.cash_opening.salary",
    "imports.pay_opening",
}


def opening_control_disclosed() -> dict[str, int]:
    """Every line on an opening control account comes from an opening document (never a plug):
    the net of each opening type, read straight from journal lines."""
    lines = JournalLine.objects.filter(account__category="opening_control")
    types = set(lines.values_list("journal__document__doc_type", flat=True))
    assert types <= OPENING_TYPES, types - OPENING_TYPES
    return {
        kind: int(t["d"] or 0) - int(t["c"] or 0)
        for kind in sorted(types)
        for t in [
            lines.filter(journal__document__doc_type=kind).aggregate(
                d=Sum("debit_minor"), c=Sum("credit_minor")
            )
        ]
    }


def state_of(batch: object, number: int) -> StagedRow:
    return StagedRow.objects.get(batch_id=batch.pk, row_number=number)  # type: ignore[attr-defined]


# --- suppliers --------------------------------------------------------------------------------


def test_supplier_openings_post_through_s06(import_world: ImportWorld) -> None:
    w = import_world
    rows = [
        supplier_row("SYN-S1", w.supplier_a.name, "1,200.00"),
        supplier_row(
            "SYN-S2",
            w.supplier_b.name,
            "30.00",
            basis="detailed",
            invoice="SYN-INV-1",
            due="2026-11-20",
        ),
        supplier_row("SYN-S3", w.supplier_b.name, "45.50", basis="detailed", invoice="SYN-INV-2"),
    ]
    batch = w.run(
        "supplier",
        rows,
        {
            "rows": 3,
            "amount_minor": 127550,
            "by_kind": {"payable": 127550},
            "by_supplier": {w.supplier_a.name: 120000, w.supplier_b.name: 7550},
        },
    )
    openings = list(SupplierOpening.objects.order_by("amount_minor"))
    assert [(o.supplier_id, o.basis, o.amount_minor, o.status) for o in openings] == [
        (w.supplier_b.pk, "detailed", 3000, "posted"),
        (w.supplier_b.pk, "detailed", 4550, "posted"),
        (w.supplier_a.pk, "aggregate", 120000, "posted"),
    ]
    # Preparer entered each S06 draft; the reviewer posted it (two people).
    assert {(o.created_by_id, o.reviewed_by_id) for o in openings} == {
        (w.preparer.pk, w.reviewer.pk)
    }
    assert {
        PostedDocument.objects.get(pk=str(o.posted_document_id)).posting_date for o in openings
    } == {CUTOFF}
    due = Obligation.objects.get(pk=str(openings[0].obligation_id))
    assert due.due_date == date(2026, 11, 20)
    # T08: the payable control holds exactly the openings; the opening control is disclosed.
    assert balance("supplier_payable") == -127550
    assert opening_control_disclosed() == {"finance.supplier_opening": 127550}
    assert (
        SourceIdentity.objects.filter(batch=batch, target_kind="finance.supplier_opening").count()
        == 3
    )


def test_supplier_advance_and_credit(import_world: ImportWorld) -> None:
    w = import_world
    rows = [
        supplier_row("SYN-S1", w.supplier_a.name, "20.00", kind="advance"),
        supplier_row("SYN-S2", w.supplier_b.name, "5.00", kind="credit"),
    ]
    w.run("supplier", rows, {"rows": 2, "amount_minor": 2500,
                             "by_kind": {"advance": 2000, "credit": 500},
                             "by_supplier": {w.supplier_a.name: 2000,
                                             w.supplier_b.name: 500}})  # fmt: skip
    assert balance("supplier_advance") == 2000
    assert balance("supplier_payable") == 500
    assert opening_control_disclosed() == {"finance.supplier_opening": -2500}


def test_aggregate_and_detailed_never_coexist_in_one_file(import_world: ImportWorld) -> None:
    w = import_world
    batch = w.stage(
        "supplier",
        [
            supplier_row("SYN-S1", w.supplier_a.name, "100.00"),
            supplier_row("SYN-S2", w.supplier_a.name, "30.00", basis="detailed", invoice="SYN-I1"),
        ],
    )
    assert w.validate(batch) == {"valid": 1, "rejected": 1}
    assert state_of(batch, 2).errors


def test_aggregate_and_detailed_never_coexist_across_files(import_world: ImportWorld) -> None:
    w = import_world
    w.run(
        "supplier",
        [supplier_row("SYN-S1", w.supplier_a.name, "100.00")],
        {
            "rows": 1,
            "amount_minor": 10000,
            "by_kind": {"payable": 10000},
            "by_supplier": {w.supplier_a.name: 10000},
        },
    )
    later = w.stage(
        "supplier",
        [supplier_row("SYN-S9", w.supplier_a.name, "30.00", basis="detailed", invoice="SYN-I1")],
    )
    assert w.validate(later) == {"rejected": 1}
    # The other way round: detailed first, then an aggregate.
    w.run(
        "supplier",
        [supplier_row("SYN-T1", w.supplier_b.name, "30.00", basis="detailed", invoice="SYN-I1")],
        {
            "rows": 1,
            "amount_minor": 3000,
            "by_kind": {"payable": 3000},
            "by_supplier": {w.supplier_b.name: 3000},
        },
    )
    again = w.stage("supplier", [supplier_row("SYN-T2", w.supplier_b.name, "70.00")])
    assert w.validate(again) == {"rejected": 1}
    assert SupplierOpening.objects.filter(status="posted").count() == 2


def test_two_staged_files_race_to_one_supplier(import_world: ImportWorld) -> None:
    """Both validated before either posts: S06's overlap rule refuses the second at posting."""
    w = import_world
    first = w.stage("supplier", [supplier_row("SYN-S1", w.supplier_a.name, "100.00")])
    second = w.stage(
        "supplier",
        [supplier_row("SYN-S2", w.supplier_a.name, "30.00", basis="detailed", invoice="SYN-I1")],
    )
    for batch, minor in ((first, 10000), (second, 3000)):
        w.validate(batch)
        w.submit(batch)
        w.approve(
            batch,
            {"rows": 1, "amount_minor": minor, "by_kind": {"payable": minor},
             "by_supplier": {w.supplier_a.name: minor}},
        )  # fmt: skip
    w.post(first)
    with pytest.raises(ClinicError):
        w.post(second)
    second.refresh_from_db()
    assert second.status == "draft"
    assert balance("supplier_payable") == -10000


def test_withdrawing_abandons_the_s06_drafts(import_world: ImportWorld) -> None:
    w = import_world
    batch = w.stage("supplier", [supplier_row("SYN-S1", w.supplier_a.name, "100.00")])
    w.validate(batch)
    w.submit(batch)
    assert SupplierOpening.objects.get().status == "draft"
    batch.refresh_from_db()
    staging.withdraw(w.authority(), batch.pk, batch.version)
    assert SupplierOpening.objects.get().status == "abandoned"
    batch.refresh_from_db()
    assert batch.stage == "validated"


# --- cash -------------------------------------------------------------------------------------


def test_cash_openings_per_account(import_world: ImportWorld) -> None:
    w = import_world
    rows = [
        cash_row("SYN-C1", w.till.account.code, "250.00"),
        cash_row("SYN-C2", w.salary.account.code, "900.00"),
    ]
    w.run("cash", rows, {"rows": 2, "amount_minor": 115000, "by_account": {
        w.till.account.code: 25000, w.salary.account.code: 90000}})  # fmt: skip
    till = CashOpening.objects.get(cash_account=w.till)
    salary = CashOpening.objects.get(cash_account=w.salary)
    assert (till.amount_minor, till.document.doc_type) == (25000, "imports.cash_opening")
    assert (salary.amount_minor, salary.document.doc_type, salary.document.classification) == (
        90000,
        "imports.cash_opening.salary",
        "restricted",
    )
    assert balance("cash", restricted=False) == 25000
    assert balance("cash", restricted=True) == 90000
    # The salary account's counterpart is the restricted opening control (never the ordinary).
    assert balance("opening_control", restricted=False) == -25000
    assert balance("opening_control", restricted=True) == -90000
    assert opening_control_disclosed() == {
        "imports.cash_opening": -25000,
        "imports.cash_opening.salary": -90000,
    }


def test_salary_account_rows_need_cash_full(import_world: ImportWorld) -> None:
    w = import_world
    limited = make_person("syn-limited-s10", ["clinic.configure", "cash.close"], w.at)
    # D10-24: refused whole before the file is kept, in the words used for an unknown account,
    # so the refusal does not reveal that a salary-paying account has this code.
    with pytest.raises(ClinicError) as refused:
        w.stage("cash", [cash_row("SYN-C2", w.salary.account.code, "900.00")], user=limited)
    assert refused.value.message == (
        "Row 1: no active cash account has this code. Nothing was kept."
    )
    assert not SourceFile.objects.exists()
    # A cash.full preparer's file is restricted from the start, raw rows included.
    batch = w.stage("cash", [cash_row("SYN-C2", w.salary.account.code, "900.00")])
    assert batch.restricted_rows
    auditor = make_person("syn-auditor-s10", ["clinic.configure", "money.pay"], w.at)
    assert not staging.may_read(w.authority(auditor), batch)
    assert batch not in staging.visible_batches(w.authority(auditor))


def test_second_opening_of_one_cash_account_is_rejected(import_world: ImportWorld) -> None:
    w = import_world
    w.run(
        "cash",
        [cash_row("SYN-C1", w.till.account.code, "250.00")],
        {"rows": 1, "amount_minor": 25000},
    )
    again = w.stage("cash", [cash_row("SYN-C9", w.till.account.code, "10.00")])
    assert w.validate(again) == {"rejected": 1}
    twice = w.stage(
        "cash",
        [
            cash_row("SYN-D1", w.salary.account.code, "1.00"),
            cash_row("SYN-D2", w.salary.account.code, "2.00"),
        ],
    )
    assert w.validate(twice) == {"valid": 1, "rejected": 1}


def test_missing_balance_is_an_exception_never_zero(import_world: ImportWorld) -> None:
    w = import_world
    batch = w.stage("cash", [cash_row("SYN-C1", w.till.account.code, "")])
    assert w.validate(batch) == {"rejected": 1}
    assert "missing" in "; ".join(state_of(batch, 1).errors)
    zero = w.stage("cash", [cash_row("SYN-C2", w.till.account.code, "0")])
    assert w.validate(zero) == {"rejected": 1}


# --- pay --------------------------------------------------------------------------------------


def test_t11_opening_pay_is_an_obligation_not_an_expense(import_world: ImportWorld) -> None:
    w = import_world
    w.run(
        "pay",
        [pay_row("SYN-P1", w.employee.staff_code, "300.00")],
        {"rows": 1, "amount_minor": 30000},
    )
    opening = PayOpening.objects.get(employee=w.employee)
    assert (opening.amount_minor, opening.document.classification) == (30000, "restricted")
    obligation = Obligation.objects.get(pk=opening.obligation_id)
    assert (obligation.kind, obligation.amount_minor) == ("opening", 30000)
    # No current-period expense; the payable holds it; the restricted control discloses it.
    assert balance("payroll_expense") == 0
    assert balance("payroll_payable") == -30000
    assert opening_control_disclosed() == {"imports.pay_opening": 30000}


def test_t11_accrue_300_pay_200_after_the_opening(import_world: ImportWorld) -> None:
    """The opening leaves S08's current-period arithmetic unchanged: accrue 300, pay 200 gives
    100 due and 300 expense, the opening's 300 staying separate and unpaid."""
    w = import_world
    w.run(
        "pay",
        [pay_row("SYN-P1", w.employee.staff_code, "300.00")],
        {"rows": 1, "amount_minor": 30000},
    )
    w.run(
        "cash",
        [cash_row("SYN-C1", w.salary.account.code, "900.00")],
        {"rows": 1, "amount_minor": 90000},
    )
    maker = w.authority(w.preparer)
    period = staff.add_period(
        maker, employee_id=w.employee.pk, start=date(2026, 11, 3), end=date(2026, 11, 30)
    )
    draft = accruals.start_accrual(
        maker, period_id=period.pk, base=lcu(30000), source_reference="SYN-PAYSHEET-NOV"
    )
    draft.refresh_from_db()
    accruals.approve(w.ctx(), key=uuid.uuid4(), accrual_id=draft.pk, version=draft.version)
    payer = make_person("syn-payer-s10", ["payroll.read", "payroll.pay", "cash.full"], w.at)
    payments.record_payment(
        w.ctx(payer),
        key=uuid.uuid4(),
        employee_id=w.employee.pk,
        cash_account_id=w.salary.pk,
        allocations=[(draft.pk, lcu(20000))],
    )
    assert balance("payroll_expense") == 30000
    # Payable: opening 300 + accrued 300 - paid 200 = 400 owed, of which the accrual's 100.
    assert balance("payroll_payable") == -40000
    figures = accruals.figures(draft)
    assert (figures.approved, figures.paid, figures.due) == (30000, 20000, 10000)


def test_pay_opening_refusals(import_world: ImportWorld) -> None:
    w = import_world
    batch = w.stage(
        "pay",
        [
            pay_row("SYN-P1", w.employee.staff_code, "300.00"),
            pay_row("SYN-P2", w.employee.staff_code, "10.00", basis="detailed", item="SYN-OCT"),
            pay_row("SYN-P3", "SYN-EMP-NONE", "10.00"),
            pay_row("SYN-P4", w.other_employee.staff_code, ""),
        ],
    )
    assert w.validate(batch) == {"valid": 1, "rejected": 3}


def test_pay_opening_refused_when_pay_is_already_accrued(import_world: ImportWorld) -> None:
    w = import_world
    maker = w.authority(w.preparer)
    october = staff.add_period(
        maker, employee_id=w.employee.pk, start=date(2026, 10, 1), end=date(2026, 10, 31)
    )
    draft = accruals.start_accrual(
        maker, period_id=october.pk, base=lcu(30000), source_reference="SYN-PAYSHEET-OCT"
    )
    draft.refresh_from_db()
    accruals.approve(w.ctx(), key=uuid.uuid4(), accrual_id=draft.pk, version=draft.version)
    batch = w.stage("pay", [pay_row("SYN-P1", w.employee.staff_code, "300.00")])
    assert w.validate(batch) == {"rejected": 1}


def test_pay_batches_are_hidden_without_payroll_read(import_world: ImportWorld) -> None:
    w = import_world
    batch = w.stage("pay", [pay_row("SYN-P1", w.employee.staff_code, "300.00")])
    outsider = make_person("syn-config-only-s10", ["clinic.configure"], w.at)
    with pytest.raises(ClinicError) as caught:
        staging.batch_for(w.authority(outsider), batch.pk)
    assert caught.value.code == ErrorCode.FORBIDDEN
    assert batch.pk not in {b.pk for b in staging.visible_batches(w.authority(outsider))}


def test_pay_post_result_discloses_nothing(import_world: ImportWorld) -> None:
    w = import_world
    batch = w.stage("pay", [pay_row("SYN-P1", w.employee.staff_code, "300.00")])
    w.validate(batch)
    w.submit(batch)
    approved = w.approve(batch, {"rows": 1, "amount_minor": 30000})
    posted = w.post(batch)
    assert approved.result == {} and set(posted.result) <= {"batch"}
    assert PostedDocument.objects.filter(doc_type="imports.pay_opening").get().classification == (
        "restricted"
    )
