"""Paying an opening pay balance from the payment page (people follow-up, item 1; D08-25, D08-26;
wave board G10-20 remainder (a)).

S10's pay opening (cutoff 2 November 2026; business date 3 November) is the staff record's
unpaid pay at the end of the cutoff day. The payment page now lists each standing opening
balance with what is outstanding beside the accruals, to holders of ``payroll.read``,
``payroll.pay`` and ``cash.full``, and never one's own pay record. The service's rules apply:
salary account only, never one's own, no unallocated remainder (the whole amount goes to the
opening named; part payments are allowed) and never above what is due.

The privacy tests are attack tests: each kind of person who may not see the opening's payments
(no payroll permission; ``payroll.read`` without ``cash.full``; the employee whose record it is,
with ``payroll.read`` but not ``cash.full``) reads every surface this change touches before and
after a payment and must see the same page, the same refusal for a real and an invented
address, and no paid or outstanding figure. Digits are searched only after
``without_identifiers``. Every person, amount and account is synthetic (LCU/2).
"""

from __future__ import annotations

import difflib
import re
import uuid
from collections.abc import Callable
from typing import Any

import pytest
from django.db import transaction
from django.test import Client

from clinic.finance.tests.test_money_screens import signed_in
from clinic.identity.models import User
from clinic.identity.testing import Clock
from clinic.imports.models import PayOpening
from clinic.imports.testing import CUTOFF, ImportWorld, make_person
from clinic.imports.tests.test_cutoff_pay import (
    COUNTED,
    DAY_AFTER,
    ON_OR_BEFORE,
    accrue,
    due,
    fund_by_receipt,
    fund_salary,
    open_pay,
    payer,
)
from clinic.operations import faults
from clinic.operations.models import AuditEvent, OperationRecord, PostedDocument
from clinic.operations.reversal import reverse_document
from clinic.operations.testing import random_tag, without_identifiers
from clinic.people import staff
from clinic.people.models import PayOpeningLine, PayPayment, PayPaymentLine
from clinic.shared.errors import ClinicError
from clinic.ui.forest import ROLE
from clinic.ui.screens import BY_KEY
from clinic.ui.tests.test_screens import check_page

pytestmark = pytest.mark.django_db

NEW = "/pay/payments/new/"
OPENING = 12_345  # LCU 123.45
OTHER = 9_876  # LCU 98.76
PAID = "40.00"
# Every figure the payment adds or reveals, as shown and in minor units: what is paid, what is
# left, and the opening itself (the last only for people without payroll.read).
PAID_FIGURES = ("40.00", "4000", "83.45", "8345")
OPENING_FIGURES = ("123.45", "12345")


def _page(client: Client, address: str) -> str:
    response = client.get(address)
    assert response.status_code == 200, (address, response.status_code)
    html = response.content.decode()
    check_page(html, BY_KEY["pay_payment_new" if address.startswith(NEW) else "pay"].regions)
    return html


def _key(html: str) -> str:
    found = re.search(r'name="key" value="([0-9a-f-]{36})"', html)
    assert found, "the form carries an operation key"
    return found.group(1)


def _form(w: ImportWorld, opening: PayOpening, key: str, amount: str) -> dict[str, str]:
    return {
        "opening": str(opening.obligation_id),
        "key": key,
        "cash_account": str(w.salary.pk),
        "amount": amount,
    }


@pytest.fixture
def opened(import_world: ImportWorld) -> tuple[ImportWorld, PayOpening]:
    opening = open_pay(import_world, import_world.employee, OPENING)
    fund_salary(import_world)
    return import_world, opening


