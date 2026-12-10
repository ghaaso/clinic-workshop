#!/usr/bin/env python3
"""Synthetic-world builder for the staging rig (every name starts SYN; nothing here is real).

Run on the VM as the unprivileged ``clinic`` user with the production environment loaded:

    clinic-python /opt/clinic-rig/deploy/world/seed_world.py \
        [--layers identity,catalogue,purchasing,stock,issues,finance] \
        [--size small|load] [--logins-out PATH] [--reissue-logins]

It calls ``django.setup()`` itself (``DJANGO_SETTINGS_MODULE`` defaults to
``clinic.settings.production``; an already-set value is honoured, e.g. ``clinic.settings.dev``
on a developer machine) and works only through the application's own services, as the runtime
database role: no raw SQL, no migrator alias, no direct model writes except the application's
own commands. Accounts follow ``bootstrap_access`` semantics (``console_bootstrap``), then
complete the first sign-in the way the person would: the one-time password is replaced by
``services.change_password`` and the second step is enrolled with ``begin_mfa_enrolment`` and
``confirm_mfa_enrolment`` (the functions behind the MFA setup view). No production check is
weakened. Passwords are random and exist only in the ``--logins-out`` JSON (mode 0600).

Layers are feature-detected, so the script can seed an older commit of the application: a layer
whose modules or functions do not exist is skipped and the reason is printed. Every step looks
before it creates, and every posting uses a deterministic idempotency key, so a second run finds
the world, creates nothing and exits 0.
"""

from __future__ import annotations

import argparse
import importlib
import importlib.util
import json
import os
import secrets
import sys
import traceback
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
LAYERS = ("identity", "catalogue", "purchasing", "stock", "issues", "finance", "pay", "volume")
DEPENDS = {
    "catalogue": ("identity",),
    "purchasing": ("identity", "catalogue"),
    "stock": ("identity", "catalogue"),
    "issues": ("identity", "catalogue", "stock"),
    "finance": ("identity",),
    "pay": ("identity", "finance"),
    "volume": ("identity", "catalogue", "finance"),
}
KEY_SPACE = uuid.UUID("5e7d0a7e-0c1f-4a43-9a52-53796e2d7269")  # fixed: keys repeat across runs
LOAD_CLERKS = 12
LOAD_ITEMS = 40
LOAD_BATCHES_PER_ITEM = 10
LOAD_QUANTITY = "50000"
LOAD_LINES_PER_DELIVERY = 20
LOAD_OPENING_CASH = "100000.00"
SKIPPED = "skipped"


def bootstrap_django() -> None:
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "clinic.settings.production")
    if importlib.util.find_spec("clinic") is None:
        sys.path.insert(0, str(ROOT / "src"))
    import django

    django.setup()


# --- feature detection ------------------------------------------------------------------------


def missing(module: str, *names: str) -> str | None:
    """Why ``module`` (or one of its ``names``) cannot be used, or None when it can."""
    try:
        loaded = importlib.import_module(module)
    except Exception as error:
        return f"{module} is not available ({type(error).__name__}: {error})"
    absent = [name for name in names if not hasattr(loaded, name)]
    return f"{module} lacks {', '.join(absent)}" if absent else None


def first_reason(*checks: str | None) -> str | None:
    return next((check for check in checks if check), None)


# --- bookkeeping ------------------------------------------------------------------------------


@dataclass
class Tally:
    created: dict[str, int] = field(default_factory=dict)
    existing: dict[str, int] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)

    def made(self, kind: str, count: int = 1) -> None:
        self.created[kind] = self.created.get(kind, 0) + count

    def found(self, kind: str, count: int = 1) -> None:
        self.existing[kind] = self.existing.get(kind, 0) + count

    def note(self, text: str) -> None:
        self.notes.append(text)


@dataclass
class Run:
    size: str
    logins: dict[str, dict[str, Any]]
    reissue: bool
    today: date
    credentials_changed: bool = False

    def key(self, name: str) -> uuid.UUID:
        return uuid.uuid5(KEY_SPACE, name)

    def authority(self, username: str) -> Any:
        """The person as in a signed-in session: MFA counts when the account has enrolled."""
        from clinic.identity.models import User
        from clinic.identity.permissions import Authority
        from clinic.shared import clock

        user = User.objects.filter(username=username).first()
        if user is None:
            raise LookupError(f"{username} does not exist; run the identity layer first")
        return Authority(user, mfa_verified=user.mfa_enrolled, at=clock.now())

    def context(self, username: str, tag: str) -> Any:
        from clinic.operations.kernel import CommandContext

        return CommandContext(self.authority(username), request_id=f"syn-seed-{tag}"[:64])


# --- identity ---------------------------------------------------------------------------------

ORDINARY_STOCK = (
    "catalogue.read",
    "catalogue.edit",
    "stock.read",
    "issue.create",
    "issue.post",
    "receipt.create",
    "receipt.post",
    "receipt.verify",
    "reference.record",
    "report.stock",
    "supplier.read",
    "count.capture",
    "order.line.update",
    "case.notify",
)


@dataclass(frozen=True)
class Persona:
    username: str
    full_name: str
    capabilities: tuple[str, ...]
    mfa: bool
    purpose: str


