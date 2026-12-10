"""S08 screens: Pay (UI-58), Pay accrual approval (UI-59) and the PROPOSED pay forms, driven
through HTTP: the whole flow (prepare, add a line, approve, pay, correct), the four-region
budget and accessibility audit on every page, and T12 over every pay address: anonymous callers
are sent to sign in, and a person without the payroll grants gets the same refusal for an
existing and a missing record, with no amount, number or name in the body.
"""

from __future__ import annotations

import dataclasses
import re
import uuid
from dataclasses import dataclass

import pytest
from django.test import Client

from clinic.finance.testing import make_person
from clinic.finance.tests.test_money_screens import signed_in
from clinic.identity.permissions import Authority
from clinic.identity.testing import Clock
from clinic.operations.testing import lcu, random_tag, without_identifiers
from clinic.people import accruals
from clinic.people.models import PayAccrual, PayPayment
from clinic.people.testing import PayWorld, accrue, correct, draft_accrual, pay
from clinic.ui.crumbs import climbable
from clinic.ui.forest import BUILT_ROUTES, NODE, ROLE, breadcrumb
from clinic.ui.screens import BY_KEY
from clinic.ui.tests.test_screens import check_page

pytestmark = pytest.mark.django_db

ATTACKERS = ("counter", "finance_operator", "doctor_reviewer", "system_maintainer")


@dataclass(slots=True)
class Crew:
    maker: Client
    approver: Client
    payer: Client
    reader: Client


@pytest.fixture
def crew(pay_world: PayWorld, password: str, frozen_clock: Clock) -> Crew:
    reader = make_person("syn-pay-reader-ui", ["payroll.read"], pay_world.at)
    return Crew(
        signed_in(pay_world.maker, password, frozen_clock),
        signed_in(pay_world.approver, password, frozen_clock),
        signed_in(pay_world.payer, password, frozen_clock),
        signed_in(reader, password, frozen_clock),
    )


def _key(html: str) -> str:
    found = re.search(r'name="key" value="([0-9a-f-]{36})"', html)
    assert found, "the form carries an operation key"
    return found.group(1)


def _version(html: str) -> str:
    found = re.search(r'name="version" value="(\d+)"', html)
    assert found
    return found.group(1)


def _page(client: Client, address: str, screen: str) -> str:
    response = client.get(address)
    assert response.status_code == 200, (address, response.status_code)
    assert (
        response["Cache-Control"].startswith("no-store") or "no-store" in response["Cache-Control"]
    )
    html = response.content.decode()
    check_page(html, BY_KEY[screen].regions)
    return html


def test_the_fixed_addresses_are_registered() -> None:
    assert BUILT_ROUTES["UI-58"] == "/pay/" and BUILT_ROUTES["UI-59"] == "/pay/approvals/"
    assert BUILT_ROUTES["UI-69"] == "/pay/staff/"
    assert BUILT_ROUTES["UI-70"] == "/pay/accruals/new/"
    assert BUILT_ROUTES["UI-72"] == "/pay/payments/new/"
    assert "UI-71" not in BUILT_ROUTES, "the accrual record has no fixed address"