def test_a_payer_pays_an_opening_balance_from_the_payment_page(
    opened: tuple[ImportWorld, PayOpening], password: str, frozen_clock: Clock
) -> None:
    w, opening = opened
    client = signed_in(payer(w), password, frozen_clock)
    choose = _page(client, NEW)
    link = f"?opening={opening.obligation_id}"
    assert link in choose and w.employee.staff_code in choose
    assert "unpaid at the end of 2026-11-02" in choose
    assert "LCU 123.45" in without_identifiers(choose)
    form = _page(client, NEW + link)
    assert "Opening balance" in form and "LCU 123.45" in without_identifiers(form)
    key = _key(form)
    done = client.post(NEW, _form(w, opening, key, PAID))
    assert done.status_code == 302 and done["Location"] == f"/operations/{key}/"
    assert due(w, opening) == OPENING - 4_000
    line = PayOpeningLine.objects.get()
    assert line.amount_minor == 4_000 and line.obligation_id == opening.obligation_id
    # An opening payment allocates to no accrual.
    assert not PayPaymentLine.objects.filter(pay_payment=line.pay_payment).exists()
    # The same key replays: Operation status, nothing more paid.
    again = client.post(NEW, _form(w, opening, key, PAID))
    assert again.status_code == 302 and again["Location"] == f"/operations/{key}/"
    assert PayPayment.objects.count() == 1 and due(w, opening) == OPENING - 4_000
    home = _page(client, "/pay/")
    assert "Payment of an opening balance" in home and "LCU 40.00" in without_identifiers(home)
    # The rest, in full: the balance is then neither listed nor reachable.
    rest = _page(client, NEW + link)
    assert "LCU 83.45" in without_identifiers(rest)
    assert client.post(NEW, _form(w, opening, _key(rest), "83.45")).status_code == 302
    assert due(w, opening) == 0
    assert link not in _page(client, NEW)
    assert client.get(NEW + link).status_code == 404


def test_an_opening_and_an_accrual_are_listed_together_and_paid_separately(
    opened: tuple[ImportWorld, PayOpening], password: str, frozen_clock: Clock
) -> None:
    w, opening = opened
    accrual = accrue(w, w.employee, DAY_AFTER, DAY_AFTER.replace(day=30), 30_000)
    client = signed_in(payer(w), password, frozen_clock)
    choose = _page(client, NEW)
    assert f"?accrual={accrual.pk}" in choose and f"?opening={opening.obligation_id}" in choose
    form = _page(client, f"{NEW}?accrual={accrual.pk}")
    posted = client.post(
        NEW,
        {
            "accrual": str(accrual.pk),
            "key": _key(form),
            "cash_account": str(w.salary.pk),
            "amount": "10.00",
        },
    )
    assert posted.status_code == 302
    assert due(w, opening) == OPENING  # paying the accrual leaves the opening untouched
    assert not PayOpeningLine.objects.exists()


def test_paying_more_than_the_opening_has_due_is_refused_on_the_form(
    opened: tuple[ImportWorld, PayOpening], password: str, frozen_clock: Clock
) -> None:
    w, opening = opened
    client = signed_in(payer(w), password, frozen_clock)
    form = _page(client, f"{NEW}?opening={opening.obligation_id}")
    refused = client.post(NEW, _form(w, opening, _key(form), "123.46"))
    assert refused.status_code == 200
    page = refused.content.decode()
    check_page(page, BY_KEY["pay_payment_new"].regions)
    assert "more than the opening balance still has due" in page
    # The refusal states no figure (the typed amount stays in its field).
    assert "123.46" not in without_identifiers(page).replace('value="123.46"', "")
    assert not PayPayment.objects.exists() and due(w, opening) == OPENING


def test_ones_own_opening_balance_and_accrual_are_neither_listed_nor_reachable(
    opened: tuple[ImportWorld, PayOpening], password: str, frozen_clock: Clock
) -> None:
    w, own = opened
    other = open_pay(w, w.other_employee, OTHER)
    accrual = accrue(w, w.employee, DAY_AFTER, DAY_AFTER.replace(day=30), 30_000)
    me = payer(w)
    staff.link_person(w.authority(w.setup), employee_id=w.employee.pk, person_id=me.pk)
    client = signed_in(me, password, frozen_clock)
    choose = _page(client, NEW)
    shown = without_identifiers(choose)
    assert f"?opening={other.obligation_id}" in choose and "98.76" in shown
    assert w.employee.staff_code not in choose
    assert not any(figure in shown for figure in (*OPENING_FIGURES, "300.00", "30000"))
    unknown = client.get(f"{NEW}?opening={uuid.uuid4()}")
    for address in (f"{NEW}?opening={own.obligation_id}", f"{NEW}?accrual={accrual.pk}"):
        response = client.get(address)
        assert response.status_code == unknown.status_code == 404, address
        assert without_identifiers(response.content.decode()) == without_identifiers(
            unknown.content.decode()
        ), address
    unknown_post = client.post(
        NEW, {**_form(w, own, str(uuid.uuid4()), "1.00"), "opening": str(uuid.uuid4())}
    )
    accrual_post = {
        "accrual": str(accrual.pk),
        "key": str(uuid.uuid4()),
        "cash_account": str(w.salary.pk),
        "amount": "1.00",
    }
    for refused in (
        client.post(NEW, _form(w, own, str(uuid.uuid4()), "1.00")),
        client.post(NEW, accrual_post),
    ):
        assert refused.status_code == unknown_post.status_code == 404
        assert without_identifiers(refused.content.decode()) == without_identifiers(
            unknown_post.content.decode()
        )
    assert not PayPayment.objects.exists() and due(w, own) == OPENING
    # The accrual record offers no payment of one's own pay (review P2-3): no link to a 404.
    record = client.get(f"/pay/accruals/{accrual.pk}/").content.decode()
    assert "?accrual=" not in record and "Record a payment" not in record


