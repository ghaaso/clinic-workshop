"""Staging, validation, row decisions and submission of an import batch (S10).

The preparer (``clinic.configure``, the interim guard for the PROPOSED ``import.stage``) writes a
mapping, stages a file, validates it and decides each exception; a different person approves and
posts (``openings``). Nothing here posts or changes stock or money: staging keeps the original
bytes and their SHA-256, every source row with its number, source identity and raw cells, and
validation records per row its mapped values, state and errors.

Row states (the exception report lists every row that is not valid):

- ``valid``: will post. ``source_only``: register history kept as source rows (no document).
- ``rejected``: a value the rules refuse (unit, quantity, date, amount, an unknown code, an
  overlap with a standing opening). A decision never makes it valid: correct the source and stage
  it again, or exclude the row consciously with a reason.
- ``unresolved``: an ambiguous match (one medicine name, several items; a supplier name nobody
  matches). The preparer maps it explicitly to one listed candidate, or excludes it.
- ``duplicate``: the same source row (source code and source id) is already posted, or appears
  earlier in this file; it has no effect.
- ``excluded``: excluded by the preparer with a reason.

A batch is submitted only when no row is rejected, unresolved or pending. Locks: the batch draft
row first (``lock_draft``), as every draft in S02's order.
"""

from __future__ import annotations

import hashlib
import re
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Final

from django.db import IntegrityError, transaction
from django.db.models import Max
from django.utils import timezone

from clinic.catalogue.models import Item, UnitConversion
from clinic.catalogue.services import current_conversions, to_base_quantity
from clinic.finance import ledger as finance_ledger
from clinic.finance import supplier_money
from clinic.finance.models import CashAccount, CashClose, JournalLine, SupplierOpening
from clinic.identity.models import User
from clinic.identity.permissions import Authority
from clinic.imports import cutoffs as import_cutoffs
from clinic.imports import mapping
from clinic.imports.models import (
    TARGET_NAMES,
    CashOpening,
    ColumnMapping,
    Cutover,
    PayOpening,
    SourceFile,
    SourceIdentity,
    StagedBatch,
    StagedRow,
    StockOpening,
)
from clinic.inventory.models import Batch, Location, StockMovement
from clinic.operations import drafts, realdata
from clinic.operations.models import AuditEvent, PostedDocument
from clinic.people.models import Employee, PayAccrual, PayPeriod
from clinic.purchasing.models import Supplier
from clinic.reconciliation.models import Count
from clinic.shared.errors import ClinicError, ErrorCode
from clinic.shared.money import Money
from clinic.shared.quantity import Quantity, to_stored_scale
from clinic.shared.text import normalize_text

PREPARE: Final = "clinic.configure"  # interim guard for the PROPOSED import.stage (GU-12)
# What a preparer needs beyond PREPARE, by target (pay rows are restricted like pay).
STAGE_NEEDS: Final[dict[str, tuple[str, ...]]] = {
    "stock": ("catalogue.read",),
    "supplier": ("supplier.read",),
    "cash": (),
    "pay": ("payroll.read", "payroll.write"),
    "history": (),
}
IMPORT_KIND: Final = {
    "stock": "opening_stock",
    "supplier": "opening_balance",
    "cash": "opening_balance",
    "pay": "opening_balance",
    "history": "opening_balance",
}
GROUP_OF: Final = {"stock": "stock", "supplier": "supplier", "cash": "cash", "pay": "pay"}
BLOCKING: Final = frozenset({"pending", "rejected", "unresolved"})
NOTE_LIMIT: Final = 200
NOT_VISIBLE: Final = "You cannot perform or view this."
# SYN- then capital letters, digits or dashes (synthetic sources only, D10-05), or, once the
# owner has authorized real opening files (D11-18), capital letters, digits or dashes.
SOURCE_CODE: Final = re.compile(r"^SYN-[A-Z0-9][A-Z0-9-]{0,19}$")
REAL_SOURCE_CODE: Final = re.compile(r"^[A-Z0-9][A-Z0-9-]{0,23}$")
HELD: Final = (
    "This batch holds real data, staged while real opening files were authorized; that "
    "authorization has since been revoked, so the batch is held as it is (nothing is deleted "
    "or hidden). It goes on once the owner authorizes real opening files again, or it can be "
    "withdrawn or abandoned."
)


def synthetic_only() -> bool:
    """D10-05 applies (synthetic opening files only) unless the owner has turned the opening
    imports scope on from the server console (D11-18)."""
    return not realdata.allowed(realdata.OPENING_IMPORTS)


def _invalid(message: str, field_name: str | None = None) -> ClinicError:
    return ClinicError(
        ErrorCode.INVALID_VALUE,
        message,
        field_errors={field_name: [message]} if field_name else None,
    )


def _actor(authority: Authority) -> User:
    user = authority.user
    if user is None or not authority.authenticated:
        raise ClinicError(ErrorCode.AUTH_EXPIRED, "Sign in again to continue.")
    return user


# Cash balances are read by whoever closes cash or reads finance reports, as S07's screens are
# (G10-08); the import guard alone does not show them.
CASH_READ: Final = ("cash.close", "report.finance")
CANDIDATES_SHOWN: Final = 20


def needs(target: str) -> tuple[str, ...]:
    return (PREPARE, *STAGE_NEEDS[target])


def _reads_target(authority: Authority, target: str) -> bool:
    return target != "cash" or any(authority.has(name) for name in CASH_READ)


def may_prepare(authority: Authority, target: str) -> bool:
    return (
        authority.authenticated
        and authority.has(*needs(target))
        and _reads_target(authority, target)
    )


def may_read(authority: Authority, batch: StagedBatch) -> bool:
    """Reading a batch needs the preparer's guard and the target's reading capabilities (pay
    rows: payroll.read; preparing them also needs payroll.write, the reviewer does not; cash:
    cash.close or report.finance; a batch naming a salary account: cash.full)."""
    reading = tuple(name for name in needs(batch.target) if name != "payroll.write")
    if batch.restricted_rows:
        reading = (*reading, "cash.full")
    return (
        authority.authenticated
        and authority.has(*reading)
        and _reads_target(authority, batch.target)
    )


def require_prepare(authority: Authority, target: str) -> None:
    authority.require(*needs(target))
    if not _reads_target(authority, target):
        raise ClinicError(ErrorCode.FORBIDDEN, NOT_VISIBLE)


def _audit(authority: Authority, action: str, batch: StagedBatch, **change: Any) -> None:
    AuditEvent.objects.create(
        at=authority.at,
        action=action,
        outcome="ok",
        classification="restricted" if batch.target == "pay" else "stock"
        if batch.target == "stock" else "finance",
        actor=authority.user,
        change={"batch": str(batch.pk), **{k: str(v) for k, v in change.items()}},
    )  # fmt: skip