def test_prepare_approve_pay_and_correct_through_the_screens(
    pay_world: PayWorld, crew: Crew
) -> None:
    pay_world.fund(100_000)
    _page(crew.maker, "/pay/", "pay")
    _page(crew.maker, "/pay/staff/", "pay_staff")
    _page(crew.maker, "/pay/accruals/new/", "pay_accrual_new")
    made = crew.maker.post(
        "/pay/accruals/new/",
        {
            "period": str(pay_world.october.pk),
            "base": "280.00",
            "source_reference": "SYN-PAYSHEET-UI",
            "due_date": "",
        },
    )
    assert made.status_code == 302
    draft = PayAccrual.objects.get(source_reference="SYN-PAYSHEET-UI")
    record = f"/pay/accruals/{draft.pk}/"
    assert made["Location"] == record
    html = _page(crew.maker, record, "pay_accrual")
    added = crew.maker.post(
        record,
        {
            "form": "component",
            "version": _version(html),
            "line-kind": "addition",
            "line-label": "SYN agreed extra",
            "line-amount": "20.00",
            "line-reason": "SYN agreed extra shift",
        },
    )
    assert added.status_code == 302
    # The maker sees the draft and cannot approve it (the screen says why; the route refuses).
    assert crew.maker.get(f"/pay/approvals/?accrual={draft.pk}").status_code == 403
    html = _page(crew.approver, "/pay/approvals/", "pay_approval")
    assert "SYN-EMP-A" in html
    html = _page(crew.approver, f"/pay/approvals/?accrual={draft.pk}", "pay_approval")
    assert "LCU 300.00" in html and "SYN agreed extra shift" in html
    assert "Not a bank action" in html and accruals.POLICY_LABEL in html
    assert accruals.POLICY_VERSION not in html
    approved = crew.approver.post(
        "/pay/approvals/",
        {"accrual": str(draft.pk), "version": _version(html), "key": _key(html), "confirm": "on"},
    )
    assert approved.status_code == 302 and approved["Location"].startswith("/operations/")
    draft.refresh_from_db()
    assert draft.status == "posted" and draft.net_minor == 30_000
    html = _page(crew.payer, f"/pay/payments/new/?accrual={draft.pk}", "pay_payment_new")
    paid = crew.payer.post(
        "/pay/payments/new/",
        {
            "accrual": str(draft.pk),
            "key": _key(html),
            "cash_account": str(pay_world.salary.pk),
            "amount": "200.00",
            "paid_date": "",
            "reference": "SYN-SLIP-UI",
        },
    )
    assert paid.status_code == 302, paid.content
    figures = accruals.figures(draft)
    assert (figures.approved, figures.paid, figures.due) == (30_000, 20_000, 10_000)
    html = _page(crew.maker, record, "pay_accrual")
    corrected = crew.maker.post(
        record, {"form": "correct", "correct-base": "290.00", "correct-reason": "SYN rate fixed"}
    )
    assert corrected.status_code == 302
    version = PayAccrual.objects.get(corrects=draft)
    html = _page(crew.approver, f"/pay/approvals/?accrual={version.pk}", "pay_approval")
    assert "Currently approved" in html
    crew.approver.post(
        "/pay/approvals/",
        {"accrual": str(version.pk), "version": _version(html), "key": _key(html), "confirm": "on"},
    )
    figures = accruals.figures(draft)
    assert (figures.approved, figures.due) == (31_000, 11_000)
    home = _page(crew.reader, "/pay/", "pay")
    assert "LCU 310.00" in home and "LCU 110.00" in home and "SYN rate fixed" in home
    # Single payments are salary-account movements: only cash.full holders see them (D08-14).
    assert "PPY-" not in home and "PPY-" not in _page(crew.reader, record, "pay_accrual")
    assert "PPY-" in _page(crew.payer, "/pay/", "pay")
    assert "PPY-" in _page(crew.payer, record, "pay_accrual")


def test_a_payment_over_the_due_amount_shows_the_refusal_on_the_form(
    pay_world: PayWorld, crew: Crew
) -> None:
    pay_world.fund(100_000)
    accrual = accrue(pay_world, 30_000)
    html = _page(crew.payer, f"/pay/payments/new/?accrual={accrual.pk}", "pay_payment_new")
    refused = crew.payer.post(
        "/pay/payments/new/",
        {
            "accrual": str(accrual.pk),
            "key": _key(html),
            "cash_account": str(pay_world.salary.pk),
            "amount": "301.00",
        },
    )
    assert refused.status_code == 200
    page = refused.content.decode()
    check_page(page, BY_KEY["pay_payment_new"].regions)
    assert "more than the accrual still has due" in page
    assert not PayPayment.objects.exists()


def test_the_choose_pages_and_an_empty_pay_page_keep_the_budget(
    pay_world: PayWorld, crew: Crew
) -> None:
    _page(crew.reader, "/pay/", "pay")
    _page(crew.approver, "/pay/approvals/", "pay_approval")
    _page(crew.payer, "/pay/payments/new/", "pay_payment_new")
    draft = draft_accrual(pay_world, 30_000, components=(("reduction", 1_000),))
    _page(crew.reader, f"/pay/accruals/{draft.pk}/", "pay_accrual")


def _addresses(pay_world: PayWorld) -> list[str]:
    accrual = accrue(pay_world, 31_337)
    return [
        "/pay/",
        "/pay/approvals/",
        f"/pay/approvals/?accrual={accrual.pk}",
        "/pay/staff/",
        "/pay/accruals/new/",
        f"/pay/accruals/{accrual.pk}/",
        "/pay/payments/new/",
        f"/pay/payments/new/?accrual={accrual.pk}",
    ]