# --- privacy: people who may not see the opening's payments -------------------------------------


def _attackers(w: ImportWorld) -> dict[str, tuple[User, frozenset[str]]]:
    """Every role without payroll.read, a payroll reader and payer without cash.full, the
    employee whose record holds the opening, with payroll.read but not cash.full, and cash.full
    without payroll.read (with audit.read, and with payroll.pay)."""
    kinds = {
        role: frozenset(spec.capabilities)
        for role, spec in ROLE.items()
        if "payroll.read" not in spec.capabilities
    }
    kinds["reader-without-cash"] = frozenset(
        {"payroll.read", "payroll.write", "payroll.approve", "payroll.pay", "audit.read"}
    )
    kinds["own-record-without-cash"] = frozenset({"payroll.read", "payroll.pay", "audit.read"})
    # No role bundle holds cash.full without payroll.read, so the two mixes are named here (PE-02).
    kinds["cash-auditor-without-payroll"] = frozenset({"cash.full", "audit.read"})
    kinds["cash-payer-without-payroll"] = frozenset({"payroll.pay", "cash.full", "audit.read"})
    assert len(kinds) > 2, "the role list names people without payroll.read"
    people = {
        name: (
            make_person(f"syn-{name.replace('_', '-')}-{random_tag()}", sorted(caps), w.at),
            caps,
        )
        for name, caps in kinds.items()
    }
    own = people["own-record-without-cash"][0]
    staff.link_person(w.authority(w.setup), employee_id=w.employee.pk, person_id=own.pk)
    return people


def _read(client: Client, addresses: list[str]) -> dict[str, tuple[int, str]]:
    seen: dict[str, tuple[int, str]] = {}
    for address in addresses:
        for accept in ("text/html", "application/json"):
            response = client.get(address, HTTP_ACCEPT=accept)
            text = without_identifiers(response.content.decode(errors="replace"))
            seen[f"{accept} {address}"] = (response.status_code, text)
    return seen


def _diff(old: tuple[int, str], new: tuple[int, str]) -> str:
    lines = difflib.unified_diff(old[1].splitlines(), new[1].splitlines(), lineterm="", n=1)
    return f"{old[0]} -> {new[0]}\n" + "\n".join(lines)


def _reverse(w: ImportWorld, user: User, opening: PayOpening | None) -> tuple[str, str]:
    """The refusal of reversing ``opening`` (or a missing document) as ``user``."""
    with pytest.raises(ClinicError) as refused:
        reverse_document(
            w.ctx(user), key=uuid.uuid4(), reason="SYN probe",
            document_id=opening.document_id if opening else uuid.uuid4(),
        )  # fmt: skip
    return refused.value.code.value, without_identifiers(refused.value.message)


