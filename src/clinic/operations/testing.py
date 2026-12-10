"""Reusable S02 test harness: a reference posting command, committed databases, races.

Import what a test needs (``from clinic.operations.testing import committed_db, ...``); fixtures
imported into a test module are found by pytest there.

- ``post_reference`` is the command contract example: a synthetic document that composes the
  kernel with the stock and finance ledgers exactly as S03-S08's typed commands will (stock
  lines, a transfer, journal entries, obligations, settlements, allocations, in one
  transaction). Its document types use the ``SY*`` prefixes and exist only in tests.
- ``committed_db`` lets a test commit for real on several connections (two-connection races,
  commit-time deferred checks). Tests using it must not carry the ``django_db`` mark. Afterwards
  the migrator role returns every table to its state before the test: added rows deleted,
  changed rows written back, removed rows inserted again (switching the immutable-row triggers
  off and on again around it; only the table owner can).
- ``hold_then_race`` runs ``first`` in a thread and holds its transaction open, starts ``second``
  on another connection, records whether ``second`` was still blocked after a short wait, then
  lets ``first`` commit. Being blocked is timing evidence of a lock (not a proof of the absence
  of every interleaving); the outcomes are asserted separately.
"""

from __future__ import annotations

import re
import secrets
import string
import sys
import threading
import time
import traceback
import uuid
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Final

import pytest
from django.conf import settings
from django.db import connection, connections, transaction
from psycopg import sql
from pytest_django.plugin import DjangoDbBlocker

from clinic.catalogue import services as catalogue
from clinic.catalogue.models import Item, UnitConversion
from clinic.finance import ledger as finance
from clinic.finance.models import Account, Obligation, Settlement
from clinic.identity import services as identity
from clinic.identity.models import User
from clinic.identity.permissions import Authority
from clinic.inventory import ledger as stock
from clinic.inventory import services as inventory
from clinic.inventory.models import Batch, Location
from clinic.operations.kernel import (
    CommandContext,
    DocumentType,
    Outcome,
    Posting,
    register_document_type,
    run_command,
)
from clinic.shared import clock
from clinic.shared.money import Money


def random_tag(length: int = 6) -> str:
    """A random tag of lowercase letters only, for the names, codes, references, labels and
    usernames of synthetic test data (``f"syn-viewer-{random_tag()}"``).

    Never a digit, on purpose: tests search pages, messages and exports for digit strings (a
    hidden figure must not appear) and a tag cut from a UUID's hex digits held chance digit runs
    that made them fail now and then (6 November 2026). Where a real identifier is needed, use
    ``uuid.uuid4()`` itself and strip it before searching (see ``tests/test_no_hex_tags.py``)."""
    return "".join(secrets.choice(string.ascii_lowercase) for _ in range(length))


_NOT_GLUED = r"(?<![0-9A-Za-z])(?:{})(?![0-9A-Za-z])"
_IDENTIFIERS = (
    re.compile(
        _NOT_GLUED.format(
            r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
        )
    ),
    re.compile(r'name="csrfmiddlewaretoken" value="[^"]*"'),
    # a UUID without hyphens (32), a SHA-1 (40) or a SHA-256 (64) digest, on their own
    re.compile(_NOT_GLUED.format(r"[0-9a-fA-F]{64}|[0-9a-fA-F]{40}|[0-9a-fA-F]{32}")),
)


def without_identifiers(text: str) -> str:
    """``text`` with the random identifiers removed: UUIDs (with or without hyphens),
    SHA-1 or SHA-256 digests that stand on their own (not glued to other letters or digits),
    and the CSRF token's value.

    Use it before asserting that a digit string (a hidden figure, a balance) is absent from a
    page, a message, an export or the ``str()`` of a structure: the identifiers hold chance
    runs of digits, and a figure is never part of one, so removing them keeps the assertion as
    strong while it stops failing by chance. Do not use it to hide anything else."""
    for pattern in _IDENTIFIERS:
        text = pattern.sub(" ", text)
    return text


SYN_STOCK = register_document_type(
    DocumentType("syn.stock", "SYS", "stock", "stock.reverse", label="SYN stock posting")
)
SYN_MONEY = register_document_type(
    DocumentType("syn.money", "SYM", "finance", "invoice.post", label="SYN money posting")
)
SYN_PAY = register_document_type(
    DocumentType("syn.pay", "SYP", "restricted", "payroll.approve", label="SYN pay posting")
)