def batch_for(authority: Authority, batch_id: uuid.UUID | str) -> StagedBatch:
    """The batch if this person may read it; a missing or hidden batch answers alike."""
    authority.require(PREPARE)
    batch = StagedBatch.objects.filter(pk=batch_id).select_related("mapping").first()
    if batch is None or not may_read(authority, batch):
        raise ClinicError(ErrorCode.FORBIDDEN, NOT_VISIBLE)
    return batch


def visible_batches(authority: Authority, limit: int | None = None) -> list[StagedBatch]:
    """The batches this person may read, newest first: filtered before any limit, so hidden
    batches never crowd out visible ones (G10-10)."""
    found: list[StagedBatch] = []
    for batch in StagedBatch.objects.select_related("mapping").order_by("-created_at").iterator():
        if may_read(authority, batch):
            found.append(batch)
            if limit is not None and len(found) >= limit:
                break
    return found


# --- mappings ---------------------------------------------------------------------------------


def create_mapping(
    authority: Authority,
    *,
    source_code: str,
    target: str,
    columns: Mapping[str, str],
    date_format: str,
    source_form: str,
) -> ColumnMapping:
    """A new version of one source's mapping. Versions never change; the previous ones stay."""
    if target not in TARGET_NAMES:
        raise _invalid("Choose what the file holds.", "target")
    require_prepare(authority, target)
    code = " ".join(source_code.split()).upper()
    synthetic = synthetic_only()
    if synthetic and not SOURCE_CODE.match(code):
        raise _invalid(
            "A source code starts with SYN- (synthetic data only until the clinic authorizes "
            "real files).",
            "source_code",
        )
    if not synthetic and not REAL_SOURCE_CODE.match(code):
        raise _invalid(
            "A source code is at most 24 capital letters, digits or dashes.", "source_code"
        )
    form = " ".join(source_form.split())
    if not form or len(form) > 200:
        raise _invalid("Describe the source in at most 200 characters.", "source_form")
    mapping.require_synthetic_text(form, "source description", synthetic=synthetic)
    cleaned = mapping.check_mapping(target, columns, date_format, synthetic=synthetic)
    with transaction.atomic():
        earlier = ColumnMapping.objects.select_for_update().filter(source_code=code)
        if earlier.exclude(target=target).exists():
            raise _invalid("This source code is already used for another kind of file.", "target")
        version = (earlier.aggregate(top=Max("version"))["top"] or 0) + 1
        try:
            with transaction.atomic():
                made = ColumnMapping.objects.create(
                    source_code=code,
                    version=version,
                    target=target,
                    columns=cleaned,
                    date_format=date_format,
                    source_form=form,
                    created_by=_actor(authority),
                    created_at=authority.at,
                )
        except IntegrityError:
            raise ClinicError(
                ErrorCode.VERSION_CONFLICT, "Someone else saved this mapping meanwhile."
            ) from None
        AuditEvent.objects.create(
            at=authority.at, action="imports.mapping.create", outcome="ok",
            classification="restricted" if target == "pay" else "stock", actor=authority.user,
            change={"mapping": made.label, "target": target},
        )  # fmt: skip
    return made


def latest_mappings(authority: Authority) -> list[ColumnMapping]:
    found: dict[str, ColumnMapping] = {}
    for row in ColumnMapping.objects.order_by("source_code", "-version"):
        if row.source_code not in found and may_prepare(authority, row.target):
            found[row.source_code] = row
    return list(found.values())


# --- staging ----------------------------------------------------------------------------------


def _require_not_cut_over(target: str) -> None:
    group = GROUP_OF.get(target)
    cutover = Cutover.objects.filter(group=group).first() if group else None
    if cutover is not None:
        raise _invalid(
            f"{cutover.get_group_display().capitalize()} were cut over on "
            f"{cutover.cutover_date}; this application holds the one record from then, so no "
            "further openings are imported."
        )


def _salary_accounts_named(
    authority: Authority, chosen: ColumnMapping, table: mapping.SourceTable
) -> bool:
    """Whether a cash file names a salary-paying account. Every account code must be an active
    cash account this preparer may see: an unknown, inactive or (without cash.full) salary-paying
    code gets one refusal, so which codes pay salaries is not revealed (D10-24, G10-09)."""
    if chosen.target != "cash" or "account" not in chosen.columns:
        return False
    usable = {
        c.account.code: c
        for c in CashAccount.objects.select_related("account").filter(account__is_active=True)
        if authority.has("cash.full") or not c.pays_salaries
    }
    for number, raw in enumerate(table.rows, start=1):
        code = mapping.cell(raw, chosen.columns["account"])
        if code and code not in usable:
            raise _invalid(
                f"Row {number}: no active cash account has this code." + mapping.NOT_KEPT, "file"
            )
    codes = {mapping.cell(raw, chosen.columns["account"]) for raw in table.rows}
    return any(usable[code].pays_salaries for code in codes if code in usable)


def _known_values(*, synthetic: bool = True) -> dict[str, frozenset[str]]:
    """Code values the application already holds (compared by normalize_text): a file may
    name them without the SYN token, since they are not new data (D10-05, G10-03). While
    real opening files are not authorized, only synthetic (SYN-) staff codes count: a real
    staff record authorized for pay (D11-18) does not open pay opening files (review P2-2)."""
    items = list(Item.objects.values_list("sku_key", "strength_key", "form_key", "base_unit"))
    units = {normalize_text(row[3]) for row in items} | set(
        UnitConversion.objects.values_list("unit_key", flat=True)
    )
    return {
        "item_sku": frozenset(row[0] for row in items),
        "strength": frozenset(row[1] for row in items if row[1]),
        "form": frozenset(row[2] for row in items if row[2]),
        "unit": frozenset(units),
        "location": frozenset(Location.objects.values_list("code_key", flat=True)),
        "account": frozenset(
            normalize_text(code)
            for code in CashAccount.objects.values_list("account__code", flat=True)
        ),
        "staff_code": frozenset(
            normalize_text(code)
            for code in Employee.objects.values_list("staff_code", flat=True)
            if not synthetic or code.startswith("SYN-")
        ),
        "currency": frozenset({normalize_text(finance_ledger.ledger_currency().code)}),
    }