def personas(registry: Any, size: str) -> list[Persona]:
    everything = tuple(sorted(registry.CAPABILITIES))
    people = [
        Persona(
            "syn-owner",
            "SYN Owner",
            everything,
            True,
            "Every capability: opens every built screen (People, Settings, History, Money, "
            "Purchases, Stock). Password and authenticator are already set up.",
        ),
        Persona(
            "syn-doctor",
            "SYN Doctor",
            (
                "purchase.approve",
                "receipt.verify",
                "supplier.read",
                "catalogue.read",
                "stock.read",
                "count.capture",
                "report.stock",
                "report.finance",
                "audit.read",
                "invoice.post",
                "credit.post",
            ),
            True,
            "Purchase approver and reviewer: approval record, reports, History.",
        ),
        Persona(
            "syn-buyer",
            "SYN Buyer",
            (
                "purchase.request",
                "order.line.update",
                "supplier.read",
                "catalogue.read",
                "stock.read",
            ),
            True,
            "Raises purchase requests; MFA enrolled because recording an approval needs it.",
        ),
        Persona(
            "syn-cashier",
            "SYN Cashier",
            (
                "catalogue.read",
                "supplier.read",
                "expense.post",
                "money.receive",
                "money.pay",
                "cash.close",
                "report.finance",
            ),
            True,
            "Till work: expense, cash receipt, transfer, cash close (privileged: needs MFA).",
        ),
        Persona(
            "syn-finance",
            "SYN Finance",
            (
                "catalogue.read",
                "supplier.read",
                "invoice.post",
                "credit.post",
                "money.pay",
                "money.receive",
                "expense.post",
                "cash.close",
                "cash.full",
                "report.finance",
                "audit.read",
                "data.export",
            ),
            True,
            "Reviews cash closes (a second person), sees the salary-paying account, exports.",
        ),
        Persona(
            "syn-reader",
            "SYN Reader",
            ("catalogue.read", "stock.read", "supplier.read", "report.stock"),
            False,
            "Read-only; no MFA. Screens needing more must answer 'cannot perform or view'.",
        ),
    ]
    people.extend(
        [
            Persona(
                "syn-pay-maker",
                "SYN Pay Maker",
                ("payroll.read", "payroll.write"),
                True,
                "Prepares pay accruals (restricted). Sees staff records and pay drafts.",
            ),
            Persona(
                "syn-pay-approver",
                "SYN Pay Approver",
                ("payroll.read", "payroll.approve"),
                True,
                "Approves pay accruals prepared by another person (restricted).",
            ),
            Persona(
                "syn-pay-payer",
                "SYN Pay Payer",
                ("payroll.read", "payroll.pay", "cash.full"),
                True,
                "Records salary payments from the salary-paying account (restricted).",
            ),
            Persona(
                "syn-maintainer",
                "SYN Maintainer",
                ("system.deploy", "system.backup", "system.recover", "audit.read"),
                True,
                "System maintenance powers only: no pay, no money, History alone.",
            ),
        ]
    )
    for number in (1, 2, 3):
        people.append(
            Persona(
                f"syn-clerk-{number}",
                f"SYN Clerk {number}",
                ORDINARY_STOCK,
                False,
                "Counter and stock clerk: catalogue, receiving, verifying another clerk's "
                "receipt, issuing. Ordinary capabilities only, so no MFA.",
            )
        )
    if size == "load":
        for number in range(1, LOAD_CLERKS + 1):
            people.append(
                Persona(
                    f"syn-load-{number:02d}",
                    f"SYN Load {number:02d}",
                    (
                        *ORDINARY_STOCK,
                        "expense.post",
                        "money.receive",
                        "money.pay",
                        "cash.close",
                    ),
                    True,
                    "Load-drill clerk with its own till. Expense, cash receipt and cash close "
                    "are privileged in this application, so the account has MFA; the load "
                    "test computes the code from the secret.",
                )
            )
    return people


def _complete_first_sign_in(
    user: Any, temporary: str, password: str, mfa: bool
) -> tuple[str | None, list[str]]:
    """What the person does at first sign-in, through the identity module's own functions."""
    from clinic.identity import services, totp
    from clinic.shared import clock

    services.change_password(user, temporary, password)
    user.refresh_from_db()
    if not mfa:
        return None, []
    secret = services.begin_mfa_enrolment(user, mfa_verified=False)
    codes = services.confirm_mfa_enrolment(user, totp.code_for(secret, totp.step_at(clock.now())))
    user.refresh_from_db()
    return secret, list(codes)


def seed_identity(run: Run) -> Tally:
    from clinic.identity import capabilities as registry
    from clinic.identity import services
    from clinic.identity.models import CapabilityGrant, User
    from clinic.identity.permissions import effective_capabilities
    from clinic.shared import clock
    from clinic.shared.errors import ClinicError

    tally = Tally()
    reason = "synthetic staging rig world"
    people = personas(registry, run.size)
    owner_wanted = next(person for person in people if person.username == "syn-owner")

    def held(user: Any, name: str) -> bool:
        return (
            CapabilityGrant.objects.filter(user=user, capability_id=name, revoked_at__isnull=True)
            .exclude(effective_until__lte=clock.now())
            .exists()
        )

    def ensure_user(person: Persona) -> tuple[Any, bool]:
        """The account, with credentials freshly issued when it is new, unfinished or reissued."""
        user = User.objects.filter(username=person.username).first()
        password = secrets.token_urlsafe(18)
        if user is None:
            user, temporary = services.console_bootstrap(
                person.username, person.full_name, [], reason=reason
            )
            tally.made("account")
        else:
            unfinished = user.must_change_password or (person.mfa and not user.mfa_enrolled)
            if not unfinished and not run.reissue:
                tally.found("account")
                return user, False
            user, temporary = services.console_reset_password(
                person.username, reason="synthetic staging rig: reissue logins"
            )
            if user.mfa_enrolled:
                services.console_reset_mfa(
                    person.username, reason="synthetic staging rig: reissue logins"
                )
                user.refresh_from_db()
            tally.made("credential reissue")
        secret, codes = _complete_first_sign_in(user, str(temporary), password, person.mfa)
        run.logins[person.username] = {
            "username": person.username,
            "full_name": person.full_name,
            "password": password,
            "totp_secret": secret,
            "recovery_codes": codes,
            "purpose": person.purpose,
        }
        run.credentials_changed = True
        return user, True

    def grant_all(person: Persona, user: Any, owner: Any | None) -> None:
        wanted = [name for name in person.capabilities if registry.is_known(name)]
        dropped = [name for name in person.capabilities if not registry.is_known(name)]
        if dropped:
            tally.note(f"{person.username}: capabilities unknown to this commit: {dropped}")
        ordinary = [n for n in wanted if registry.level_of(n) is registry.Level.ORDINARY]
        privileged = [n for n in wanted if n not in ordinary]
        # Ordinary access goes through the application's own grant path, made by the owner.
        for name in ordinary:
            if held(user, name):
                continue
            if owner is None or user.pk == owner.user.pk:
                services.console_bootstrap(person.username, person.full_name, [name], reason=reason)
            else:
                try:
                    services.grant_capability(owner, grantee=user, capability=name, reason=reason)
                except ClinicError:
                    services.console_bootstrap(
                        person.username, person.full_name, [name], reason=reason
                    )
            tally.made("grant")
        # Privileged and restricted access is the console bootstrap path (reviewed on creation).
        todo = [name for name in privileged if not held(user, name)]
        if todo:
            services.console_bootstrap(person.username, person.full_name, todo, reason=reason)
            tally.made("grant", len(todo))

    # The owner first (so the others' ordinary grants are made through the application path).
    owner_user, _ = ensure_user(owner_wanted)
    grant_all(owner_wanted, owner_user, None)
    owner_authority = run.authority("syn-owner")
    for person in people:
        if person.username == "syn-owner":
            continue
        user, _ = ensure_user(person)
        grant_all(person, user, owner_authority)
    for person in people:
        user = User.objects.get(username=person.username)
        entry = run.logins.setdefault(
            person.username,
            {
                "username": person.username,
                "full_name": person.full_name,
                "password": None,
                "totp_secret": None,
                "recovery_codes": [],
                "purpose": person.purpose,
                "note": "account exists but its password was not recorded; "
                "run again with --reissue-logins",
            },
        )
        entry["capabilities"] = sorted(
            effective_capabilities(user, mfa_verified=bool(user.mfa_enrolled), at=clock.now())
        )
        entry["mfa_enrolled"] = bool(user.mfa_enrolled)
    return tally