@dataclass(frozen=True, slots=True)
class Line:
    batch: Batch
    location: Location
    delta: str
    kind: str = "receipt"
    unit_cost: str | None = None
    conversion: UnitConversion | None = None
    origin_date: date | None = None


@dataclass(frozen=True, slots=True)
class Move:
    batch: Batch
    source: Location
    target: Location
    quantity: str


@dataclass(frozen=True, slots=True)
class Owe:
    counterparty: uuid.UUID
    amount: Money
    kind: str = "supplier_invoice"


@dataclass(frozen=True, slots=True)
class Pay:
    counterparty: uuid.UUID
    amount: Money
    kind: str = "payment"


@dataclass(frozen=True, slots=True)
class Apply:
    settlement: Settlement
    targets: Sequence[tuple[Obligation, Money]]


@dataclass(slots=True)
class Created:
    obligations: list[Obligation] = field(default_factory=list)
    settlements: list[Settlement] = field(default_factory=list)


def post_reference(
    ctx: CommandContext,
    key: object,
    *,
    lines: Sequence[Line] = (),
    move: Move | None = None,
    entries: Sequence[finance.Entry] = (),
    owe: Sequence[Owe] = (),
    pay: Sequence[Pay] = (),
    apply: Sequence[Apply] = (),
    doc_type: DocumentType = SYN_STOCK,
    capability: str = "receipt.post",
    source_id: uuid.UUID | None = None,
    posting_date: date | None = None,
    occurred_at: datetime | None = None,
    created: Created | None = None,
) -> Outcome:
    """Post one synthetic document with any combination of stock and money effects."""
    source = source_id or uuid.uuid4()
    restricted = doc_type.classification == "restricted"
    payload: dict[str, Any] = {
        "source": source,
        "doc_type": doc_type.code,
        "posting_date": posting_date,
        "occurred_at": occurred_at,
        "lines": [
            {
                "batch": line.batch.pk,
                "location": line.location.pk,
                "delta": line.delta,
                "kind": line.kind,
                "cost": line.unit_cost,
                "pack": line.conversion.pk if line.conversion else None,
                "origin": line.origin_date,
            }
            for line in lines
        ],
        "move": None
        if move is None
        else {
            "batch": move.batch.pk,
            "from": move.source.pk,
            "to": move.target.pk,
            "qty": move.quantity,
        },
        "entries": [
            {"account": e.account.pk, "debit": e.debit, "credit": e.credit} for e in entries
        ],
        "owe": [{"cp": o.counterparty, "amount": o.amount, "kind": o.kind} for o in owe],
        "pay": [{"cp": p.counterparty, "amount": p.amount, "kind": p.kind} for p in pay],
        "apply": [
            {"settlement": a.settlement.pk, "to": [(o.pk, m) for o, m in a.targets]} for a in apply
        ],
    }
    holder = created if created is not None else Created()

    def body(posting: Posting) -> dict[str, Any]:
        document = posting.open_document(
            doc_type,
            source_kind=doc_type.code,
            source_id=source,
            posting_date=posting_date,
            occurred_at=occurred_at,
            reason="SYN reference posting",
        )
        movements = []
        holder.obligations.clear()  # a retried attempt starts again (review R11)
        holder.settlements.clear()
        if lines and move is not None:
            # Two stock calls: take their locks in one batch first (review R5).
            stock.lock_holdings(
                posting,
                [(line.batch, line.location) for line in lines]
                + [(move.batch, move.source), (move.batch, move.target)],
                [line.conversion for line in lines if line.conversion],
            )
        if lines:
            movements += stock.post_lines(
                posting,
                document,
                [
                    stock.StockLine(
                        line_no=number,
                        kind=line.kind,
                        batch=line.batch,
                        location=line.location,
                        delta=line.delta,
                        unit_cost=line.unit_cost,
                        conversion=line.conversion,
                        origin_date=line.origin_date,
                    )
                    for number, line in enumerate(lines, start=1)
                ],
            )
        if move is not None:
            movements += stock.transfer(
                posting,
                document,
                line_no=len(lines) + 1,
                batch=move.batch,
                source=move.source,
                target=move.target,
                quantity=move.quantity,
            )
        if entries:
            finance.post_journal(posting, document, purpose="syn", entries=entries)
        for owed in owe:
            holder.obligations.append(
                finance.recognize_obligation(
                    posting,
                    document,
                    kind=owed.kind,
                    counterparty_kind="supplier",
                    counterparty_id=owed.counterparty,
                    amount=owed.amount,
                    restricted=restricted,
                )
            )
        for paid in pay:
            holder.settlements.append(
                finance.open_settlement(
                    posting,
                    document,
                    kind=paid.kind,
                    counterparty_kind="supplier",
                    counterparty_id=paid.counterparty,
                    amount=paid.amount,
                    restricted=restricted,
                )
            )
        if len(apply) > 1:
            finance.lock_allocation_plan(
                (applied.settlement, [obligation for obligation, _ in applied.targets])
                for applied in apply
            )
        for applied in apply:
            finance.allocate(posting, document, applied.settlement, applied.targets)
        return {"movements": len(movements)}

    return run_command(
        ctx,
        operation=f"{doc_type.code}.post",
        key=key,
        payload=payload,
        capabilities=(capability,),
        classification=doc_type.classification,
        body=body,
        restricted=restricted,
    )