def stage(
    authority: Authority,
    *,
    mapping_id: uuid.UUID | str,
    content: bytes,
    name: str,
    cutoff_date: date,
) -> StagedBatch:
    """Keep the file and its rows as a draft batch. The same file (by SHA-256) is staged once
    unless the earlier batch was abandoned (S02's unique rule)."""
    authority.require(PREPARE)
    chosen = ColumnMapping.objects.filter(pk=mapping_id).first()
    if chosen is None or not may_prepare(authority, chosen.target):
        raise _invalid("Choose one of the listed mappings.", "mapping")
    if cutoff_date > timezone.localdate(authority.at):
        raise _invalid("The cutoff cannot be in the future.", "cutoff_date")
    _require_not_cut_over(chosen.target)
    table = mapping.read_csv(content)
    mapping.require_headers(table, chosen.columns)
    restricted = _salary_accounts_named(authority, chosen, table)
    synthetic = synthetic_only()
    if synthetic and not _synthetic_mapping(chosen):
        raise _invalid(
            "This mapping was made while real opening files were authorized; until they are "
            "authorized again, choose a synthetic mapping." + mapping.NOT_KEPT,
            "mapping",
        )
    mapping.require_synthetic(
        chosen.target,
        chosen.columns,
        table,
        _known_values(synthetic=synthetic),
        synthetic=synthetic,
    )
    digest = hashlib.sha256(content).hexdigest()
    clean_name = " ".join(name.replace("\\", "/").rsplit("/", 1)[-1].split())[:120] or "file.csv"
    if synthetic and not mapping.is_synthetic(clean_name):
        raise _invalid(
            "Until the clinic authorizes real files, the file name must be synthetic: it does "
            "not contain SYN." + mapping.NOT_KEPT,
            "file",
        )
    user = _actor(authority)
    try:
        with transaction.atomic():
            source = SourceFile.objects.create(
                name=clean_name,
                sha256=digest,
                size_bytes=len(content),
                content=content,
                uploaded_by=user,
                uploaded_at=authority.at,
            )
            batch = StagedBatch.objects.create(
                kind=IMPORT_KIND[chosen.target],
                source_name=clean_name,
                source_sha256=digest,
                mapping_version=chosen.label,
                target=chosen.target,
                mapping=chosen,
                source_file=source,
                cutoff_date=cutoff_date,
                restricted_rows=restricted,
                created_by=user,
                created_at=authority.at,
                updated_at=authority.at,
            )
            # One insert per row: multi-table rows cannot be bulk-created (MAX_ROWS bounds it).
            for number, raw in enumerate(table.rows, start=1):
                sid = mapping.source_id(chosen.target, chosen.columns, raw)
                StagedRow.objects.create(
                    batch=batch,
                    row_number=number,
                    source_key=f"{chosen.source_code}:{sid}"[:128],
                    data=raw,
                    row_sha256=mapping.row_sha256(raw),
                    source_id=sid,
                )
            _audit(authority, "imports.batch.stage", batch, sha256=digest, rows=len(table.rows))
    except IntegrityError:
        earlier = (
            StagedBatch.objects.filter(kind=IMPORT_KIND[chosen.target], source_sha256=digest)
            .exclude(status="abandoned")
            .first()
        )
        if earlier is None:
            raise
        if not may_read(authority, earlier):
            # Neither the name nor the date of a batch this person cannot read (G10-13).
            raise _invalid(
                "An identical file is already held; staging it again would change nothing.",
                "file",
            ) from None
        what = "posted" if earlier.status == "posted" else "staged"
        raise _invalid(
            f"This file was already {what} on {earlier.created_at.date()} ({earlier.source_name}"
            "); staging it again would change nothing.",
            "file",
        ) from None
    return batch


# --- validation -------------------------------------------------------------------------------


@dataclass(slots=True)
class Checked:
    state: str
    values: dict[str, str]
    errors: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


class _Context:
    """What earlier rows of this batch already claimed (duplicates and overlaps in the file)."""

    def __init__(self, batch: StagedBatch, authority: Authority) -> None:
        self.batch = batch
        self.authority = authority
        self.exponent = finance_ledger.ledger_currency().exponent
        self.currency = finance_ledger.ledger_currency().code
        self.synthetic = synthetic_only()
        self.ids: dict[str, tuple[int, dict[str, str]]] = {}
        self.claims: dict[tuple[str, ...], int] = {}

    def claim(self, key: tuple[str, ...], row_number: int) -> int | None:
        earlier = self.claims.get(key)
        if earlier is None:
            self.claims[key] = row_number
        return earlier


def _standing(document_ids: Iterable[uuid.UUID]) -> set[uuid.UUID]:
    ids = list(document_ids)
    reversed_ids = set(
        PostedDocument.objects.filter(reversal_of_id__in=ids).values_list(
            "reversal_of_id", flat=True
        )
    )
    return {ident for ident in ids if ident not in reversed_ids}