def test_nobody_who_may_not_see_the_payments_learns_of_an_opening_or_its_payment(
    opened: tuple[ImportWorld, PayOpening], password: str, frozen_clock: Clock
) -> None:
    w, opening = opened
    people = _attackers(w)
    clients = {name: signed_in(user, password, frozen_clock) for name, (user, _) in people.items()}
    invented = uuid.uuid4()
    addresses = [
        "/pay/",
        NEW,
        f"{NEW}?opening={opening.obligation_id}",
        "/history/",
        f"/history/{opening.document_id}/",
    ]
    before = {name: _read(client, addresses) for name, client in clients.items()}
    tried_before = {name: _reverse(w, user, opening) for name, (user, _) in people.items()}
    for name, client in clients.items():
        # A real opening and an invented one are refused alike.
        real = client.get(f"{NEW}?opening={opening.obligation_id}")
        fake = client.get(f"{NEW}?opening={invented}")
        assert real.status_code == fake.status_code == 403, name
        assert without_identifiers(real.content.decode()) == without_identifiers(
            fake.content.decode()
        ), name
        tried = client.post(NEW, _form(w, opening, str(uuid.uuid4()), PAID))
        assert tried.status_code == 403, name
    assert not PayPayment.objects.exists()

    money_payer = signed_in(payer(w), password, frozen_clock)
    form = _page(money_payer, f"{NEW}?opening={opening.obligation_id}")
    assert money_payer.post(NEW, _form(w, opening, _key(form), PAID)).status_code == 302
    payment = PayPayment.objects.get()

    for name, (user, _) in people.items():
        # Reversing the opening (payroll.approve) is refused alike before and after the payment,
        # and as for a missing document: no "dependent postings" refusal gives the payment away.
        assert _reverse(w, user, opening) == tried_before[name] == _reverse(w, user, None), name
    for name, client in clients.items():
        after = _read(client, addresses)
        for address, seen in after.items():  # no page, count or wording changed
            assert seen == before[name][address], (
                name,
                address,
                _diff(before[name][address], seen),
            )
        hidden = client.get(f"/history/{payment.document_id}/")
        missing = client.get(f"/history/{uuid.uuid4()}/")
        assert hidden.status_code == missing.status_code, name
        assert without_identifiers(hidden.content.decode()) == without_identifiers(
            missing.content.decode()
        ), name
        for _, text in after.values():
            assert not any(figure in text for figure in PAID_FIGURES), name
            if "payroll.read" not in people[name][1]:
                assert not any(figure in text for figure in OPENING_FIGURES), name


# --- faults and replay on the path the screen uses -----------------------------------------------


def _counts() -> dict[str, Any]:
    found: dict[str, Any] = {model.__name__: model.objects.count() for model in COUNTED}
    found["audit ok"] = AuditEvent.objects.filter(outcome="ok").count()
    return found


class _Rollback(Exception):
    pass


def _reached(command: Callable[[str], Any]) -> list[str]:
    names: list[str] = []
    try:
        with transaction.atomic(), faults.inject(names.append):
            command(str(uuid.uuid4()))
            raise _Rollback
    except _Rollback:
        pass
    return names


def test_a_fault_at_any_checkpoint_of_the_screen_payment_leaves_no_trace_and_the_key_replays(
    opened: tuple[ImportWorld, PayOpening], password: str, frozen_clock: Clock
) -> None:
    w, opening = opened
    client = signed_in(payer(w), password, frozen_clock)

    def command(key: str) -> Any:
        return client.post(NEW, _form(w, opening, key, PAID))

    checkpoints = _reached(command)
    assert "after_pay_payment" in checkpoints
    before = _counts()
    for checkpoint in sorted(set(checkpoints)):
        key = str(uuid.uuid4())
        with pytest.raises(faults.InjectedFault), faults.inject(faults.fail_at(checkpoint)):
            command(key)
        assert _counts() == before, checkpoint
        assert due(w, opening) == OPENING, checkpoint
        assert not OperationRecord.objects.filter(pk=key).exists(), checkpoint
    # The last key that faulted is free: it posts once, then replays (review P2-4).
    final = key
    assert command(final)["Location"] == f"/operations/{final}/"
    assert due(w, opening) == OPENING - 4_000
    replay = command(final)
    assert replay.status_code == 302 and replay["Location"] == f"/operations/{final}/"
    assert PayPayment.objects.count() == 1 and due(w, opening) == OPENING - 4_000