# --- synthetic people, stock and accounts -----------------------------------------------------

POSTER_CAPABILITIES = [
    "catalogue.read",
    "catalogue.edit",
    "stock.read",
    "receipt.post",
    "issue.post",
    "stock.reverse",
    "invoice.post",
    "money.pay",
    "clinic.configure",
    "audit.read",
    "report.finance",
    "cash.close",
]


def make_poster(username: str = "syn-poster", at: datetime | None = None) -> User:
    """A synthetic person holding the S02 posting capabilities (console grants, so no second
    reviewer is needed in tests)."""
    user, _ = identity.console_bootstrap(
        username,
        "SYN " + username.removeprefix("syn-").title(),
        POSTER_CAPABILITIES,
        reason="synthetic S02 test",
        at=at,
    )
    return user


def context_for(user: User, at: datetime | None = None) -> CommandContext:
    return CommandContext(
        Authority(user, mfa_verified=True, at=at or clock.now()), request_id="syn-request"
    )


@dataclass(slots=True)
class StockWorld:
    poster: User
    item: Item
    batch_a: Batch
    batch_b: Batch
    pharmacy: Location
    hold: Location
    cash: Account
    payable: Account
    purchases: Account

    def ctx(self, at: datetime | None = None) -> CommandContext:
        return context_for(self.poster, at)


def build_world(poster: User, at: datetime) -> StockWorld:
    """SYN Paracetamol tablets, two verified batches, the pharmacy and HOLD, three accounts."""
    authority = Authority(poster, mfa_verified=True, at=at)
    item = catalogue.create_item(
        authority,
        sku=f"SYN-{random_tag(8)}",
        display_name=f"SYN Paracetamol {random_tag(6)}",
        strength_text="500 mg",
        dosage_form="tablet",
        base_unit="tablet",
        quantum="1",
        pack_label="strip",
        units_per_pack="10",
        effective_from=date(2026, 1, 1),
    )
    batch_a = inventory.register_batch(
        authority, item, lot="SYN-A", expiry_date=date(2027, 6, 30), expiry_precision="day"
    )
    batch_b = inventory.register_batch(
        authority, item, lot="SYN-B", expiry_date=date(2027, 12, 31), expiry_precision="day"
    )
    pharmacy = inventory.pharmacy_location() or Location.objects.create(
        code="SYN-PH", name="SYN Pharmacy", kind="usable"
    )
    accounts = {
        category: finance.create_account(
            authority,
            code=f"SYN-{category}-{random_tag(6)}",
            name=f"SYN {category}",
            category=category,
        )
        for category in ("cash", "supplier_payable", "purchases_control")
    }
    return StockWorld(
        poster=poster,
        item=item,
        batch_a=batch_a,
        batch_b=batch_b,
        pharmacy=pharmacy,
        hold=inventory.hold_location(),
        cash=accounts["cash"],
        payable=accounts["supplier_payable"],
        purchases=accounts["purchases_control"],
    )


@pytest.fixture
def world(frozen_clock: Any) -> StockWorld:
    return build_world(make_poster(at=frozen_clock.now()), frozen_clock.now())


def lcu(minor: int) -> Money:
    return Money(minor, settings.CLINIC_CURRENCY)


# --- committed databases ----------------------------------------------------------------------

_TABLES_SQL = """
SELECT c.relname, a.attname
FROM pg_class c
JOIN pg_namespace n ON n.oid = c.relnamespace
JOIN pg_index i ON i.indrelid = c.oid AND i.indisprimary
JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum = i.indkey[0]
WHERE n.nspname = 'public' AND c.relkind = 'r' AND c.relname <> 'django_migrations'
ORDER BY c.relname
"""