# --- catalogue --------------------------------------------------------------------------------

SMALL_ITEMS = (
    # sku, name, strength, form, base unit, ((pack, units per pack), ...)
    (
        "SYN-W-001",
        "SYN Paracetamol",
        "500 mg",
        "tablet",
        "tablet",
        (("strip", "10"), ("box", "100")),
    ),
    (
        "SYN-W-002",
        "SYN Amoxicillin",
        "250 mg",
        "capsule",
        "capsule",
        (("strip", "10"), ("box", "100")),
    ),
    ("SYN-W-003", "SYN Ibuprofen", "400 mg", "tablet", "tablet", (("strip", "10"),)),
    ("SYN-W-004", "SYN Oral Rehydration Salts", "20.5 g", "sachet", "sachet", (("box", "25"),)),
    ("SYN-W-005", "SYN Cough Syrup", "100 ml", "syrup", "bottle", (("carton", "12"),)),
    ("SYN-W-006", "SYN Normal Saline", "0.9% 500 ml", "infusion", "bag", (("box", "20"),)),
    ("SYN-W-007", "SYN Gauze Swab", "10 cm", "dressing", "piece", (("pack", "100"),)),
    ("SYN-W-008", "SYN Salbutamol", "100 mcg", "inhaler", "inhaler", (("box", "10"),)),
)


def seed_catalogue(run: Run) -> Tally:
    from clinic.catalogue import services as catalogue
    from clinic.catalogue.models import Item
    from clinic.inventory import services as inventory
    from clinic.inventory.models import Batch
    from clinic.operations import config
    from clinic.shared import clock

    tally = Tally()
    owner = run.authority("syn-owner")
    start = date(2026, 1, 1)
    if hasattr(config, "rename_clinic") and config.current().clinic_name == getattr(
        config, "SYNTHETIC_CLINIC_NAME", ""
    ):
        config.rename_clinic(owner, "SYN Rig Clinic")
        tally.made("clinic name")
    if inventory.pharmacy_location() is None:
        inventory.configure_pharmacy_location(owner, code="SYN-PHARM", name="SYN Pharmacy")
        tally.made("location")
    else:
        tally.found("location")

    def ensure_item(
        sku: str, name: str, strength: str, form: str, unit: str, packs: tuple[tuple[str, str], ...]
    ) -> Any:
        item = Item.objects.filter(sku=sku).first()
        if item is not None:
            tally.found("item")
            return item
        first = packs[0] if packs else ("", "")
        item = catalogue.create_item(
            owner,
            sku=sku,
            display_name=name,
            strength_text=strength,
            dosage_form=form,
            base_unit=unit,
            quantum="1",
            pack_label=first[0],
            units_per_pack=first[1],
            effective_from=start,
        )
        for label, per in packs[1:]:
            catalogue.add_pack_version(
                owner, item, pack_label=label, units_per_pack=per, effective_from=start
            )
        tally.made("item")
        return item

    for sku, name, strength, form, unit, packs in SMALL_ITEMS:
        ensure_item(sku, name, strength, form, unit, packs)
    # Registered batches with no stock yet: one verified, one unverified (no expiry printed).
    today = clock.local_date()
    for sku, lot, expiry, precision in (
        ("SYN-W-003", "SYN-W-REG-1", today + timedelta(days=540), "day"),
        ("SYN-W-004", "SYN-W-REG-2", None, "unknown"),
    ):
        item = Item.objects.get(sku=sku)
        if Batch.objects.filter(item=item, lot=lot).exists():
            tally.found("batch")
            continue
        inventory.register_batch(
            owner, item, lot=lot, expiry_date=expiry, expiry_precision=precision
        )
        tally.made("batch")
    if run.size == "load":
        for number in range(1, LOAD_ITEMS + 1):
            ensure_item(
                f"SYN-L-{number:03d}",
                f"SYN Load Item {number:03d}",
                "10 mg",
                "tablet",
                "tablet",
                (("strip", "10"),),
            )
    return tally


# --- purchasing -------------------------------------------------------------------------------

SUPPLIERS = ("SYN Rig Supplier A", "SYN Rig Supplier B", "SYN Rig Supplier C")


def ensure_supplier(run: Run, tally: Tally, name: str) -> Any:
    from clinic.purchasing import orders
    from clinic.purchasing.models import Supplier

    supplier = Supplier.objects.filter(name=name).first()
    if supplier is not None:
        tally.found("supplier")
        return supplier
    supplier = orders.create_supplier(
        run.authority("syn-buyer"),
        name=name,
        contact="SYN contact 0300-0000000",
        usual_order_days="Monday",
        usual_delivery_days="Wednesday",
        order_channel="by phone to SYN sales representative",
    )
    tally.made("supplier")
    return supplier


def ensure_order(
    run: Run, tally: Tally, marker: str, supplier: Any, lines: list[Any], stop: str
) -> Any:
    """A purchase request carried to ``stop`` (draft, approval_requested or ordered). State
    driven: a request left half way by an earlier failed run is continued, not repeated."""
    from clinic.purchasing import orders
    from clinic.purchasing.models import PurchaseOrder

    stages = ("draft", "approval_requested", "approved", "ordered")
    order = PurchaseOrder.objects.filter(note=marker).first()
    if order is None:
        order = orders.create_order(run.authority("syn-buyer"), supplier=supplier, note=marker)
        tally.made("purchase request")
        for item, quantity in lines:
            orders.add_line(
                run.authority("syn-buyer"),
                order.pk,
                order.version,
                item=item,
                conversion=None,
                quantity=quantity,
            )
            order.refresh_from_db()
    else:
        tally.found("purchase request")
    while stages.index(order.status) < stages.index(stop):
        buyer = run.authority("syn-buyer")
        if order.status == "draft":
            order = orders.request_approval(buyer, order.pk, order.version)
        elif order.status == "approval_requested":
            order = orders.record_verbal_approval(
                buyer,
                order.pk,
                order.version,
                approver=run.authority("syn-doctor").user,
                method="verbal_in_person",
                given_at=buyer.at,
                note="SYN approval given at the desk",
            )
        else:
            order = orders.mark_ordered(buyer, order.pk, order.version, reference="SYN-CALL-1")
    return order