def test_every_pay_address_sends_an_anonymous_caller_to_sign_in(pay_world: PayWorld) -> None:
    anonymous = Client()
    for address in _addresses(pay_world):
        response = anonymous.get(address)
        assert response.status_code == 302 and response["Location"].startswith("/login/")
        assert anonymous.post(address, {"confirm": "on"}).status_code in {302, 403}
        api = anonymous.get(address, HTTP_ACCEPT="application/json")
        assert api.status_code == 401
        assert "31337" not in without_identifiers(api.content.decode(errors="replace"))


@pytest.mark.parametrize("role", ATTACKERS)
def test_no_role_without_payroll_reaches_a_pay_address(
    role: str, pay_world: PayWorld, password: str, frozen_clock: Clock
) -> None:
    addresses = _addresses(pay_world)
    pay_world.fund(10_000)
    pay(pay_world, PayAccrual.objects.get(), 12_34)
    person = make_person(f"syn-{role}-ui", sorted(ROLE[role].capabilities), pay_world.at)
    client = signed_in(person, password, frozen_clock)
    missing = [f"/pay/accruals/{uuid.uuid4()}/", f"/pay/approvals/?accrual={uuid.uuid4()}"]
    bodies = set()
    for address in [*addresses, *missing]:
        for response in (
            client.get(address),
            client.post(address, {"confirm": "on", "form": "correct"}),
        ):
            assert response.status_code == 403, (address, response.status_code)
            text = without_identifiers(response.content.decode())
            for secret in ("313.37", "31337", "12.34", "SYN-EMP", "PAC-", "PPY-", "SYN Staff"):
                assert secret not in text, (address, secret)
        api = client.get(address, HTTP_ACCEPT="application/json")
        assert api.status_code == 403
        body = api.json()
        body.pop("request_id", None)
        bodies.add(str(body))
    # One answer for every address: nothing distinguishes an existing record from a missing one.
    assert len(bodies) == 1, bodies


def test_a_payroll_holder_gets_404_for_an_unknown_record(pay_world: PayWorld, crew: Crew) -> None:
    for address in (
        f"/pay/accruals/{uuid.uuid4()}/",
        f"/pay/approvals/?accrual={uuid.uuid4()}",
        "/pay/approvals/?accrual=not-a-uuid",
    ):
        assert crew.approver.get(address).status_code == 404
    assert crew.payer.get(f"/pay/payments/new/?accrual={uuid.uuid4()}").status_code == 404


def test_each_pay_form_needs_its_own_permission(pay_world: PayWorld, crew: Crew) -> None:
    accrual = accrue(pay_world, 30_000)
    for address in ("/pay/staff/", "/pay/accruals/new/", "/pay/approvals/", "/pay/payments/new/"):
        assert crew.reader.get(address).status_code == 403, address
    refused = crew.reader.post(
        f"/pay/accruals/{accrual.pk}/",
        {"form": "correct", "correct-base": "1.00", "correct-reason": "SYN try"},
    )
    assert refused.status_code == 403
    assert not PayAccrual.objects.filter(corrects=accrual).exists()
    assert crew.maker.get("/pay/payments/new/").status_code == 403  # no payroll.pay or cash.full
    home = crew.reader.get("/pay/").content.decode()
    assert "/pay/accruals/new/" not in home and "/pay/payments/new/" not in home


def test_a_malformed_version_or_line_number_is_refused_without_an_error_page(
    pay_world: PayWorld, crew: Crew
) -> None:
    """Review round 1, finding 7: a tampered form answers like a stale one, never with a 500."""
    draft = draft_accrual(pay_world, 30_000, components=(("addition", 1_000),))
    record = f"/pay/accruals/{draft.pk}/"
    for version in ("x", "-1", "9" * 40, ""):
        response = crew.maker.post(record, {"form": "remove", "version": version, "line_no": "1"})
        assert response.status_code == 200, (version, response.status_code)
        check_page(response.content.decode(), BY_KEY["pay_accrual"].regions)
    response = crew.maker.post(record, {"form": "remove", "version": "1", "line_no": "one"})
    assert response.status_code == 200
    html = _page(crew.approver, f"/pay/approvals/?accrual={draft.pk}", "pay_approval")
    response = crew.approver.post(
        "/pay/approvals/",
        {"accrual": str(draft.pk), "version": "v1", "key": _key(html), "confirm": "on"},
    )
    assert response.status_code == 200
    draft.refresh_from_db()
    assert draft.status == "draft" and draft.components.count() == 1