def _check_stock(row: StagedRow, parsed: mapping.ParsedRow, ctx: _Context) -> Checked:
    values = dict(parsed.values)
    errors = list(parsed.errors)
    decided = (row.decision or {}).get("item")
    item: Item | None = None
    candidates: list[Item] = []
    if values.get("item_sku"):
        item = Item.objects.filter(sku_key=normalize_text(values["item_sku"])).first()
        if item is None:
            errors.append("No catalogue item has this code; add it to the catalogue first.")
        elif values.get("item_name") and normalize_text(values["item_name"]) != item.name_key:
            candidates = [item]
            item = None if str(decided) != str(candidates[0].pk) else candidates[0]
    elif values.get("item_name"):
        found = Item.objects.filter(name_key=normalize_text(values["item_name"]), is_active=True)
        if values.get("strength"):
            found = found.filter(strength_key=normalize_text(values["strength"]))
        if values.get("form"):
            found = found.filter(form_key=normalize_text(values["form"]))
        candidates = list(found.order_by("sku_key")[:CANDIDATES_SHOWN])
        if found.count() > CANDIDATES_SHOWN:
            # Not a silent cut: the row says how many share the name (gate round 2).
            errors.append(
                f"{found.count()} items share this name; add the strength or form column to "
                "narrow it."
            )
        if len(candidates) == 1:
            item = candidates[0]
        elif not candidates:
            errors.append("No catalogue item has this name; add it to the catalogue first.")
        else:
            item = next((c for c in candidates if str(c.pk) == str(decided)), None)
    if item is not None and not item.is_active:
        errors.append("That item is inactive.")
    if errors:
        return Checked("rejected", values, errors)
    if item is None:
        names = "; ".join(f"{c.sku} ({c})" for c in candidates)
        if candidates and values.get("item_sku"):
            note = f"The code names {names}, whose name differs from the file's; confirm it."
        else:
            note = f"Several items share this name: {names}. Map the row to one of them."
        values["candidates"] = ",".join(str(c.pk) for c in candidates)
        return Checked("unresolved", values, notes=[note])
    values["item"] = str(item.pk)
    values["sku"] = item.sku
    values["item_label"] = f"{item.sku} {item}"[:160]
    # Unit and quantity: the item's stock unit or one of its pack sizes, exact (T01).
    unit_key = normalize_text(values["unit"])
    conversion: UnitConversion | None = None
    if unit_key != normalize_text(item.base_unit):
        conversion = next(
            (c for c in current_conversions(item, ctx.batch.cutoff_date) if c.unit_key == unit_key),
            None,
        )
        if conversion is None:
            errors.append(f"{values['unit']!r} is neither this medicine's stock unit nor a pack.")
    base: Quantity | None = None
    if not errors:
        try:
            if conversion is not None:
                base = to_base_quantity(item, conversion, values["quantity"])
            else:
                base = Quantity.of(values["quantity"], item.base_unit).require_multiple_of(
                    item.quantum
                )
        except ClinicError as error:
            errors.append(f"{error.message} {error.suggested_next_action}".strip())
    location = Location.objects.filter(
        code_key=normalize_text(values["location"]), is_active=True
    ).first()
    if location is None:
        errors.append("No active location has this code.")
    precision, _, expiry = values.get("expiry", "unknown:").partition(":")
    lot = values.get("lot", "")
    if location is not None and location.kind != "hold":
        if item.requires_batch and not lot:
            errors.append("A batch with no lot opens in the hold location until verified.")
        if item.requires_expiry and precision == "unknown":
            errors.append("A batch with no known expiry opens in the hold location until verified.")
    cost = ""
    if base is not None and values.get("unit_cost"):
        per_entered = Decimal(values["unit_cost"]).scaleb(ctx.exponent)
        per_base = per_entered * Decimal(values["quantity"]) / base.amount
        try:
            cost = format(to_stored_scale(per_base, what="Cost").normalize(), "f")
        except ClinicError:
            errors.append("The cost per stock unit needs more than six decimal places.")
    if (
        StockOpening.objects.filter(item=item).exists()
        or StockMovement.objects.filter(batch__item=item).exists()
        # A count saved or started before the opening would bound a period of its own from
        # an empty shelf (root gate GC-01): the opening count must be the item's first count.
        or Count.objects.filter(item=item).exclude(status="abandoned").exists()
    ):
        errors.append(
            "This medicine already has stock records; an opening must be its first record "
            "(its first period opens from the opening count)."
        )
    if errors:
        return Checked("rejected", values, errors)
    if base is None or location is None:  # unreachable: each sets an error above
        raise RuntimeError("A checked stock row has its quantity and location.")
    holding = ("stock", str(item.pk), normalize_text(lot), precision, expiry, str(location.pk))
    earlier = ctx.claim(holding, row.row_number)
    if earlier is not None:
        return Checked(
            "rejected", values, [f"Row {earlier} already opens this batch at this location."]
        )
    values.update(
        location_id=str(location.pk),
        location_kind=location.kind,
        base_quantity=format(base.amount.normalize(), "f"),
        base_unit=item.base_unit,
        # The facts validation relied on, rechecked at approval and posting (G10-12).
        quantum=format(Decimal(item.quantum).normalize(), "f"),
        requires_batch="1" if item.requires_batch else "",
        requires_expiry="1" if item.requires_expiry else "",
        conversion=str(conversion.pk) if conversion else "",
        cost_per_base=cost,
        lot=lot,
        expiry_precision=precision,
        expiry_date=expiry,
        # D10-25: a file that does not say how the figure was taken records it as reported.
        method=values.get("method", "reported_by"),
    )
    notes = [] if cost else ["Cost unknown: the layer opens with an unknown cost."]
    lot_key = normalize_text(lot)
    if lot_key and (
        Batch.objects.filter(item=item, lot_key=lot_key)
        .exclude(expiry_date=date.fromisoformat(expiry) if expiry else None)
        .exists()
    ):
        notes.append(
            "This lot is recorded with another expiry: the opening registers a new batch, "
            "which S01 holds in quarantine until the expiry is verified."
        )
    return Checked("valid", values, notes=notes)


def _currency_errors(values: dict[str, str], ctx: _Context) -> list[str]:
    code = values.get("currency", "")
    if code and code.upper() != ctx.currency:
        return [f"The currency {code!r} is not the clinic's ledger currency ({ctx.currency})."]
    return []


def _check_supplier(row: StagedRow, parsed: mapping.ParsedRow, ctx: _Context) -> Checked:
    values = dict(parsed.values)
    errors = list(parsed.errors) + _currency_errors(values, ctx)
    if errors:
        return Checked("rejected", values, errors)
    decided = (row.decision or {}).get("supplier")
    supplier = Supplier.objects.filter(name_key=normalize_text(values["supplier"])).first()
    if supplier is None and decided:
        supplier = Supplier.objects.filter(pk=decided).first()
    if supplier is None:
        return Checked(
            "unresolved",
            values,
            notes=["No supplier has this name; map the row to a listed supplier or exclude it."],
        )
    values["supplier_id"] = str(supplier.pk)
    values["supplier_label"] = supplier.name
    kind, basis = values["kind"], values["basis"]
    if basis == "detailed" and kind != "payable":
        errors.append("Advances and credits open as one aggregate balance per supplier.")
    standing = SupplierOpening.objects.filter(supplier=supplier, status="posted")
    standing_ids = _standing(standing.values_list("posted_document_id", flat=True))
    standing = standing.filter(posted_document_id__in=standing_ids)
    if standing.exclude(cutoff_date=ctx.batch.cutoff_date).exists():
        errors.append("This supplier's standing openings have another cutoff.")
    same = standing.filter(kind=kind)
    if basis == "aggregate" and same.exists():
        errors.append("This supplier already has an opening of this kind; it would count twice.")
    if basis == "detailed" and same.filter(basis="aggregate").exists():
        errors.append("This supplier's aggregate opening already covers its open items.")
    key = ("supplier", str(supplier.pk), kind)
    if basis == "aggregate":
        earlier = ctx.claim((*key, "aggregate"), row.row_number) or ctx.claims.get(
            (*key, "detailed")
        )
    else:
        earlier = ctx.claims.get((*key, "aggregate")) or ctx.claim(
            (*key, "detailed", normalize_text(values.get("reference", ""))), row.row_number
        )
        ctx.claims.setdefault((*key, "detailed"), row.row_number)
    if earlier is not None:
        errors.append(
            f"Row {earlier} already opens this supplier's {kind}; an aggregate balance and open "
            "items, or one item twice, would count it twice."
        )
    return Checked("rejected" if errors else "valid", values, errors)