def seed_purchasing(run: Run) -> Tally:
    from clinic.catalogue.models import Item
    from clinic.purchasing import orders

    tally = Tally()
    suppliers = [ensure_supplier(run, tally, name) for name in SUPPLIERS]
    items = {sku: Item.objects.filter(sku=sku).first() for sku, *_ in SMALL_ITEMS}
    absent = [sku for sku, item in items.items() if item is None]
    if absent:
        raise LookupError(f"catalogue items missing ({absent}); run the catalogue layer first")
    if not suppliers[0].policies.exists():
        orders.record_return_policy(
            run.authority("syn-owner"),
            suppliers[0],
            status="confirmed",
            effective_from=date(2026, 1, 1),
            duration_days=90,
            eligible_items="SYN: expired items, counted from delivery",
            evidence="SYN rig note, not a clinic fact",
        )
        tally.made("return policy")
    if not suppliers[1].policies.exists():
        orders.record_return_policy(
            run.authority("syn-owner"),
            suppliers[1],
            status="unknown",
            effective_from=date(2026, 1, 1),
        )
        tally.made("return policy")
    order_a = ensure_order(
        run,
        tally,
        "SYN-W-PR-A",
        suppliers[0],
        [(items["SYN-W-001"], "400"), (items["SYN-W-002"], "300")],
        "ordered",
    )
    ensure_order(
        run,
        tally,
        "SYN-W-PR-B",
        suppliers[1],
        [(items["SYN-W-005"], "24"), (items["SYN-W-006"], "40")],
        "approval_requested",
    )
    ensure_order(run, tally, "SYN-W-PR-C", suppliers[2], [(items["SYN-W-007"], "500")], "draft")
    # A delivery against order A, saved by clerk 1 and left awaiting verification.
    line_a = order_a.lines.order_by("line_no").first()
    delivery = Spec(
        supplier=suppliers[0],
        reference="SYN-W-DN-A1",
        lines=[
            LineSpec(
                items["SYN-W-001"], None, "150", "150", "0", "SYN-W-L-A1", 400, order_line=line_a
            )
        ],
        order=order_a,
    )
    ensure_delivery(run, tally, delivery, receiver="syn-clerk-1", verifier=None)
    return tally


# --- receiving helpers (used by the purchasing and stock layers) ------------------------------


@dataclass
class LineSpec:
    item: Any
    pack: str | None
    offered: str
    accepted: str
    rejected: str
    lot: str
    expiry_days: int | None
    precision: str = "day"
    reason: str = ""
    custody: str = ""
    order_line: Any = None


@dataclass
class Spec:
    supplier: Any
    reference: str
    lines: list[LineSpec]
    order: Any = None
    days_ago: int = 3


def ensure_delivery(
    run: Run, tally: Tally, spec: Spec, *, receiver: str, verifier: str | None
) -> Any:
    """A delivery check saved by ``receiver`` and, when ``verifier`` is named, verified and
    posted by that other person. Finds an existing check by supplier and reference first."""
    from clinic.purchasing import posting, receiving
    from clinic.purchasing.models import DeliveryCheck, reference_key
    from clinic.shared import clock

    check = (
        DeliveryCheck.objects.filter(
            supplier=spec.supplier, delivery_reference_key=reference_key(spec.reference)
        )
        .exclude(status="abandoned")
        .first()
    )
    if check is not None and check.status == "draft" and check.submitted_at is None:
        receiving.abandon(
            run.authority(receiver), check.pk, check.version, reason="synthetic seed retry"
        )
        check = None
    if check is None:
        today = clock.local_date()
        actor = run.authority(receiver)
        check = receiving.start(
            actor,
            supplier=spec.supplier,
            delivery_date=today - timedelta(days=spec.days_ago),
            delivery_reference=spec.reference,
            purchase_order=spec.order,
        )
        for line in spec.lines:
            pack = line.item.conversions.filter(unit_label=line.pack).first() if line.pack else None
            added = receiving.add_line(
                run.authority(receiver),
                check.pk,
                check.version,
                item=line.item,
                conversion=pack,
                order_line=line.order_line,
            )
            check.refresh_from_db()
            receiving.set_quantities(
                run.authority(receiver),
                check.pk,
                check.version,
                line_id=added.pk,
                offered=line.offered,
                accepted=line.accepted,
                rejected=line.rejected,
                rejected_reason=line.reason,
            )
            check.refresh_from_db()
            expiry = None if line.expiry_days is None else today + timedelta(days=line.expiry_days)
            receiving.set_batch(
                run.authority(receiver),
                check.pk,
                check.version,
                line_id=added.pk,
                lot=line.lot,
                expiry_date=expiry,
                expiry_precision="unknown" if expiry is None else line.precision,
                rejected_custody=line.custody,
            )
            check.refresh_from_db()
        check = receiving.submit(run.authority(receiver), check.pk, check.version)
        tally.made("delivery check")
    else:
        tally.found("delivery check")
    check.refresh_from_db()
    if verifier is not None and check.status == "draft" and check.submitted_at is not None:
        posting.verify_and_post(
            run.context(verifier, f"verify-{spec.reference}"),
            key=run.key(f"verify:{spec.reference}"),
            check_id=check.pk,
            version=check.version,
        )
        tally.made("posted receipt")
    elif verifier is not None:
        tally.found("posted receipt")
    return check


# --- stock ------------------------------------------------------------------------------------


