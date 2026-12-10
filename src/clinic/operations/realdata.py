"""The owner's authorization of real data, in two scopes (D11-18).

Until the owner authorizes it, the opening importer accepts synthetic files only (D10-05) and a
staff record needs a synthetic code and label (D08-02). Each scope is authorized separately,
because the clinic may pilot stock and purchases before pay:

- ``opening_imports``: real labels, headers, file names, source codes and texts in S10;
- ``staff_records``: a real staff code and label in S08.

The state is the latest row of ``RealDataAuthorization`` for the scope; no row means off, so it
is off in every settings module, in tests and on a freshly migrated database. Only the migrator
role can write a row (migration operations 0007), and only ``change`` writes one, through the
``migrator`` alias, which the production web process does not have (D00-16; a local
development process has it, and only the absence of any caller there keeps the screens from
it): the console command
``manage.py real_data`` is the one way to turn a scope on or off. Turning a scope off deletes and
hides nothing already stored; from then on new real data in that scope is refused again.

Who may give the instruction is the clinic's decision (Q-11): the command records the name of
the person authorizing and a mandatory reason, and access to the host's migrator credentials is
what lets someone run it.
"""

from __future__ import annotations

import getpass
from dataclasses import dataclass
from datetime import datetime
from typing import Final

from django.conf import settings
from django.db import DatabaseError, transaction
from django.db.models import Max
from django.db.transaction import TransactionManagementError

from clinic.operations.models import REAL_DATA_SCOPES, AuditEvent, RealDataAuthorization
from clinic.shared import clock
from clinic.shared.errors import ClinicError, ErrorCode

OPENING_IMPORTS: Final = "opening_imports"
STAFF_RECORDS: Final = "staff_records"
SCOPE_LABELS: Final = dict(REAL_DATA_SCOPES)
CONSOLE_ACTOR: Final = "console:real-data"
NAME_LIMIT: Final = 120
REASON_LIMIT: Final = 300


def allowed(scope: str, *, using: str = "default") -> bool:
    """Whether real data is authorized in ``scope`` now (its latest row is "on")."""
    if scope not in SCOPE_LABELS:
        raise ValueError(f"unknown real-data scope {scope!r}")
    latest = (
        RealDataAuthorization.objects.using(using)
        .filter(scope=scope)
        .order_by("-id")
        .values_list("state", flat=True)
        .first()
    )
    return latest == "on"


def synthetic_everywhere() -> bool:
    """Whether no scope is on: the only state in which a screen may say that the data here is
    synthetic only. Unknown (the database cannot answer, for example on an error page) is
    False, so nothing claims it."""
    try:
        return not RealDataAuthorization.objects.filter(
            id__in=RealDataAuthorization.objects.values("scope")
            .annotate(latest=Max("id"))
            .values("latest"),
            state="on",
        ).exists()
    except (DatabaseError, TransactionManagementError):
        return False


@dataclass(frozen=True, slots=True)
class ScopeState:
    scope: str
    label: str
    on: bool
    latest: RealDataAuthorization | None


def states(*, using: str = "default") -> list[ScopeState]:
    """Every scope with its state and its latest change (None: never authorized)."""
    found = []
    for scope, label in REAL_DATA_SCOPES:
        latest = (
            RealDataAuthorization.objects.using(using).filter(scope=scope).order_by("-id").first()
        )
        found.append(ScopeState(scope, label, latest is not None and latest.state == "on", latest))
    return found


def history(*, using: str = "default") -> list[RealDataAuthorization]:
    return list(RealDataAuthorization.objects.using(using).order_by("-id"))


def _invalid(message: str) -> ClinicError:
    return ClinicError(ErrorCode.INVALID_VALUE, message)


def change(
    scope: str,
    *,
    on: bool,
    authorized_by: str,
    reason: str,
    at: datetime | None = None,
    console_user: str | None = None,
) -> RealDataAuthorization:
    """Turn ``scope`` on or off from the server console, with an audit event in the same
    transaction. Needs the migrator alias (the schema owner's connection): the runtime role
    cannot write the authorization, so this fails in the web process by design."""
    if scope not in SCOPE_LABELS:
        raise _invalid(f"Unknown scope {scope!r}; the scopes are {', '.join(SCOPE_LABELS)}.")
    name = " ".join(authorized_by.split())
    why = " ".join(reason.split())
    if not name:
        raise _invalid("Name the person who authorizes this (--by).")
    if not why:
        raise _invalid("A reason is required (--reason).")
    if len(name) > NAME_LIMIT:
        raise _invalid(f"The name is at most {NAME_LIMIT} characters.")
    if len(why) > REASON_LIMIT:
        raise _invalid(f"The reason is at most {REASON_LIMIT} characters.")
    alias = settings.MIGRATION_DATABASE_ALIAS
    if alias not in settings.DATABASES:
        raise _invalid(
            "This process has no migrator connection. Run the command on the host with the "
            "migration settings (the runbook says how); the web process cannot change it."
        )
    moment = at or clock.now()
    if console_user is None:
        try:
            console_user = getpass.getuser()
        except (KeyError, OSError):  # no user name in the environment
            console_user = ""
    state = "on" if on else "off"
    with transaction.atomic(using=alias):
        # One change at a time: two consoles cannot both read "off" and both write "on".
        with transaction.get_connection(alias).cursor() as cursor:
            cursor.execute(
                "LOCK TABLE clinic_operations_realdataauthorization IN SHARE ROW EXCLUSIVE MODE"
            )
        if allowed(scope, using=alias) == on:
            raise _invalid(f"Real data in {SCOPE_LABELS[scope]} is already {state}; nothing done.")
        row = RealDataAuthorization.objects.using(alias).create(
            scope=scope,
            state=state,
            at=moment,
            authorized_by=name,
            reason=why,
            console_user=(console_user or "")[:64],
        )
        AuditEvent.objects.using(alias).create(
            at=moment,
            action=f"operations.real_data.{state}",
            outcome="ok",
            classification="security",
            actor_label=CONSOLE_ACTOR,
            reason=why,
            change={
                "scope": scope,
                "state": state,
                "authorized_by": name,
                "console_user": row.console_user,
                "authorization": str(row.pk),
            },
        )
    return row