def _check_cash(row: StagedRow, parsed: mapping.ParsedRow, ctx: _Context) -> Checked:
    values = dict(parsed.values)
    errors = list(parsed.errors) + _currency_errors(values, ctx)
    if errors:
        return Checked("rejected", values, errors)
    cash = (
        CashAccount.objects.select_related("account")
        .filter(account__code=values["account"])
        .first()
    )
    if cash is None or not cash.account.is_active:
        return Checked("rejected", values, ["No active cash account has this code."])
    values["cash_account"] = str(cash.pk)
    values["account_label"] = cash.account.name
    values["pays_salaries"] = "yes" if cash.pays_salaries else "no"
    if cash.pays_salaries and not ctx.authority.has("cash.full"):
        # D07-11: a salary-paying account's balance is restricted to cash.full holders.
        return Checked("rejected", {}, ["No active cash account has this code."])
    if cash.pays_salaries and not ctx.batch.restricted_rows:
        # The account began paying salaries after the file was staged (G10-12).
        errors.append("This account now pays salaries; stage the file again.")
    if CashOpening.objects.filter(cash_account=cash).exists():
        errors.append("This cash account already has an opening.")
    if cash.pays_salaries and pay_cutoffs_differ(ctx.batch.cutoff_date):
        errors.append(SHARED_PAY_CUTOFF)
    if cash_recorded(cash):
        errors.append(
            "This account already has postings or a cash close; an opening must be its first "
            "record, or money already counted would be counted twice."
        )
    earlier = ctx.claim(("cash", str(cash.pk)), row.row_number)
    if earlier is not None:
        errors.append(f"Row {earlier} already opens this account.")
    return Checked("rejected" if errors else "valid", values, errors)


def cash_recorded(cash: CashAccount) -> bool:
    """Whether the account has any standing record: a journal line of any date, or a close
    (S07's closes post no journal). An opening must be the account's first record, as stock's
    is, or money S07 already counted or corrected would be counted again (G10-01)."""
    lines = JournalLine.objects.filter(account=cash.account).values_list(
        "journal__document_id", flat=True
    )
    closes = CashClose.objects.filter(cash_account=cash).values_list("document_id", flat=True)
    return bool(_standing(lines)) or bool(_standing(closes))


# Root gate round 1, GC-08 and GC-12: unpaid pay at a cutoff and the salary-paying accounts'
# cash at a cutoff describe one moment. With two cutoffs a salary paid between them is either
# refused at its true date or taken out twice, or can only be recorded as something else; a
# second pay opening with a later cutoff would move the guard for the first one's payments.
# The text names no account or date: a pay preparer without cash.full learns nothing about
# which account pays salaries (D10-19, D10-24).
SHARED_PAY_CUTOFF: Final = (
    "Opening unpaid pay and the opening balances of the accounts that pay salaries share one "
    "cutoff date, and one already posted has another. Use the same cutoff, or reverse the "
    "earlier openings first."
)


def pay_cutoffs_differ(cutoff_date: date) -> bool:
    """Whether a standing pay opening of any staff record, or a standing cash opening of a
    salary-paying account, has a cutoff other than ``cutoff_date``. S10 asks again under the
    restricted opening control account's lock, which every pay opening and every salary
    account's opening take (``finance.cash.lock_accounts``)."""
    pay = PayOpening.objects.exclude(cutoff_date=cutoff_date).values_list("document_id", flat=True)
    salary = (
        CashOpening.objects.filter(cash_account__pays_salaries=True)
        .exclude(cutoff_date=cutoff_date)
        .values_list("document_id", flat=True)
    )
    return bool(_standing(pay)) or bool(_standing(salary))


def period_across(employee: Employee, cutoff_date: date) -> PayPeriod | None:
    """A recorded pay period of the staff record that starts on or before the cutoff and ends
    after it: it could never be accrued (its start is in the opening) and would block the days
    after it (review round 1, R1-3)."""
    return (
        PayPeriod.objects.filter(employee=employee, start__lte=cutoff_date, end__gt=cutoff_date)
        .order_by("start")
        .first()
    )


def across_message(period: PayPeriod) -> str:
    """GC-11: recorded periods do not change, so the way out is the cutoff."""
    return (
        f"A recorded pay period of this staff record, {period.start} to {period.end}, runs "
        "across the cutoff, and recorded periods do not change. Use its last day, or the day "
        "before it starts, as the cutoff."
    )


def standing_pay_openings(employee: Employee) -> list[PayOpening]:
    rows = list(PayOpening.objects.filter(employee=employee))
    alive = _standing(row.document_id for row in rows)
    return [row for row in rows if row.document_id in alive]


def _check_pay(row: StagedRow, parsed: mapping.ParsedRow, ctx: _Context) -> Checked:
    values = dict(parsed.values)
    errors = list(parsed.errors) + _currency_errors(values, ctx)
    if errors:
        return Checked("rejected", values, errors)
    employee = Employee.objects.filter(staff_code=values["staff_code"]).first()
    if employee is None:
        return Checked("rejected", values, ["No staff record has this code."])
    values["employee"] = str(employee.pk)
    values["employee_label"] = f"{employee.staff_code} {employee.label}"[:160]
    if employee.person_id is not None and employee.person_id == ctx.batch.created_by_id:
        errors.append("You cannot prepare your own pay record.")
    basis = values["basis"]
    reference = normalize_text(values.get("reference", ""))
    standing = standing_pay_openings(employee)
    if basis == "aggregate" and standing:
        errors.append("This staff record already has an opening; an aggregate would count twice.")
    if basis == "detailed" and any(o.basis == "aggregate" for o in standing):
        errors.append("This staff record's aggregate opening already covers its open items.")
    if basis == "detailed" and any(o.reference_key == reference for o in standing):
        errors.append("This open item is already an opening.")
    if pay_cutoffs_differ(ctx.batch.cutoff_date):
        errors.append(SHARED_PAY_CUTOFF)
    across = period_across(employee, ctx.batch.cutoff_date)
    if across is not None:
        errors.append(across_message(across))
    accrued = PayAccrual.objects.filter(
        employee=employee, status="posted", period__start__lte=ctx.batch.cutoff_date
    ).values_list("posted_document_id", flat=True)
    if _standing(accrued):
        errors.append(
            "A pay accrual of a period starting on or before the cutoff is already recorded; "
            "an opening would count it twice."
        )
    key = ("pay", str(employee.pk))
    if basis == "aggregate":
        earlier = ctx.claim((*key, "aggregate"), row.row_number) or ctx.claims.get(
            (*key, "detailed")
        )
    else:
        earlier = ctx.claims.get((*key, "aggregate")) or ctx.claim(
            (*key, "detailed", reference), row.row_number
        )
        ctx.claims.setdefault((*key, "detailed"), row.row_number)
    if earlier is not None:
        errors.append(f"Row {earlier} already opens this staff record's pay.")
    return Checked("rejected" if errors else "valid", values, errors)