def seed_stock(run: Run) -> Tally:
    from clinic.catalogue.models import Item

    tally = Tally()
    items = {sku: Item.objects.filter(sku=sku).first() for sku, *_ in SMALL_ITEMS}
    absent = [sku for sku, item in items.items() if item is None]
    if absent:
        raise LookupError(f"catalogue items missing ({absent}); run the catalogue layer first")
    supplier_a = ensure_supplier(run, tally, SUPPLIERS[0])
    supplier_b = ensure_supplier(run, tally, SUPPLIERS[1])
    # Delivery 1: three ordinary lines and one partly rejected line (clerk 1 receives, 2 verifies).
    ensure_delivery(
        run,
        tally,
        Spec(
            supplier_a,
            "SYN-W-DN-1",
            [
                LineSpec(items["SYN-W-001"], "box", "20", "20", "0", "SYN-W-L1", 540),
                LineSpec(
                    items["SYN-W-002"],
                    "strip",
                    "100",
                    "92",
                    "8",
                    "SYN-W-L2",
                    420,
                    reason="damaged_on_arrival",
                    custody="held_at_clinic",
                ),
                LineSpec(items["SYN-W-003"], "strip", "80", "80", "0", "SYN-W-L3", 25),
                LineSpec(items["SYN-W-004"], "box", "6", "6", "0", "SYN-W-L4", -20),
            ],
        ),
        receiver="syn-clerk-1",
        verifier="syn-clerk-2",
    )
    # Delivery 2: no lot printed (goes to HOLD), a month-only expiry, base-unit lines.
    ensure_delivery(
        run,
        tally,
        Spec(
            supplier_b,
            "SYN-W-DN-2",
            [
                LineSpec(items["SYN-W-005"], "carton", "5", "5", "0", "", 365),
                LineSpec(
                    items["SYN-W-006"], "box", "10", "10", "0", "SYN-W-L6", 300, precision="month"
                ),
                LineSpec(items["SYN-W-007"], None, "2000", "2000", "0", "SYN-W-L7", 900),
                LineSpec(items["SYN-W-008"], "box", "12", "12", "0", "SYN-W-L8", 700),
            ],
            days_ago=2,
        ),
        receiver="syn-clerk-3",
        verifier="syn-clerk-1",
    )
    if run.size == "load":
        seed_bulk_stock(run, tally, supplier_a)
    return tally


def seed_bulk_stock(run: Run, tally: Tally, supplier: Any) -> None:
    """Several hundred batches with large quantities, received and verified by two clerks."""
    from clinic.catalogue.models import Item

    lines: list[LineSpec] = []
    for number in range(1, LOAD_ITEMS + 1):
        item = Item.objects.filter(sku=f"SYN-L-{number:03d}").first()
        if item is None:
            raise LookupError("load items missing; run the catalogue layer with --size load")
        for batch in range(1, LOAD_BATCHES_PER_ITEM + 1):
            lines.append(
                LineSpec(
                    item,
                    None,
                    LOAD_QUANTITY,
                    LOAD_QUANTITY,
                    "0",
                    f"SYN-L-{number:03d}-{batch:02d}",
                    400 + batch * 30,
                )
            )
    chunks = [
        lines[start : start + LOAD_LINES_PER_DELIVERY]
        for start in range(0, len(lines), LOAD_LINES_PER_DELIVERY)
    ]
    for index, chunk in enumerate(chunks, start=1):
        ensure_delivery(
            run,
            tally,
            Spec(supplier, f"SYN-L-DN-{index:03d}", chunk, days_ago=1),
            receiver="syn-clerk-1",
            verifier="syn-clerk-2",
        )


# --- issues -----------------------------------------------------------------------------------


def seed_issues(run: Run) -> Tally:
    """A few issues from the pharmacy by clerk 1, through the application's own draft and post."""
    from clinic.catalogue.models import Item
    from clinic.issuing import issues
    from clinic.issuing.models import IssueDraft
    from clinic.operations.models import OperationRecord

    tally = Tally()
    plan = (
        ("SYN-W-001", "12", {"purpose": "dispense", "pending_reason": "bill_later"}),
        ("SYN-W-003", "6", {"purpose": "dispense", "pending_reason": "unknown"}),
        ("SYN-W-007", "40", {"purpose": "clinic_use", "purpose_note": "SYN dressing stock"}),
    )
    for index, (sku, quantity, reference) in enumerate(plan, start=1):
        marker = f"SYN-W-ISS-{index}"
        key = run.key(f"issue:{marker}")
        if OperationRecord.objects.filter(pk=key).exists():
            tally.found("issue")
            continue
        item = Item.objects.get(sku=sku)
        clerk = run.authority("syn-clerk-1")
        # A draft left by an earlier failed run is reused rather than repeated.
        draft = IssueDraft.objects.filter(
            created_by=clerk.user, item=item, status="draft", purpose=""
        ).first() or issues.start(clerk, item=item, conversion=None, quantity=quantity)
        context = run.context("syn-clerk-1", marker)
        issues.post(
            context,
            key=key,
            draft_id=draft.pk,
            version=draft.version,
            occurred_at=context.at,
            **reference,
        )
        tally.made("issue")
    return tally


# --- finance ----------------------------------------------------------------------------------