CLEANUP_LOCK_TIMEOUT: Final = "15s"


Snapshot = dict[tuple[str, str], dict[str, str]]


def _snapshot() -> Snapshot:
    """Every row of every table, as its primary key and its ``to_jsonb`` text."""
    rows: Snapshot = {}
    with connections[settings.MIGRATION_DATABASE_ALIAS].cursor() as cursor:
        cursor.execute(_TABLES_SQL)
        tables = cursor.fetchall()
        for table, column in tables:
            cursor.execute(
                sql.SQL("SELECT r.{}::text, to_jsonb(r)::text FROM {} AS r").format(
                    sql.Identifier(column), sql.Identifier(table)
                )
            )
            rows[(table, column)] = dict(cursor.fetchall())
    return rows


def _columns(cursor: Any, table: str, key: str) -> sql.Composable:
    cursor.execute(
        "SELECT attname FROM pg_attribute WHERE attrelid = to_regclass(quote_ident(%s)) "
        "AND attnum > 0 AND NOT attisdropped AND attname <> %s ORDER BY attnum",
        [table, key],
    )
    return sql.SQL(", ").join(sql.Identifier(name) for (name,) in cursor.fetchall())


def _cleanup(before: Snapshot) -> None:
    """Return the database to ``before``, as the table owner.

    Rows added since ``before`` are deleted, rows changed are written back and rows removed are
    inserted again, so a test may change rows that existed before it (the period-control row,
    for example; root gate V1). Three transactions: the guard triggers are switched off, the
    rows restored (foreign keys are deferred, so the order does not matter), and the triggers
    switched on again. A table with pending deferred foreign-key events cannot be altered, hence
    the separate transactions.

    If a race thread is still inside a transaction (after a ``TimeoutError`` in
    ``run_concurrently`` or ``hold_then_race``), ALTER TABLE would wait for it without end; the
    lock timeout makes the cleanup fail after ``CLEANUP_LOCK_TIMEOUT`` instead of hanging the
    run, and the leftover rows stay in the test database, which the next run recreates.
    """
    after = _snapshot()
    added: dict[tuple[str, str], list[str]] = {}
    changed: dict[tuple[str, str], list[tuple[str, str]]] = {}
    removed: dict[tuple[str, str], list[str]] = {}
    for key in sorted(set(before) | set(after)):
        old, new = before.get(key, {}), after.get(key, {})
        if extra := sorted(new.keys() - old.keys()):
            added[key] = extra
        if diff := sorted((pk, old[pk]) for pk in old.keys() & new.keys() if old[pk] != new[pk]):
            changed[key] = diff
        if gone := sorted(old.keys() - new.keys()):
            removed[key] = [old[pk] for pk in gone]
    tables = sorted({table for table, _ in (*added, *changed, *removed)})
    if not tables:
        return
    migrator = connections[settings.MIGRATION_DATABASE_ALIAS]
    with transaction.atomic(using=migrator.alias), migrator.cursor() as cursor:
        cursor.execute(f"SET LOCAL lock_timeout = '{CLEANUP_LOCK_TIMEOUT}'")
        for table in tables:
            cursor.execute(
                sql.SQL("ALTER TABLE {} DISABLE TRIGGER USER").format(sql.Identifier(table))
            )
    try:
        with transaction.atomic(using=migrator.alias), migrator.cursor() as cursor:
            cursor.execute(f"SET LOCAL lock_timeout = '{CLEANUP_LOCK_TIMEOUT}'")
            for (table, column), values in added.items():
                cursor.execute(
                    sql.SQL("DELETE FROM {} WHERE {}::text = ANY(%s)").format(
                        sql.Identifier(table), sql.Identifier(column)
                    ),
                    [values],
                )
            for (table, column), rows in changed.items():
                columns = _columns(cursor, table, column)
                for pk, row in rows:
                    cursor.execute(
                        sql.SQL(
                            "UPDATE {table} SET ({columns}) = (SELECT {columns} "
                            "FROM jsonb_populate_record(NULL::{table}, %s::jsonb)) "
                            "WHERE {key}::text = %s"
                        ).format(
                            table=sql.Identifier(table),
                            columns=columns,
                            key=sql.Identifier(column),
                        ),
                        [row, pk],
                    )
            for (table, _column), gone_rows in removed.items():
                for row in gone_rows:
                    cursor.execute(
                        sql.SQL(
                            "INSERT INTO {table} SELECT * FROM "
                            "jsonb_populate_record(NULL::{table}, %s::jsonb)"
                        ).format(table=sql.Identifier(table)),
                        [row],
                    )
    finally:
        with transaction.atomic(using=migrator.alias), migrator.cursor() as cursor:
            cursor.execute(f"SET LOCAL lock_timeout = '{CLEANUP_LOCK_TIMEOUT}'")
            for table in tables:
                cursor.execute(
                    sql.SQL("ALTER TABLE {} ENABLE TRIGGER USER").format(sql.Identifier(table))
                )