PRIMARY = re.compile(
    r'<(?:button(?![^>]*type="button")(?![^>]*class="[^"]*secondary)[^>]*|'
    r'a class="button(?! secondary)[^"]*"[^>]*)>'
)


def _primaries(html: str) -> int:
    """Buttons and link-buttons drawn as primary (UI design section 4, rule 2). The sign-out
    button of the global bar is part of every page and is left out."""
    main = html.split("<main", 1)[1] if "<main" in html else html
    return len(PRIMARY.findall(main))


def test_a_reader_without_cash_access_sees_no_false_none_for_payments(
    pay_world: PayWorld, crew: Crew
) -> None:
    """Gate G08-04: after a payment, a payroll.read holder without cash.full sees the paid total,
    a corrections-only region and a line saying single payments need cash access, never an
    empty payments list."""
    pay_world.fund(100_000)
    accrual = accrue(pay_world, 30_000)
    pay(pay_world, accrual, 20_000)
    home = _page(crew.reader, "/pay/", "pay")
    assert "LCU 200.00" in home  # the paid total, a payroll figure
    assert "No correction yet." in home and "No correction or payment yet." not in home
    assert "Corrections and payment" not in home and "PPY-" not in home
    assert "Single payments are shown only to holders of full cash access." in home
    record = _page(crew.reader, f"/pay/accruals/{accrual.pk}/", "pay_accrual")
    assert "Single payments are shown only" in record and "PPY-" not in record
    payer = _page(crew.payer, "/pay/", "pay")
    assert "Corrections and payment history" in payer and "PPY-" in payer
    assert "Single payments are shown only" not in payer


def test_the_record_shows_versions_and_payments_together(
    pay_world: PayWorld, crew: Crew, password: str, frozen_clock: Clock
) -> None:
    """Gate G08-11: once a payment exists the payer still sees the correction chain."""
    pay_world.fund(100_000)
    accrual = accrue(pay_world, 30_000)
    pay(pay_world, accrual, 10_000)
    correct(pay_world, accrual, 32_000)
    record = _page(crew.payer, f"/pay/accruals/{accrual.pk}/", "pay_accrual")
    assert "Version 1" in record and "Version 2" in record and "PPY-" in record
    reader = _page(crew.reader, f"/pay/accruals/{accrual.pk}/", "pay_accrual")
    assert "Version 2" in reader and "PPY-" not in reader
    # Changed by the people follow-up (G08-27): the reader holds payroll.read only, and History
    # needs audit.read, so the link would lead to a refusal; it is shown only to an audit.read
    # holder (asserted below), and the note about who may reverse stays for both.
    assert "/history/" not in reader
    assert "Reversing is done from the document in History" in reader
    auditor = make_person("syn-pay-auditor-ui", ["payroll.read", "audit.read"], pay_world.at)
    auditing = signed_in(auditor, password, frozen_clock)
    audited = _page(auditing, f"/pay/accruals/{accrual.pk}/", "pay_accrual")
    link = re.search(r'href="(/history/[0-9a-f-]{36}/)"', audited)
    assert link, "the History link is shown to a person who can open it"
    assert auditing.get(link.group(1)).status_code == 200