def _check_history(row: StagedRow, parsed: mapping.ParsedRow, ctx: _Context) -> Checked:
    if parsed.errors:
        return Checked("rejected", dict(parsed.values), list(parsed.errors))
    return Checked(
        "source_only",
        dict(parsed.values),
        notes=["Register history with no typed document: kept as a source row only."],
    )


CHECKERS: Final = {
    "stock": _check_stock,
    "supplier": _check_supplier,
    "cash": _check_cash,
    "pay": _check_pay,
    "history": _check_history,
}


def _parsed_again(row: StagedRow) -> dict[str, str]:
    """An imported row's values, parsed again by its own batch's mapping (a pure function)."""
    earlier = StagedBatch.objects.select_related("mapping").get(pk=row.batch_id)
    return mapping.parse_row(
        earlier.target,
        earlier.mapping.columns,
        earlier.mapping.date_format,
        row.data,
        exponent=finance_ledger.ledger_currency().exponent,
        cutoff=earlier.cutoff_date,
    ).values


def _check_row(row: StagedRow, ctx: _Context) -> Checked:
    batch = ctx.batch
    chosen = batch.mapping
    parsed = mapping.parse_row(
        batch.target,
        chosen.columns,
        chosen.date_format,
        row.data,
        exponent=ctx.exponent,
        cutoff=batch.cutoff_date,
        synthetic=ctx.synthetic,
    )
    if row.source_id == "(blank)":
        return Checked("rejected", parsed.values, ["The source row id is blank."])
    # An excluded row claims nothing, not even its source id, so a later row with that id is
    # checked on its own. A duplicate is not checked against the others either, so it cannot
    # make a later row of the file look like an overlap. A repeated source id with other
    # content is not a duplicate: a corrected value is an adjustment, never a re-import.
    exclusion = (row.decision or {}).get("exclude")
    if exclusion:
        return Checked("excluded", parsed.values, parsed.errors, [f"Excluded: {exclusion}"])
    posted = (
        SourceIdentity.objects.filter(source_code=chosen.source_code, source_id=row.source_id)
        .select_related("document", "row")
        .first()
    )
    earlier = ctx.ids.get(row.source_id)
    if earlier is None:
        ctx.ids[row.source_id] = (row.row_number, parsed.values)
    if posted is not None:
        if _parsed_again(posted.row) != parsed.values:
            return Checked(
                "rejected",
                parsed.values,
                [
                    f"This source row was imported as {posted.document.number} with other "
                    "values; a correction is recorded as an adjustment, not imported again."
                ],
            )
        return Checked(
            "duplicate",
            parsed.values,
            notes=[f"Already imported as {posted.document.number}; no new effect."],
        )
    if earlier is not None:
        number, values = earlier
        if values != parsed.values:
            return Checked(
                "rejected",
                parsed.values,
                [f"Row {number} has the same source row id with other values; keep one."],
            )
        return Checked(
            "duplicate", parsed.values, notes=[f"Repeats row {number} of this file; no effect."]
        )
    return CHECKERS[batch.target](row, parsed, ctx)


def _validate(authority: Authority, batch: StagedBatch) -> dict[str, int]:
    ctx = _Context(batch, authority)
    totals: dict[str, int] = {}
    for row in StagedRow.objects.filter(batch_id=batch.pk).order_by("row_number"):
        checked = _check_row(row, ctx)
        row.state = checked.state
        row.mapped = {**checked.values, "notes": " ".join(checked.notes)[:500]}
        row.valid = checked.state in ("valid", "source_only")
        row.errors = checked.errors
        row.save(update_fields=["state", "mapped", "valid", "errors"])
        totals[checked.state] = totals.get(checked.state, 0) + 1
    batch.stage = "validated"
    batch.validated_at = authority.at
    drafts.save_edit(batch, at=authority.at, fields=["stage", "validated_at"])
    return totals


def may_abandon_held(authority: Authority, batch: StagedBatch) -> bool:
    """Whether a second person may abandon this batch: a stock batch whose hold is on (a
    draft, submitted or approved), seen by them, and every permission its approval and
    posting need held (RS-1)."""
    from clinic.imports import openings  # openings imports this module

    return (
        batch.target == "stock"
        and batch.status == "draft"
        and batch.stage in ("submitted", "approved")
        and authority.user is not None
        and batch.created_by_id != authority.user.pk
        and may_read(authority, batch)
        and authority.has(*openings.capabilities_for(batch))
    )


def _lock_own(authority: Authority, batch_id: uuid.UUID | str, version: int) -> StagedBatch:
    batch = drafts.lock_draft(StagedBatch, batch_id, version)
    if not may_read(authority, batch):
        raise ClinicError(ErrorCode.FORBIDDEN, NOT_VISIBLE)
    if batch.created_by_id != _actor(authority).pk:
        raise ClinicError(
            ErrorCode.FORBIDDEN,
            "Only the person who staged this file validates, decides and submits it.",
            suggested_next_action="A second person approves it once it is submitted.",
        )
    return batch


def _synthetic_mapping(chosen: ColumnMapping) -> bool:
    return bool(SOURCE_CODE.match(chosen.source_code)) and mapping.is_synthetic(chosen.source_form)


def holds_real_data(batch: StagedBatch) -> bool:
    """Whether the batch holds anything D10-05 refuses, so it was staged or handled while real
    opening files were authorized (D11-18): its mapping's code or description, its file name,
    an exclusion reason or approval note typed on it, or its stored file. Read from what is
    stored, so it needs no new column."""
    texts = [batch.source_name, str((batch.sheet or {}).get("note", ""))]
    texts += [
        str((decision or {}).get("exclude", ""))
        for decision in StagedRow.objects.filter(batch_id=batch.pk).values_list(
            "decision", flat=True
        )
    ]
    if not _synthetic_mapping(batch.mapping) or any(
        text and not mapping.is_synthetic(text) for text in texts
    ):
        return True
    try:
        table = mapping.read_csv(bytes(batch.source_file.content))
        mapping.require_synthetic(batch.target, batch.mapping.columns, table, _known_values())
    except ClinicError:
        return True
    return False


def require_not_held(batch: StagedBatch) -> None:
    """While real opening files are not authorized, a batch holding real data does not go on:
    it is not validated, decided, submitted, approved or posted (D11-18). It may be withdrawn
    or abandoned, and nothing of it is deleted or hidden."""
    if synthetic_only() and holds_real_data(batch):
        raise ClinicError(ErrorCode.FORBIDDEN, HELD)