def authorize_real_data(scope: str, *, on: bool = True) -> None:
    """Turn a real-data scope on (or off) the way ``manage.py real_data`` does (D11-18), with an
    invented person and reason. Use it under ``committed_db``: the change is written through the
    migrator connection, and the runtime connection sees it only once it is committed."""
    from clinic.operations import realdata

    realdata.change(
        scope, on=on, authorized_by="Example Owner", reason="Invented test authorization"
    )


@pytest.fixture
def committed_db(django_db_setup: None, django_db_blocker: DjangoDbBlocker) -> Iterator[None]:
    with django_db_blocker.unblock():
        before = _snapshot()
        try:
            yield
        finally:
            connections["default"].close()
            _cleanup(before)
            connections.close_all()


# --- two-connection races ---------------------------------------------------------------------


class Runner(threading.Thread):
    """Runs ``fn`` on its own database connection and keeps its result or exception.

    ``backend_pid`` is the process id of the database session the call runs on, recorded before
    ``fn`` starts (None until then), so a race can tell this call's own session from every other
    session of the database."""

    def __init__(self, fn: Callable[[], Any]) -> None:
        super().__init__(daemon=True)
        self.fn = fn
        self.result: Any = None
        self.error: BaseException | None = None
        self.backend_pid: int | None = None

    def run(self) -> None:
        try:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_backend_pid()")
                self.backend_pid = cursor.fetchone()[0]
            self.result = self.fn()
        except BaseException as error:
            self.error = error
        finally:
            connections.close_all()


@dataclass(frozen=True, slots=True)
class LockWait:
    """One session of this database that is waiting for a lock right now: its backend ``pid``, the
    ``event`` it waits on (``tuple``, ``transactionid``, ``advisory``, ``relation``...), how its
    ``statement`` starts, the ``table`` and ``mode`` of the heavyweight tuple lock it already
    holds for the row it queued for (None where it holds none: an insert waiting for a conflicting
    key, a wait on a transaction, an advisory lock), and the backend pids ``blockers`` it waits
    for (``pg_blocking_pids``)."""

    pid: int
    event: str
    statement: str
    table: str | None
    mode: str | None
    blockers: tuple[int, ...]


_LOCK_WAITS = (
    "SELECT a.pid, a.wait_event, left(a.query, 160), c.relname, l.mode, pg_blocking_pids(a.pid) "
    "FROM pg_stat_activity a "
    "LEFT JOIN pg_locks l ON l.pid = a.pid AND l.locktype = 'tuple' AND l.granted "
    "LEFT JOIN pg_class c ON c.oid = l.relation "
    "WHERE a.datname = current_database() AND a.wait_event_type = 'Lock' "
    "AND a.pid <> pg_backend_pid()"
)


def lock_waits(*, session: int | None = None) -> list[LockWait]:
    """The one query of the race harness: the sessions of this database, other than this one,
    that are waiting for a lock (``wait_event_type = 'Lock'``: relation, tuple, transaction-id and
    advisory waits all count), or only the session ``session`` when given.

    Asked on this thread's own connection (the runtime role, like the raced calls, so their wait
    events are visible). The statistics snapshot is cleared first: inside a transaction block
    (this connection not in autocommit) PostgreSQL would otherwise answer from the snapshot of the
    first poll and never see a wait that began later."""
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_stat_clear_snapshot()")
        if session is None:
            cursor.execute(_LOCK_WAITS)
        else:
            cursor.execute(_LOCK_WAITS + " AND a.pid = %s", [session])
        return [
            LockWait(pid, event, statement, table, mode, tuple(blockers))
            for pid, event, statement, table, mode, blockers in cursor.fetchall()
        ]