def seed_finance(run: Run) -> Tally:
    from decimal import Decimal

    from django.conf import settings

    from clinic.finance import cash, ledger
    from clinic.finance.models import Account, CashAccount, CashClose, ExpenseCategory
    from clinic.shared import clock
    from clinic.shared.money import Money

    tally = Tally()
    owner = run.authority("syn-owner")
    currency = ledger.ledger_currency()
    exponent = settings.CLINIC_CURRENCY.exponent

    def money(amount: str) -> Money:
        return Money(int(Decimal(amount).scaleb(exponent)), currency)

    def ensure_account(code: str, name: str, category: str) -> Any:
        account = Account.objects.filter(code=code).first()
        if account is None:
            account = ledger.create_account(owner, code=code, name=name, category=category)
            tally.made("ledger account")
        else:
            tally.found("ledger account")
        return account

    def ensure_cash(code: str, name: str, kind: str, pays_salaries: bool = False) -> Any:
        account = Account.objects.filter(code=code).first()
        existing = CashAccount.objects.filter(account=account).first() if account else None
        if existing is not None:
            tally.found("cash account")
            return existing
        tally.made("cash account")
        return cash.open_cash_account(
            owner, code=code, name=name, kind=kind, pays_salaries=pays_salaries
        )

    # The four control accounts every cash command needs: exactly one active ordinary each.
    for category in (
        "expense_payable",
        "sales_receipt_control",
        "unclassified_receipt_control",
        "correction_control",
    ):
        if Account.objects.filter(category=category, is_active=True, restricted=False).exists():
            tally.found("control account")
        else:
            ensure_account(f"SYN-W-{category}"[:32], f"SYN {category.replace('_', ' ')}", category)
            tally.made("control account")
    opex = ensure_account("SYN-W-OPEX", "SYN Operating expense", "operating_expense")
    categories = {}
    for code, name in (
        ("SYN-W-UTIL", "SYN Utilities"),
        ("SYN-W-CLEAN", "SYN Cleaning"),
        ("SYN-W-REPAIR", "SYN Repairs"),
    ):
        found = ExpenseCategory.objects.filter(code=code).first()
        if found is None:
            found = cash.add_expense_category(owner, code=code, name=name, expense_account=opex)
            tally.made("expense category")
        else:
            tally.found("expense category")
        categories[code] = found
    till = ensure_cash("SYN-W-TILL-1", "SYN Front Till", "till")
    bank = ensure_cash("SYN-W-BANK-1", "SYN Bank Main", "bank")
    ensure_cash("SYN-W-PAY-1", "SYN Pay Account", "bank", pays_salaries=True)
    load_tills = []
    if run.size == "load":
        for number in range(1, LOAD_CLERKS + 1):
            load_tills.append(
                ensure_cash(f"SYN-L-TILL-{number:02d}", f"SYN Load Till {number:02d}", "till")
            )

    def post(name: str, user: str, command: Callable[..., Any], **arguments: Any) -> None:
        """One idempotent posting: the key is fixed by the step name, so a rerun replays."""
        from clinic.operations.models import OperationRecord

        key = run.key(f"finance:{name}")
        if OperationRecord.objects.filter(pk=key).exists():
            tally.found("posting")
            return
        command(run.context(user, name), key=key, **arguments)
        tally.made("posting")

    today = clock.local_date()
    post(
        "receipt-sale-1",
        "syn-cashier",
        cash.receive_cash,
        cash_account_id=till.pk,
        amount=money("12500.00"),
        reference_source="bill_book",
        reference="SYN-BOOK-1 / 0001",
        received_date=today,
    )
    post(
        "receipt-sale-2",
        "syn-cashier",
        cash.receive_cash,
        cash_account_id=till.pk,
        amount=money("8400.00"),
        reference_source="bill_book",
        reference="SYN-BOOK-1 / 0002",
        received_date=today,
    )
    post(
        "receipt-unclassified",
        "syn-cashier",
        cash.receive_cash,
        cash_account_id=till.pk,
        amount=money("1500.00"),
        received_date=today,
    )
    post(
        "receipt-bank",
        "syn-finance",
        cash.receive_cash,
        cash_account_id=bank.pk,
        amount=money("250000.00"),
        reference_source="external_system",
        reference="SYN-PE-0001",
        received_date=today,
    )
    post(
        "expense-accrued",
        "syn-cashier",
        cash.post_expense,
        expense=cash.ExpenseInput(
            categories["SYN-W-UTIL"].pk,
            "SYN Power Company",
            money("4200.00"),
            due_date=today + timedelta(days=10),
        ),
    )
    post(
        "expense-paid",
        "syn-cashier",
        cash.post_expense,
        expense=cash.ExpenseInput(categories["SYN-W-CLEAN"].pk, "SYN Cleaner", money("1800.00")),
        pay_from=till.pk,
    )
    post(
        "transfer-1",
        "syn-finance",
        cash.transfer_cash,
        source_id=bank.pk,
        target_id=till.pk,
        amount=money("5000.00"),
        transfer_date=today,
    )
    for number, load_till in enumerate(load_tills, start=1):
        post(
            f"receipt-load-{number:02d}",
            "syn-cashier",
            cash.receive_cash,
            cash_account_id=load_till.pk,
            amount=money(LOAD_OPENING_CASH),
            reference_source="bill_book",
            reference=f"SYN-LOAD-BOOK / {number:04d}",
            received_date=today,
        )
    # A recorded and reviewed close of the front till; a bank close left awaiting review.
    post(
        "close-till",
        "syn-cashier",
        cash.record_cash_close,
        cash_account_id=till.pk,
        cutoff_date=today,
        counted=money("24900.00"),
        evidence="SYN-COUNT-SHEET-1",
    )
    close = CashClose.objects.filter(cash_account=till).order_by("cutoff_date").first()
    if close is not None:
        post(
            "review-till",
            "syn-finance",
            cash.review_cash_close,
            close_id=close.pk,
            note="SYN review: counted against the journal",
        )
    post(
        "close-bank",
        "syn-cashier",
        cash.record_cash_close,
        cash_account_id=bank.pk,
        cutoff_date=today,
        counted=money("250000.00"),
        evidence="SYN-STATEMENT-1",
    )
    return tally


# --- pay (restricted) --------------------------------------------------------------------------


def seed_pay(run: Run) -> Tally:
    """Restricted payroll data so the security probe has something to withhold: two staff records,
    the restricted accounts, a funded salary-paying account, one approved accrual and a payment."""
    from datetime import date as _date
    from decimal import Decimal

    from django.conf import settings

    from clinic.finance import cash, ledger
    from clinic.finance.models import CashAccount
    from clinic.people import accruals, payments, staff
    from clinic.people.models import Employee, PayAccrual, PayPeriod
    from clinic.shared import clock
    from clinic.shared.money import Money

    tally = Tally()
    currency = ledger.ledger_currency()
    exponent = settings.CLINIC_CURRENCY.exponent

    def money(amount: str) -> Money:
        return Money(int(Decimal(amount).scaleb(exponent)), currency)

    today = clock.local_date()
    accruals.configure_payroll_accounts(run.authority("syn-owner"))
    maker = run.authority("syn-pay-maker")
    employees = []
    for code, label in (("SYN-EMP-W-A", "SYN Staff W-A"), ("SYN-EMP-W-B", "SYN Staff W-B")):
        found = Employee.objects.filter(staff_code=code).first()
        if found is None:
            found = staff.create_employee(maker, staff_code=code, label=label)
            tally.made("staff record")
        else:
            tally.found("staff record")
        employees.append(found)
    employee = employees[0]
    period = PayPeriod.objects.filter(employee=employee).first()
    if period is None:
        period = staff.add_period(
            maker, employee_id=employee.pk, start=_date(today.year, today.month, 1), end=today
        )
        tally.made("pay period")
    salary = CashAccount.objects.filter(account__code="SYN-W-PAY-1").first()
    if salary is None:
        raise LookupError("the salary-paying account is missing; run the finance layer first")

    def post(name: str, user: str, command: Any, **arguments: Any) -> None:
        from clinic.operations.models import OperationRecord

        key = run.key(f"pay:{name}")
        if OperationRecord.objects.filter(pk=key).exists():
            tally.found("posting")
            return
        command(run.context(user, name), key=key, **arguments)
        tally.made("posting")

    post(
        "fund-salary",
        "syn-finance",
        cash.receive_cash,
        cash_account_id=salary.pk,
        amount=money("99999.00"),
        reference_source="external_system",
        reference="SYN-PAY-FUND-1",
        received_date=today,
    )
    accrual = PayAccrual.objects.filter(
        employee=employee, source_reference="SYN-PAYSHEET-W-1"
    ).first()
    if accrual is None:
        accrual = accruals.start_accrual(
            maker, period_id=period.pk, base=money("76543.00"), source_reference="SYN-PAYSHEET-W-1"
        )
        tally.made("accrual draft")
    accrual.refresh_from_db()
    post(
        "approve-accrual",
        "syn-pay-approver",
        accruals.approve,
        accrual_id=accrual.pk,
        version=accrual.version,
    )
    post(
        "pay-employee",
        "syn-pay-payer",
        payments.record_payment,
        employee_id=employee.pk,
        cash_account_id=salary.pk,
        allocations=[(accrual.pk, money("70000.00"))],
    )
    return tally