def validate(authority: Authority, batch_id: uuid.UUID | str, version: int) -> dict[str, int]:
    """Check every row (again) and record its state; returns the count per state."""
    authority.require(PREPARE)
    with transaction.atomic():
        batch = _lock_own(authority, batch_id, version)
        require_not_held(batch)
        if batch.stage not in ("staged", "validated"):
            raise ClinicError(
                ErrorCode.VERSION_CONFLICT, "This batch was submitted; withdraw it to change it."
            )
        totals = _validate(authority, batch)
        _audit(authority, "imports.batch.validate", batch, **totals)
    return totals


def decide(
    authority: Authority,
    batch_id: uuid.UUID | str,
    version: int,
    *,
    row_number: int,
    item_id: str = "",
    supplier_id: str = "",
    exclude_reason: str = "",
) -> StagedRow:
    """Map an unresolved row to one candidate, or exclude a row with a reason, then validate the
    batch again. Clearing a decision is a new decision with nothing chosen."""
    authority.require(PREPARE)
    reason = " ".join(exclude_reason.split())
    if len(reason) > NOTE_LIMIT:
        raise _invalid(f"At most {NOTE_LIMIT} characters.", "reason")
    mapping.require_synthetic_text(reason, "reason", synthetic=synthetic_only())
    chosen = sum(bool(x) for x in (item_id, supplier_id, reason))
    if chosen != 1:
        raise _invalid("Map the row to one item or supplier, or give a reason to exclude it.")
    with transaction.atomic():
        batch = _lock_own(authority, batch_id, version)
        require_not_held(batch)
        if batch.stage != "validated":
            raise ClinicError(
                ErrorCode.VERSION_CONFLICT, "Validate the batch first; a submitted batch is fixed."
            )
        row = StagedRow.objects.filter(batch_id=batch.pk, row_number=row_number).first()
        if row is None:
            raise _invalid("No such row in this batch.", "row")
        if item_id or supplier_id:
            if row.state != "unresolved":
                raise _invalid(
                    "Only an unresolved match is mapped; a rejected value stays rejected.", "row"
                )
            if item_id and item_id not in row.mapped.get("candidates", "").split(","):
                raise _invalid("Choose one of the listed items.", "item")
            if supplier_id and not Supplier.objects.filter(pk=supplier_id).exists():
                raise _invalid("Choose one of the listed suppliers.", "supplier")
            row.decision = {"item": item_id} if item_id else {"supplier": supplier_id}
        else:
            if row.state in ("duplicate", "source_only"):
                raise _invalid("This row has no effect; nothing to exclude.", "row")
            row.decision = {"exclude": reason}
        row.decided_by = _actor(authority)
        row.decided_at = authority.at
        row.save(update_fields=["decision", "decided_by", "decided_at"])
        _validate(authority, batch)
        _audit(authority, "imports.row.decide", batch, row=row_number, decision=row.decision)
        row.refresh_from_db()
    return row


# --- submission -------------------------------------------------------------------------------


def blocking_rows(batch: StagedBatch) -> list[StagedRow]:
    return list(StagedRow.objects.filter(batch_id=batch.pk, state__in=BLOCKING))


def submit(authority: Authority, batch_id: uuid.UUID | str, version: int) -> StagedBatch:
    """Fix the batch for approval. Every row must be valid, source-only, a duplicate or
    consciously excluded. A supplier row becomes S06's opening draft, entered by the preparer
    (S06 lets only another person post it)."""
    authority.require(PREPARE)
    with transaction.atomic():
        batch = _lock_own(authority, batch_id, version)
        require_not_held(batch)
        if batch.stage != "validated":
            raise ClinicError(ErrorCode.VERSION_CONFLICT, "Validate the batch before submitting.")
        _require_not_cut_over(batch.target)
        blocked = blocking_rows(batch)
        if blocked:
            numbers = ", ".join(str(r.row_number) for r in blocked[:20])
            raise _invalid(
                f"Rows {numbers} are rejected or unresolved: map or exclude each one first."
            )
        effective = StagedRow.objects.filter(batch_id=batch.pk, state__in=("valid", "source_only"))
        if not effective.exists():
            raise _invalid("No row of this batch would post.")
        if batch.target == "stock":
            _require_stock_still_first(batch)
        if batch.target == "supplier":
            for row in effective.order_by("row_number"):
                values = row.mapped
                supplier = Supplier.objects.get(pk=values["supplier_id"])
                opening = supplier_money.start_opening(
                    authority,
                    supplier=supplier,
                    kind=values["kind"],
                    basis=values["basis"],
                    cutoff_date=batch.cutoff_date,
                    amount=Money(
                        int(values["amount"]), finance_ledger.ledger_currency()
                    ),
                    evidence=f"{values['evidence']} (import {batch.mapping_version}, row "
                    f"{row.row_number})"[:300],
                    reference=values.get("reference", ""),
                    item_date=date.fromisoformat(values["item_date"])
                    if values.get("item_date") else None,
                    due_date=date.fromisoformat(values["due_date"])
                    if values.get("due_date") else None,
                )  # fmt: skip
                row.supplier_opening = opening
                row.save(update_fields=["supplier_opening"])
        batch.stage = "submitted"
        batch.submitted_at = authority.at
        drafts.save_edit(batch, at=authority.at, fields=["stage", "submitted_at"])
        _audit(authority, "imports.batch.submit", batch, rows=effective.count())
    return batch


def _require_stock_still_first(batch: StagedBatch) -> None:
    """At submission, before the hold starts: every medicine of a stock batch must still have
    no stock record or count (validation may be days old), or the batch would hold medicines
    it can never open (RS-5). Read without a lock, as the hold is; the posting checks the
    first record again under the scope locks."""
    rows = StagedRow.objects.filter(batch_id=batch.pk, state="valid").order_by("row_number")
    by_item: dict[str, list[int]] = {}
    for row in rows:
        by_item.setdefault(str(row.mapped["item"]), []).append(row.row_number)
    idents = list(by_item)
    recorded = {
        str(ident)
        for query in (
            StockOpening.objects.filter(item_id__in=idents).values_list("item_id", flat=True),
            StockMovement.objects.filter(batch__item_id__in=idents).values_list(
                "batch__item_id", flat=True
            ),
            Count.objects.filter(item_id__in=idents)
            .exclude(status="abandoned")
            .values_list("item_id", flat=True),
        )
        for ident in query
    }
    numbers = sorted(n for ident in recorded for n in by_item[ident])
    if numbers:
        listed = ", ".join(str(n) for n in numbers[:20])
        raise _invalid(
            f"The medicines of rows {listed} got a stock record or count since validation; an "
            "opening must be its first record, so nothing was submitted. Validate again."
        )