def test_the_pay_pages_follow_the_markup_rules(
    pay_world: PayWorld, crew: Crew, password: str, frozen_clock: Clock
) -> None:
    """Gate G08-12 to G08-14: the person's own breadcrumb, one primary action per page, number
    cells, status badges, prefixed notices, related links and the policy shown by its label."""
    admin = make_person(
        "syn-pay-admin-ui",
        ["payroll.read", "payroll.write", "payroll.approve", "payroll.pay", "cash.full"],
        pay_world.at,
    )
    pay_world.fund(100_000)
    accrual = accrue(pay_world, 30_000)
    pay(pay_world, accrual, 10_000)
    draft = draft_accrual(
        pay_world, 20_000, period=pay_world.november, components=(("addition", 500),)
    )
    administrator = signed_in(admin, password, frozen_clock)
    pages = {
        "/pay/": (administrator, "pay"),
        "/pay/staff/": (crew.maker, "pay_staff"),
        f"/pay/accruals/{draft.pk}/": (crew.maker, "pay_accrual"),
        f"/pay/accruals/{accrual.pk}/": (crew.payer, "pay_accrual"),
        "/pay/approvals/": (crew.approver, "pay_approval"),
        f"/pay/approvals/?accrual={draft.pk}": (crew.approver, "pay_approval"),
        f"/pay/payments/new/?accrual={accrual.pk}": (crew.payer, "pay_payment_new"),
    }
    for address, (client_, screen) in pages.items():
        html = _page(client_, address, screen)
        # The list of drafts awaiting approval has links only, no action.
        expected = 0 if address == "/pay/approvals/" else 1
        assert _primaries(html) == expected, (address, PRIMARY.findall(html))
        assert 'href="/people/"' not in html, address  # no payroll role holds user.manage
        assert accruals.POLICY_VERSION not in html and "(Q-09)" not in html, address
        assert '<p class="notice' not in html or "<strong>" in html, address
        for notice_ in re.findall(r'<p class="notice[^"]*"[^>]*>(.{0,20})', html):
            assert notice_.startswith("<strong>"), (address, notice_)
    home = _page(crew.payer, "/pay/", "pay")
    assert 'class="num"' in home and 'class="status status-' in home
    assert accruals.POLICY_LABEL in home
    assert '<ul class="related">' in _page(
        crew.payer, f"/pay/accruals/{accrual.pk}/", "pay_accrual"
    )


def test_long_facts_span_the_row_and_unavailable_actions_say_why(
    pay_world: PayWorld, crew: Crew, password: str, frozen_clock: Clock
) -> None:
    """G-UI-09, the S08 remainder (section 4 of the UI design): a fact longer than 24 characters
    is drawn fact-wide, a short one is not, and an unavailable action or form is a disabled
    button described by its reason."""
    home = _page(crew.reader, "/pay/", "pay")
    assert re.search(r'<div class="fact-wide"><dt>Pay periods</dt>', home)
    assert re.search(
        r'<span class="action-unavailable"><button type="button" class="secondary" disabled '
        r'aria-describedby="why-1">Prepare an accrual</button><span class="help" id="why-1">'
        r"Unavailable: You may read pay records only\.</span></span>",
        home,
    )
    accrual = accrue(pay_world, 30_000)
    record = _page(crew.reader, f"/pay/accruals/{accrual.pk}/", "pay_accrual")
    assert re.search(r"<div><dt>Base amount</dt>", record)  # short: one column
    both = make_person(
        "syn-pay-maker-approver-ui", ["payroll.read", "payroll.write", "payroll.approve"],
        pay_world.at,
    )  # fmt: skip
    own = accruals.start_accrual(
        Authority(both, mfa_verified=True, at=pay_world.at),
        period_id=pay_world.november.pk,
        base=lcu(20_000),
        source_reference=f"SYN-SHEET-{random_tag()}",
    )
    approval = _page(
        signed_in(both, password, frozen_clock), f"/pay/approvals/?accrual={own.pk}", "pay_approval"
    )
    assert re.search(
        r'<span class="action-unavailable"><button type="button" class="secondary" disabled '
        r'aria-describedby="why-block-1">Approve and post</button><span class="help" '
        r'id="why-block-1">Unavailable: You prepared this accrual; another approver approves '
        r"it\.</span></span>",
        approval,
    )
    assert '<span class="muted">' not in approval and '<span class="muted">' not in home