def test_a_reversed_opening_and_its_reversal_are_hidden_without_cash_full(
    opened: tuple[ImportWorld, PayOpening], password: str, frozen_clock: Clock
) -> None:
    """Review P2-1: the reversal of a pay opening would link to the hidden opening and mirror its
    amount, so it is hidden from a payroll reader without cash.full as well; a cash.full holder
    sees both."""
    w, opening = opened
    reverse_document(
        w.ctx(w.second_reviewer), key=uuid.uuid4(), document_id=opening.document_id,
        reason="SYN wrong file",
    )  # fmt: skip
    reversal = PostedDocument.objects.get(reversal_of_id=opening.document_id)
    reader = make_person(
        f"syn-reader-{random_tag()}", ["payroll.read", "audit.read", "report.finance"], w.at
    )
    client = signed_in(reader, password, frozen_clock)
    listing = client.get("/history/").content.decode()
    assert str(opening.document_id) not in listing and str(reversal.pk) not in listing
    missing = client.get(f"/history/{uuid.uuid4()}/")
    for document in (opening.document_id, reversal.pk):
        shown = client.get(f"/history/{document}/")
        assert shown.status_code == missing.status_code, document
        assert without_identifiers(shown.content.decode()) == without_identifiers(
            missing.content.decode()
        ), document
        assert not any(
            figure in without_identifiers(shown.content.decode()) for figure in OPENING_FIGURES
        )
    full = signed_in(payer(w), password, frozen_clock)
    full_auditor = make_person(
        f"syn-auditor-{random_tag()}", ["payroll.read", "audit.read", "cash.full"], w.at
    )
    seen = signed_in(full_auditor, password, frozen_clock)
    assert seen.get(f"/history/{reversal.pk}/").status_code == 200
    assert seen.get(f"/history/{opening.document_id}/").status_code == 200
    assert full.get(NEW).status_code == 200


def test_a_screen_payment_dated_on_the_cutoff_returns_the_form_with_the_error_on_the_date(
    import_world: ImportWorld, password: str, frozen_clock: Clock
) -> None:
    """PE-03: as the service test, funded by a receipt so that the pay guard alone refuses. The
    form comes back with the refusal on its date field, states no figure and posts nothing."""
    w = import_world
    opening = open_pay(w, w.employee, OPENING)
    fund_by_receipt(w)
    client = signed_in(payer(w), password, frozen_clock)
    form = _page(client, f"{NEW}?opening={opening.obligation_id}")
    before = _counts()
    refused = client.post(
        NEW, {**_form(w, opening, _key(form), PAID), "paid_date": CUTOFF.isoformat()}
    )
    assert refused.status_code == 200
    page = refused.content.decode()
    check_page(page, BY_KEY["pay_payment_new"].regions)
    shown = refused.context["r2"]["blocks"][0]["steps"][0]["form"]
    assert shown.errors["paid_date"] == list(ON_OR_BEFORE)
    errors = without_identifiers(str(shown.errors))
    assert not any(figure in errors for figure in (*OPENING_FIGURES, *PAID_FIGURES)), errors
    assert _counts() == before and not PayPayment.objects.exists()
    assert due(w, opening) == OPENING


def test_after_a_screen_payment_of_an_opening_is_reversed_the_page_lists_it_again(
    opened: tuple[ImportWorld, PayOpening], password: str, frozen_clock: Clock
) -> None:
    """PE-03: reversing the payment releases its allocation; the payment page lists the opening
    again with the whole amount due, and it can be paid again."""
    w, opening = opened
    client = signed_in(payer(w), password, frozen_clock)
    link = f"?opening={opening.obligation_id}"
    form = _page(client, NEW + link)
    assert client.post(NEW, _form(w, opening, _key(form), "123.45")).status_code == 302
    assert link not in _page(client, NEW)
    reverser = make_person(
        f"syn-reverser-{random_tag()}", ["payroll.read", "payroll.pay", "cash.full", "audit.read"],
        w.at,
    )  # fmt: skip
    reverse_document(
        w.ctx(reverser), key=uuid.uuid4(), document_id=PayPayment.objects.get().document_id,
        reason="SYN wrong payment",
    )  # fmt: skip
    assert due(w, opening) == OPENING
    choose = _page(client, NEW)
    assert link in choose and "LCU 123.45" in without_identifiers(choose)
    again = _page(client, NEW + link)
    assert "LCU 123.45" in without_identifiers(again)
    assert client.post(NEW, _form(w, opening, _key(again), PAID)).status_code == 302
    assert due(w, opening) == OPENING - 4_000