def _abandon_supplier_drafts(authority: Authority, batch: StagedBatch) -> None:
    rows = StagedRow.objects.filter(batch_id=batch.pk, supplier_opening__isnull=False)
    for row in rows.select_related("supplier_opening"):
        opening = row.supplier_opening
        if opening is not None and opening.status == "draft":
            # The batch's own marker, the one its posting sets: S06's abandon_opening refuses
            # an import's draft outside it (G10-20 (d), D06-31).
            with import_cutoffs.posting_batch(batch.pk):
                supplier_money.abandon_opening(
                    authority, opening.pk, opening.version, reason="Import batch withdrawn"
                )
        # The row keeps its link to the abandoned draft as history; a new submission replaces it.


def withdraw(authority: Authority, batch_id: uuid.UUID | str, version: int) -> StagedBatch:
    """Take a submitted (not yet approved) batch back to change it."""
    authority.require(PREPARE)
    with transaction.atomic():
        batch = _lock_own(authority, batch_id, version)
        if batch.stage != "submitted":
            raise ClinicError(ErrorCode.VERSION_CONFLICT, "Only a submitted batch is withdrawn.")
        _abandon_supplier_drafts(authority, batch)
        batch.stage = "validated"
        batch.submitted_at = None
        drafts.save_edit(batch, at=authority.at, fields=["stage", "submitted_at"])
        _audit(authority, "imports.batch.withdraw", batch)
    return batch


def abandon(
    authority: Authority, batch_id: uuid.UUID | str, version: int, *, reason: str
) -> StagedBatch:
    """Abandon an unposted batch (its file and rows stay, unchanged, as history). An approved
    batch that can no longer post (a row was imported by another file, a medicine got a stock
    record or count around the hold) is abandoned too; its approval document stays as the
    record that it was signed (D10-26). Abandoning (like withdrawing or posting) releases the
    hold a submitted or approved stock batch keeps on its medicines (GD-01, GD-04). A medicine
    that got a stock record or count meanwhile stays unimportable: its opening must be its
    first record. Such a stock batch may also be abandoned by a second person who holds every
    permission its approval and posting need, so a batch that cannot post never holds its
    medicines for good when its preparer is away or has left (RS-1)."""
    authority.require(PREPARE)
    cleaned = " ".join(reason.split())
    if not cleaned:
        raise _invalid("Say why the batch is abandoned.", "reason")
    mapping.require_synthetic_text(cleaned, "reason", synthetic=synthetic_only())
    with transaction.atomic():
        batch = drafts.lock_draft(StagedBatch, batch_id, version)
        if not may_abandon_held(authority, batch):
            batch = _lock_own(authority, batch_id, version)
        _abandon_supplier_drafts(authority, batch)
        drafts.abandon(batch, at=authority.at, reason=cleaned[:200])
        _audit(authority, "imports.batch.abandon", batch, reason=cleaned[:100], stage=batch.stage)
    return batch


# --- the exception report and the dry run -----------------------------------------------------


@dataclass(frozen=True, slots=True)
class ReportLine:
    row_number: int
    source_id: str
    state: str
    detail: str


def exception_report(batch: StagedBatch) -> list[ReportLine]:
    """Every row that will not post as it stands, with why (T14: complete)."""
    lines = []
    for row in StagedRow.objects.filter(batch_id=batch.pk).exclude(state="valid"):
        detail = "; ".join([*row.errors, row.mapped.get("notes", "")]).strip("; ")
        lines.append(ReportLine(row.row_number, row.source_id, row.state, detail))
    return lines


def whole_minor(value: Decimal) -> int:
    """A stock value in whole minor units, half up (the layers keep the exact cost)."""
    return int(value.quantize(Decimal(1), rounding=ROUND_HALF_UP))


def dry_run(batch: StagedBatch) -> dict[str, Any]:
    """Totals of what the valid rows would post: the row count; for stock the quantity per item
    in its stock unit (never summed across items), the value of the rows with a known cost and
    the number with an unknown cost; for money the amount, per kind and per supplier, or per
    account; for history the rows kept as source only (G10-06, G10-17)."""
    rows = list(StagedRow.objects.filter(batch_id=batch.pk, state="valid"))
    result: dict[str, Any] = {"rows": len(rows)}
    if batch.target == "stock":
        per_item: dict[str, Decimal] = {}
        value = Decimal(0)
        for row in rows:
            sku = row.mapped["sku"]
            per_item[sku] = per_item.get(sku, Decimal(0)) + Decimal(row.mapped["base_quantity"])
            if row.mapped.get("cost_per_base"):
                value += Decimal(row.mapped["base_quantity"]) * Decimal(row.mapped["cost_per_base"])
        result["quantities"] = {
            sku: format(q.normalize(), "f") for sku, q in sorted(per_item.items())
        }
        result["unknown_cost_rows"] = sum(1 for row in rows if not row.mapped.get("cost_per_base"))
        if any(row.mapped.get("cost_per_base") for row in rows):
            result["value_minor"] = whole_minor(value)
    elif batch.target in ("supplier", "cash", "pay"):
        result["amount_minor"] = sum(int(row.mapped["amount"]) for row in rows)
        if batch.target == "supplier":
            by_kind: dict[str, int] = {}
            for row in rows:
                by_kind[row.mapped["kind"]] = by_kind.get(row.mapped["kind"], 0) + int(
                    row.mapped["amount"]
                )
            result["by_kind"] = dict(sorted(by_kind.items()))
            by_supplier: dict[str, int] = {}
            for row in rows:
                name = row.mapped["supplier_label"]
                by_supplier[name] = by_supplier.get(name, 0) + int(row.mapped["amount"])
            result["by_supplier"] = dict(sorted(by_supplier.items()))
            # A row mapped to a supplier by a decision needs the supplier's own figure signed.
            result["suppliers_decided"] = any((row.decision or {}).get("supplier") for row in rows)
        if batch.target == "cash":
            by_account: dict[str, int] = {}
            for row in rows:
                code = row.mapped["account"]
                by_account[code] = by_account.get(code, 0) + int(row.mapped["amount"])
            result["by_account"] = dict(sorted(by_account.items()))
    else:
        result["rows"] = StagedRow.objects.filter(batch_id=batch.pk, state="source_only").count()
    return result


def rows_of(batch: StagedBatch, states: Iterable[str] | None = None) -> list[StagedRow]:
    rows = StagedRow.objects.filter(batch_id=batch.pk)
    if states is not None:
        rows = rows.filter(state__in=list(states))
    return list(rows.order_by("row_number"))


def candidates_of(row: StagedRow) -> list[Item]:
    ids = [ident for ident in row.mapped.get("candidates", "").split(",") if ident]
    return list(Item.objects.filter(pk__in=ids).order_by("sku_key"))


__all__ = [
    "abandon",
    "batch_for",
    "create_mapping",
    "decide",
    "dry_run",
    "exception_report",
    "stage",
    "submit",
    "validate",
    "withdraw",
]