# --- volume (representative row counts through the application's own services) ----------------


def seed_volume(run: Run) -> Tally:
    """Many items, registered batches, receipts and expenses, for the performance measurements.
    Sizes come from SEED_VOLUME_ITEMS, SEED_VOLUME_BATCHES_PER_ITEM and SEED_VOLUME_DOCS (documents
    are split between receipts and expenses). Idempotent by item code and posting key."""
    from datetime import timedelta as _td
    from decimal import Decimal

    from django.conf import settings

    from clinic.catalogue import services as catalogue
    from clinic.catalogue.models import Item
    from clinic.finance import cash, ledger
    from clinic.finance.models import CashAccount, ExpenseCategory
    from clinic.inventory import services as inventory
    from clinic.inventory.models import Batch
    from clinic.operations.models import OperationRecord
    from clinic.shared import clock
    from clinic.shared.money import Money

    tally = Tally()
    items_wanted = int(os.environ.get("SEED_VOLUME_ITEMS", "0"))
    per_item = int(os.environ.get("SEED_VOLUME_BATCHES_PER_ITEM", "4"))
    docs_wanted = int(os.environ.get("SEED_VOLUME_DOCS", "0"))
    owner = run.authority("syn-owner")
    start = date(2026, 1, 1)
    today = clock.local_date()
    existing = set(Item.objects.filter(sku__startswith="SYN-V-").values_list("sku", flat=True))
    for number in range(1, items_wanted + 1):
        sku = f"SYN-V-{number:05d}"
        if sku in existing:
            tally.found("item")
            item = Item.objects.get(sku=sku)
        else:
            item = catalogue.create_item(
                owner,
                sku=sku,
                display_name=f"SYN Volume Item {number:05d}",
                strength_text="10 mg",
                dosage_form="tablet",
                base_unit="tablet",
                quantum="1",
                pack_label="strip",
                units_per_pack="10",
                effective_from=start,
            )
            tally.made("item")
        have = Batch.objects.filter(item=item, lot__startswith="SYN-V-").count()
        for batch in range(have + 1, per_item + 1):
            inventory.register_batch(
                owner,
                item,
                lot=f"SYN-V-{number:05d}-{batch}",
                expiry_date=today + _td(days=30 + (number * 7 + batch * 41) % 700),
                expiry_precision="day",
            )
            tally.made("batch")
    if docs_wanted:
        currency = ledger.ledger_currency()
        exponent = settings.CLINIC_CURRENCY.exponent

        def money(amount: str) -> Money:
            return Money(int(Decimal(amount).scaleb(exponent)), currency)

        tills = list(
            CashAccount.objects.filter(account__code__startswith="SYN-L-TILL-").order_by(
                "account__code"
            )
        )
        tills = tills or list(CashAccount.objects.filter(account__code="SYN-W-TILL-1"))
        categories = list(
            ExpenseCategory.objects.filter(code__startswith="SYN-W-").order_by("code")
        )
        for number in range(1, docs_wanted + 1):
            till = tills[number % len(tills)]
            key = run.key(f"volume:{number}")
            if OperationRecord.objects.filter(pk=key).exists():
                tally.found("posting")
                continue
            if number % 2:
                cash.receive_cash(
                    run.context("syn-cashier", f"vol-{number}"),
                    key=key,
                    cash_account_id=till.pk,
                    amount=money(f"{10 + number % 90}.00"),
                    reference_source="bill_book",
                    reference=f"SYN-VOL-BOOK / {number:06d}",
                    received_date=today,
                )
            else:
                cash.post_expense(
                    run.context("syn-cashier", f"vol-{number}"),
                    key=key,
                    expense=cash.ExpenseInput(
                        categories[number % len(categories)].pk,
                        f"SYN Volume Payee {number % 40}",
                        money(f"{5 + number % 60}.00"),
                    ),
                    pay_from=till.pk,
                )
            tally.made("posting")
    return tally


# --- driver -----------------------------------------------------------------------------------

SEEDERS: dict[str, tuple[Callable[[Run], Tally], Callable[[], str | None]]] = {
    "pay": (
        seed_pay,
        lambda: first_reason(
            missing(
                "clinic.people.accruals", "start_accrual", "approve", "configure_payroll_accounts"
            ),
            missing("clinic.people.payments", "record_payment"),
            missing("clinic.people.staff", "create_employee", "add_period"),
        ),
    ),
    "volume": (
        seed_volume,
        lambda: first_reason(
            missing("clinic.catalogue.services", "create_item"),
            missing("clinic.finance.cash", "receive_cash", "post_expense", "ExpenseInput"),
        ),
    ),
    "identity": (
        seed_identity,
        lambda: first_reason(
            missing(
                "clinic.identity.services",
                "console_bootstrap",
                "change_password",
                "begin_mfa_enrolment",
                "confirm_mfa_enrolment",
                "grant_capability",
            ),
            missing("clinic.identity.capabilities", "CAPABILITIES"),
            missing("clinic.identity.totp", "code_for", "step_at"),
        ),
    ),
    "catalogue": (
        seed_catalogue,
        lambda: first_reason(
            missing("clinic.catalogue.services", "create_item", "add_pack_version"),
            missing("clinic.inventory.services", "register_batch", "configure_pharmacy_location"),
        ),
    ),
    "purchasing": (
        seed_purchasing,
        lambda: first_reason(
            missing(
                "clinic.purchasing.orders",
                "create_supplier",
                "create_order",
                "record_verbal_approval",
                "mark_ordered",
                "record_return_policy",
            ),
            missing("clinic.purchasing.receiving", "start", "submit"),
        ),
    ),
    "stock": (
        seed_stock,
        lambda: first_reason(
            missing("clinic.purchasing.receiving", "start", "add_line", "set_batch", "submit"),
            missing("clinic.purchasing.posting", "verify_and_post"),
            missing("clinic.purchasing.orders", "create_supplier"),
        ),
    ),
    "issues": (
        seed_issues,
        lambda: first_reason(
            missing("clinic.issuing.issues", "start", "post"),
            missing("clinic.issuing.models", "IssueDraft"),
        ),
    ),
    "finance": (
        seed_finance,
        lambda: first_reason(
            missing(
                "clinic.finance.cash",
                "open_cash_account",
                "receive_cash",
                "post_expense",
                "record_cash_close",
                "review_cash_close",
                "transfer_cash",
            ),
            missing("clinic.finance.ledger", "create_account", "ledger_currency"),
        ),
    ),
}