def test_the_four_pay_pages_take_their_breadcrumbs_from_the_forest(
    pay_world: PayWorld, crew: Crew, password: str, frozen_clock: Clock
) -> None:
    """G08-26: UI-69, UI-70 and UI-72 take their trail from their forest nodes (the trail is the
    forest's breadcrumb through ``climbable`` and ends with the node's label); UI-71 climbs from
    Pay's forest trail instead, because in the menu it is a later step of UI-70, so the forest's
    own trail would name "Prepare a pay accrual" on a posted record, a page a reader cannot open.
    The trails equal the ones the pages wrote by hand before the nodes existed, every crumb link
    opens for the person who sees it, and People shows only to a holder of user.manage."""
    pay_world.fund(100_000)
    accrual = accrue(pay_world, 30_000)
    code = accrual.employee.staff_code
    reader = make_person(f"syn-pay-reader-crumbs-{random_tag()}", ["payroll.read"], pay_world.at)
    manager = make_person(
        f"syn-pay-manager-{random_tag()}",
        ["payroll.read", "payroll.write", "user.manage"],
        pay_world.at,
    )
    clients = {
        "maker": (crew.maker, pay_world.maker),
        "reader": (signed_in(reader, password, frozen_clock), reader),
        "payer": (crew.payer, pay_world.payer),
        "manager": (signed_in(manager, password, frozen_clock), manager),
    }
    pay_link = {"label": "Pay", "url": "/pay/"}
    people_link = {"label": "People", "url": "/people/"}
    record = f"/pay/accruals/{accrual.pk}/"
    staff = {"label": "Staff records and periods"}
    cases = [
        ("maker", "/pay/staff/", "UI-69", [pay_link, staff]),
        ("maker", "/pay/accruals/new/", "UI-70", [pay_link, {"label": "Prepare a pay accrual"}]),
        ("maker", record, "UI-71", [pay_link, {"label": f"{code} v1"}]),
        ("reader", record, "UI-71", [pay_link, {"label": f"{code} v1"}]),
        ("payer", record, "UI-71", [pay_link, {"label": f"{code} v1"}]),
        ("payer", "/pay/payments/new/", "UI-72", [pay_link, {"label": "Record a payment"}]),
        (
            "payer",
            f"/pay/payments/new/?accrual={accrual.pk}",
            "UI-72",
            [pay_link, {"label": "Record a payment"}],
        ),
        ("manager", "/pay/staff/", "UI-69", [people_link, pay_link, staff]),
    ]
    for who, address, node, trail in cases:
        client_, user = clients[who]
        capabilities = pay_world.authority(user).capabilities
        response = client_.get(address)
        assert response.status_code == 200, address
        crumbs = response.context["breadcrumb"]
        assert crumbs == trail, (who, address)
        if node == "UI-71":
            pay_trail = breadcrumb("UI-58", capabilities=capabilities)
            pay_trail[-1] = {**pay_trail[-1], "url": "/pay/"}
            assert crumbs == climbable(capabilities, [*pay_trail, crumbs[-1]]), (who, address)
            assert NODE["UI-70"].label not in [c["label"] for c in crumbs], (who, address)
        else:
            assert crumbs[-1]["label"] == NODE[node].label, (who, address)
            forest_trail = climbable(capabilities, breadcrumb(node, capabilities=capabilities))
            assert crumbs == forest_trail, (who, address)
        for crumb in crumbs[:-1]:
            assert client_.get(crumb["url"]).status_code == 200, (who, address, crumb)
    # The case the record branch exists for: a maker may open UI-70, so the forest's own trail
    # for UI-71 passes through "Prepare a pay accrual"; the record page's trail does not.
    maker_caps = pay_world.authority(pay_world.maker).capabilities
    assert NODE["UI-70"].label in [c["label"] for c in breadcrumb("UI-71", capabilities=maker_caps)]


def test_a_renamed_pay_node_renames_its_page_breadcrumb(
    pay_world: PayWorld, crew: Crew, monkeypatch: pytest.MonkeyPatch
) -> None:
    """G08-26, the proof that the trails come from the forest and not from labels the pages
    write themselves: renaming a node in ``NODE`` renames the crumb (Pay, UI-58, for every page;
    the page's own node for UI-69, UI-70 and UI-72), which a hand-written trail would not do."""
    pay_world.fund(100_000)
    accrual = accrue(pay_world, 30_000)
    for node in ("UI-58", "UI-69", "UI-70", "UI-72"):
        monkeypatch.setitem(NODE, node, dataclasses.replace(NODE[node], label=f"SYN {node}"))
    pages = [
        (crew.maker, "/pay/staff/", "SYN UI-69"),
        (crew.maker, "/pay/accruals/new/", "SYN UI-70"),
        (crew.reader, f"/pay/accruals/{accrual.pk}/", f"{accrual.employee.staff_code} v1"),
        (crew.payer, "/pay/payments/new/", "SYN UI-72"),
    ]
    for client_, address, last in pages:
        crumbs = client_.get(address).context["breadcrumb"]
        assert crumbs == [{"label": "SYN UI-58", "url": "/pay/"}, {"label": last}], address