def blocked_by_a_lock(
    second: Runner, first: Runner | None = None, *, settle: float = 15.0
) -> tuple[bool, list[LockWait], str]:
    """Is the second call blocked by a lock held by the first? Returns the answer, the lock waits
    of the second call's own session seen when it was given, and (when the call is alive but not
    waiting for a lock) where its thread was.

    True only if the second call is still running **and its own database session** is waiting for
    a lock and, when ``first`` is given, the first call's session is among the sessions it waits
    for. A call that is merely slow (a stalled thread, a connection still opening on a busy
    machine) is alive after the join but is not waiting for a lock, so it is not "blocked": it
    used to be, and a race test could then pass with a broken lock; another session's lock wait,
    or a wait for a lock that the first call does not hold, is not its wait either. While the call
    is alive but not yet waiting, the evidence is polled for up to ``settle`` seconds, so a slow
    call that reaches its lock late is still seen; a call that finishes without ever waiting is
    not blocked.
    """
    deadline = time.monotonic() + settle
    while second.is_alive():
        pid = second.backend_pid
        if pid is not None:
            waits = [
                wait
                for wait in lock_waits(session=pid)
                if first is None
                or (first.backend_pid is not None and first.backend_pid in wait.blockers)
            ]
            if waits:
                return True, waits, ""
        if time.monotonic() >= deadline:
            break
        time.sleep(0.02)
    where = ""
    frame = sys._current_frames().get(second.ident or 0) if second.is_alive() else None
    if frame is not None:
        where = "".join(traceback.format_stack(frame)[-6:])
    return False, [], where


@dataclass(slots=True)
class Race:
    first: Runner
    second: Runner
    second_was_blocked: bool
    # What the decision rested on: the lock waits of the second call's session seen, and where a
    # call that was still running without waiting for a lock was (empty when it had finished). For
    # failure messages.
    waits: list[LockWait] = field(default_factory=list)
    stalled_at: str = ""


@dataclass(slots=True)
class SeenRace:
    """A race and where its second call waited (``waits`` is ``race.waits``)."""

    race: Race

    @property
    def waits(self) -> list[LockWait]:
        return self.race.waits

    def waited_for_update_of(self, table: str) -> bool:
        """The second call queued for one row of ``table`` in a SELECT ... FOR UPDATE (its waiter
        holds AccessExclusiveLock on the tuple, where a FOR NO KEY UPDATE waiter holds
        ExclusiveLock)."""
        return [
            (wait.statement.startswith(f'SELECT "{table}".'), wait.table, wait.mode)
            for wait in self.waits
        ] == [(True, table, "AccessExclusiveLock")]


def run_concurrently(*fns: Callable[[], Any], timeout: float = 30) -> list[Runner]:
    runners = [Runner(fn) for fn in fns]
    for runner in runners:
        runner.start()
    for runner in runners:
        runner.join(timeout)
        if runner.is_alive():
            raise TimeoutError("A concurrent database call did not finish.")
    return runners


def race_when(
    holding: threading.Event,
    release: threading.Event,
    one: Runner,
    second: Callable[[], Any],
    *,
    wait: float,
    what: str,
) -> Race:
    """Start ``one``; once it holds (``holding`` is set) start ``second``, decide from lock waits
    whether the second call is blocked by ``one``, then release ``one`` and let both finish.
    The one place that decides (``hold_then_race`` and ``pause_then_race`` call it)."""
    one.start()
    while not holding.wait(0.05):
        if not one.is_alive():
            raise AssertionError(f"The first call ended before {what}: {one.error!r}")
    two = Runner(second)
    two.start()
    two.join(wait)
    blocked, waits, where = blocked_by_a_lock(two, one)
    release.set()
    one.join(30)
    two.join(30)
    if one.is_alive() or two.is_alive():
        raise TimeoutError("A raced database call did not finish.")
    return Race(first=one, second=two, second_was_blocked=blocked, waits=waits, stalled_at=where)


def hold_then_race(
    first: Callable[[], Any], second: Callable[[], Any], *, wait: float = 0.6
) -> Race:
    holding, release = threading.Event(), threading.Event()

    def held() -> Any:
        with transaction.atomic():
            result = first()
            holding.set()
            if not release.wait(30):
                raise TimeoutError("The test never released the first transaction.")
        return result

    return race_when(
        holding, release, Runner(held), second, wait=wait, what="holding its transaction"
    )


def race_and_see(
    first: Callable[[], Any], second: Callable[[], Any], *, wait: float = 0.6
) -> SeenRace:
    """``hold_then_race`` that returns the race with its lock waits (``SeenRace.waits``)."""
    return SeenRace(hold_then_race(first, second, wait=wait))