def write_logins(path: Path, logins: dict[str, dict[str, Any]]) -> None:
    from django.conf import settings

    from clinic.shared import clock

    path.parent.mkdir(parents=True, exist_ok=True)
    body = {
        "generated_at": clock.now().isoformat(),
        "settings_module": os.environ.get("DJANGO_SETTINGS_MODULE", ""),
        "currency": settings.CLINIC_CURRENCY.code,
        "currency_exponent": settings.CLINIC_CURRENCY.exponent,
        "time_zone": settings.TIME_ZONE,
        "note": "Synthetic accounts for the staging rig. Passwords are random, created at seed "
        "time, and exist only here. totp_secret is base32 (python deploy/world/totp.py SECRET).",
        "accounts": [logins[name] for name in sorted(logins)],
    }
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    descriptor = os.open(path, flags, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
        json.dump(body, handle, indent=2)
        handle.write("\n")
    try:
        path.chmod(0o600)
    except OSError:
        pass  # a file system without modes (a Windows development machine)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--layers", default=",".join(LAYERS), help="comma list of: " + ", ".join(LAYERS)
    )
    parser.add_argument("--size", choices=("small", "load"), default="small")
    parser.add_argument("--volume-items", type=int, default=0, help="volume layer: items to create")
    parser.add_argument("--volume-batches-per-item", type=int, default=4)
    parser.add_argument(
        "--volume-docs", type=int, default=0, help="volume layer: receipts+expenses"
    )
    parser.add_argument("--logins-out", type=Path, help="write persona credentials as JSON (0600)")
    parser.add_argument(
        "--reissue-logins",
        action="store_true",
        help="issue new passwords and authenticators for existing personas (console recovery path)",
    )
    args = parser.parse_args(argv)
    os.environ["SEED_VOLUME_ITEMS"] = str(args.volume_items)
    os.environ["SEED_VOLUME_BATCHES_PER_ITEM"] = str(args.volume_batches_per_item)
    os.environ["SEED_VOLUME_DOCS"] = str(args.volume_docs)
    wanted = [name.strip() for name in args.layers.split(",") if name.strip()]
    unknown = [name for name in wanted if name not in LAYERS]
    if unknown:
        parser.error(f"unknown layer(s) {unknown}; choose from {list(LAYERS)}")
    bootstrap_django()
    from django.conf import settings

    from clinic.shared import clock

    logins: dict[str, dict[str, Any]] = {}
    if args.logins_out is not None and args.logins_out.exists():
        previous = json.loads(args.logins_out.read_text(encoding="utf-8"))
        logins = {entry["username"]: entry for entry in previous.get("accounts", [])}
    run = Run(args.size, logins, args.reissue_logins, clock.local_date())
    print(
        f"world: settings={os.environ['DJANGO_SETTINGS_MODULE']} "
        f"currency={settings.CLINIC_CURRENCY.code}/{settings.CLINIC_CURRENCY.exponent} "
        f"time_zone={settings.TIME_ZONE} size={args.size}"
    )
    status: dict[str, str] = {}
    summary: dict[str, Any] = {}
    for layer in LAYERS:
        if layer not in wanted:
            continue
        blocked = [
            d
            for d in DEPENDS.get(layer, ())
            if status.get(d, "ok") in (SKIPPED, "failed") and d in wanted
        ]
        reason = SEEDERS[layer][1]()
        if blocked:
            reason = f"depends on layer(s) {blocked}, which did not run"
        if reason:
            status[layer] = SKIPPED
            print(f"layer {layer}: SKIPPED - {reason}")
            continue
        try:
            tally = SEEDERS[layer][0](run)
        except Exception as error:
            status[layer] = "failed"
            print(f"layer {layer}: FAILED - {type(error).__name__}: {error}")
            traceback.print_exc()
            continue
        status[layer] = "ok"
        summary[layer] = {"created": tally.created, "existing": tally.existing}
        print(f"layer {layer}: ok created={tally.created} existing={tally.existing}")
        for note in tally.notes:
            print(f"  note: {note}")
        if layer == "identity" and args.logins_out is not None and run.credentials_changed:
            write_logins(args.logins_out, run.logins)
            print(f"logins written to {args.logins_out}")
    if args.logins_out is not None and "identity" in wanted and status.get("identity") == "ok":
        if not args.logins_out.exists():
            write_logins(args.logins_out, run.logins)
            print(
                f"logins written to {args.logins_out} (no password recorded; use --reissue-logins)"
            )
    print(
        json.dumps({"status": status, "summary": summary, "counts": counts(status)}, sort_keys=True)
    )
    return 1 if "failed" in status.values() else 0


def counts(status: dict[str, str]) -> dict[str, int]:
    """Row counts of what exists now, for each layer that ran or was already there."""
    result: dict[str, int] = {}
    probes: dict[str, tuple[str, str]] = {
        "users": ("clinic.identity.models", "User"),
        "items": ("clinic.catalogue.models", "Item"),
        "batches": ("clinic.inventory.models", "Batch"),
        "locations": ("clinic.inventory.models", "Location"),
        "suppliers": ("clinic.purchasing.models", "Supplier"),
        "purchase_requests": ("clinic.purchasing.models", "PurchaseOrder"),
        "delivery_checks": ("clinic.purchasing.models", "DeliveryCheck"),
        "stock_movements": ("clinic.inventory.models", "StockMovement"),
        "issue_drafts": ("clinic.issuing.models", "IssueDraft"),
        "cash_accounts": ("clinic.finance.models", "CashAccount"),
        "expenses": ("clinic.finance.models", "Expense"),
        "cash_receipts": ("clinic.finance.models", "CashReceipt"),
        "cash_closes": ("clinic.finance.models", "CashClose"),
        "documents": ("clinic.operations.models", "PostedDocument"),
    }
    for label, (module, model) in probes.items():
        try:
            result[label] = getattr(importlib.import_module(module), model).objects.count()
        except Exception:  # noqa: S112 - a module this commit lacks has no count
            continue
    _ = status
    return result


if __name__ == "__main__":
    sys.exit(main())
