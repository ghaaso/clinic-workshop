"""Sign-in throttle: slow password guessing without letting an outsider shut a person out
(F-S01-1, D01-23).

Wrong passwords are counted in three kinds of counter, each a ``SignInThrottle`` row:

- ``pair``: one account from one *source*. The source is a known device of the account (a
  browser where that account completed a sign-in, recognised by the signed cookie
  ``clinic_device``) or else the client address. Five failures pause that account from that
  source only.
- ``account``: one account from every source that is not one of its known devices. Ten
  failures in a window close the account to those sources; known devices are neither counted
  nor stopped here, so someone guessing from many addresses is capped without stopping the
  person on a browser they signed in on before.
- ``address``: one client address across every name, known or not, for sources that are not a
  known device. Twenty failures pause that address for those sources.

A full counter pauses for ``CLINIC_LOCKOUT_MINUTES``. After its first pause a counter is
*struck*: every failure after a pause has ended pauses it again at once, so guesses stay
capped (review finding N5), until a correct sign-in from that source clears a pair counter, the
console clears it, or ``CLINIC_SIGNIN_FORGET_HOURS`` pass without a failure. An unstruck
counter starts again after ``CLINIC_SIGNIN_WINDOW_MINUTES`` (fixed windows, so up to about
twice a limit fits around a window boundary).

While the account counter is struck, a failure *spends* its source: the source's pair counter
is struck and paused for ``CLINIC_SIGNIN_SPENT_MINUTES``, and so is each later failure from it
while the account counter stays struck. Only a source that had not been spent pauses the
account again at once; a spent source's failures are still counted in the account counter's
window. So no source holds an account closed more than once until it is forgotten (a day
without a failure): keeping a person out of new devices takes either a fresh source per
15-minute pause (about 96 a day, reusable daily) or ten counted failures per account pause
from spent sources, each counted once per spent pause (40 sources at 60 minutes; this needs
the window no longer than the pause and the spent pause no shorter, which a test pins)
(identity follow-up gate, GI-01). A spent source is paused, never refused for longer, so
the person's own typo on a new browser costs that address one spent pause, not a day (gate
re-review N1). A paused attempt is refused without looking at the password, so a guess is
never confirmed while paused; the refusal is the same message as any failure.

A device tag is a keyed digest of the account's username key *and its session generation*, so
a password change or reset, an MFA reset or replacement and deactivation end every known
device of the account; a browser is remembered only when a sign-in is complete (after the
second step for an account that has one, and not on a temporary password).

Counters are keyed by a digest of the username key, never the typed name, and treat unknown
names exactly like real accounts, so the throttle reveals nothing about which names exist.

Audit throttle: the first failure of a pair counter's window and every pause write an event
(with the client address and the request id when the request has one; a first failure that
spends its source is written as that pause, ``signin.throttled`` with ``spent``); the rest
are counted in ``unreported`` and written as one ``signin.failed_summary`` event when the
counter is cleared, starts a new window, or expires. No sleep is used anywhere: the web
process has two synchronous workers, and a delay inside a request would let an attacker occupy
them.

The request id is ``request.request_id`` when the S11 request-log middleware has set it (the
proxy's X-Request-ID); without it events carry an empty id.
"""

from __future__ import annotations

import ipaddress
import re
import secrets
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Final

from django.conf import settings
from django.core import signing
from django.db import transaction
from django.db.models import F, Q
from django.http import HttpRequest, HttpResponse
from django.utils.crypto import salted_hmac

from clinic.identity.models import IdentityEvent, SignInThrottle, User

DEVICE_COOKIE: Final = "clinic_device"
# The whole site (identity follow-up gate, GI-02): the password change completes a sign-in
# outside /login/ and must see the browser's cookie to keep its device id and other accounts.
DEVICE_COOKIE_PATH: Final = "/"
DEVICE_ACCOUNTS_KEPT: Final = 8  # a shared front-desk browser remembers this many accounts
_DEVICE_SALT: Final = "clinic.identity.throttle.device"
_DEVICE_TAG_SALT: Final = "clinic.identity.throttle.device-account"
_TAG_SALT: Final = "clinic.identity.throttle.account"
_DEVICE_ID: Final = re.compile(r"[A-Za-z0-9_-]{16,64}")
_TAG: Final = re.compile(r"[0-9a-f]{20}")
_REQUEST_ID: Final = re.compile(r"[A-Za-z0-9_-]{1,64}")
PRUNE_BATCH: Final = 50

PAIR, ACCOUNT, ADDRESS = "pair", "account", "address"


@dataclass(frozen=True, slots=True)
class SignInOrigin:
    """Where one sign-in attempt comes from: the client address (or IPv6 /64), the device id
    and device tags of a valid device cookie, and the request id."""

    address: str = "-"
    device: str = ""
    device_accounts: frozenset[str] = field(default_factory=frozenset)
    request_id: str = ""


def account_tag(username_key: str) -> str:
    """A keyed digest of the username key: rows never hold the typed name."""
    return salted_hmac(_TAG_SALT, username_key, algorithm="sha256").hexdigest()[:20]


def device_tag(user: User) -> str:
    """What a device cookie lists for an account; it changes with the session generation."""
    return _tag_at(user, user.session_generation)


def _tag_at(user: User, generation: int) -> str:
    value = f"{user.username_key}:{generation}"
    return salted_hmac(_DEVICE_TAG_SALT, value, algorithm="sha256").hexdigest()[:20]


@dataclass(frozen=True, slots=True)
class _Attempt:
    """One attempt's counters: whether the source is a known device of the account, and the
    keys of the counters it touches."""

    known: bool
    keys: dict[str, str]


def _attempt(username_key: str, user: User | None, origin: SignInOrigin) -> _Attempt:
    tag = account_tag(username_key)
    known = user is not None and bool(origin.device) and device_tag(user) in origin.device_accounts
    if known:
        return _Attempt(True, {PAIR: f"p|{tag}|d:{origin.device}"})
    keys = {
        PAIR: f"p|{tag}|a:{origin.address}",
        ACCOUNT: f"u|{tag}",
        ADDRESS: f"a|{origin.address}",
    }
    return _Attempt(False, keys)


def known_source(username_key: str, user: User, origin: SignInOrigin) -> bool:
    return _attempt(username_key, user, origin).known


# --- the request side -------------------------------------------------------------------------


def client_address(request: HttpRequest) -> str:
    """The client's address for counting: behind the proxy the last X-Forwarded-For value (the
    proxy overwrites the header), otherwise REMOTE_ADDR, grouped by :func:`counted_address`."""
    if settings.CLINIC_CLIENT_ADDRESS_FROM_PROXY:
        raw = str(request.META.get("HTTP_X_FORWARDED_FOR", "")).rsplit(",", 1)[-1].strip()
    else:
        raw = str(request.META.get("REMOTE_ADDR", ""))
    return counted_address(raw)


def counted_address(raw: str) -> str:
    """How an address is counted: IPv4 as it is, IPv6 per /64 (one connection usually holds a
    whole /64), an IPv4-mapped IPv6 address as its IPv4 address. Anything unparsable is ``-``."""
    try:
        address = ipaddress.ip_address(raw.strip())
    except ValueError:
        return "-"
    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped is not None:
            return str(address.ipv4_mapped)
        return str(ipaddress.ip_network(f"{address}/64", strict=False))
    return str(address)


def request_id(request: HttpRequest) -> str:
    value = getattr(request, "request_id", "")
    return value if isinstance(value, str) and _REQUEST_ID.fullmatch(value) else ""


def _read_device(request: HttpRequest) -> tuple[str, tuple[str, ...]]:
    """The device id and device tags (newest first) of a valid device cookie, else empty."""
    raw = request.COOKIES.get(DEVICE_COOKIE, "")
    if not raw:
        return "", ()
    try:
        data = signing.loads(
            raw, salt=_DEVICE_SALT, max_age=timedelta(days=settings.CLINIC_SIGNIN_DEVICE_DAYS)
        )
    except signing.BadSignature:
        return "", ()
    device = data.get("d") if isinstance(data, dict) else None
    tags = data.get("a") if isinstance(data, dict) else None
    if (
        not isinstance(device, str)
        or not _DEVICE_ID.fullmatch(device)
        or not isinstance(tags, list)
    ):
        return "", ()
    return device, tuple(t for t in tags if isinstance(t, str) and _TAG.fullmatch(t))


def origin_for(request: HttpRequest) -> SignInOrigin:
    device, tags = _read_device(request)
    return SignInOrigin(client_address(request), device, frozenset(tags), request_id(request))


def remember_device(request: HttpRequest, response: HttpResponse, user: User) -> None:
    """After a completed sign-in, add the account to this browser's device cookie (newest
    first, at most ``DEVICE_ACCOUNTS_KEPT``). The cookie grants nothing by itself: it only gives
    the account's sign-ins from this browser their own counter."""
    device, previous = _read_device(request)
    tag = device_tag(user)
    # The account's tags of earlier session generations are dead: drop them so they do not
    # push a colleague's account off a shared browser (gate re-review N4).
    dead = {_tag_at(user, generation) for generation in range(user.session_generation)[-50:]}
    tags = [tag, *(t for t in previous if t != tag and t not in dead)][:DEVICE_ACCOUNTS_KEPT]
    value = signing.dumps(
        {"d": device or secrets.token_urlsafe(18), "a": tags}, salt=_DEVICE_SALT, compress=True
    )
    response.set_cookie(
        DEVICE_COOKIE,
        value,
        max_age=settings.CLINIC_SIGNIN_DEVICE_DAYS * 86400,
        path=DEVICE_COOKIE_PATH,
        secure=settings.SESSION_COOKIE_SECURE,
        httponly=True,
        samesite="Lax",
    )


# --- counters ---------------------------------------------------------------------------------


def _limit(kind: str) -> int:
    return int(
        {
            PAIR: settings.CLINIC_SIGNIN_SOURCE_LIMIT,
            ACCOUNT: settings.CLINIC_SIGNIN_ACCOUNT_LIMIT,
            ADDRESS: settings.CLINIC_SIGNIN_ADDRESS_LIMIT,
        }[kind]
    )


def _window() -> timedelta:
    return timedelta(minutes=settings.CLINIC_SIGNIN_WINDOW_MINUTES)


def _pause() -> timedelta:
    return timedelta(minutes=settings.CLINIC_LOCKOUT_MINUTES)


def _spent() -> timedelta:
    return timedelta(minutes=settings.CLINIC_SIGNIN_SPENT_MINUTES)


def _expiry(row: SignInThrottle) -> datetime:
    if row.struck:
        forget = row.last_failure_at + timedelta(hours=settings.CLINIC_SIGNIN_FORGET_HOURS)
        return max(forget, row.blocked_until or forget)
    return row.window_started + _window()


def _paused(row: SignInThrottle | None, at: datetime) -> bool:
    return row is not None and row.blocked_until is not None and row.blocked_until > at


def refusal(username_key: str, user: User | None, origin: SignInOrigin, at: datetime) -> str | None:
    """The counter that pauses this attempt (``pair``, ``address`` or ``account``), or None.

    The caller refuses a paused attempt without checking the password and calls
    :func:`count_refusal`. A known device of the account is checked against its own pair
    counter only."""
    attempt = _attempt(username_key, user, origin)
    rows = {row.kind: row for row in SignInThrottle.objects.filter(key__in=attempt.keys.values())}
    for kind in (PAIR, ADDRESS, ACCOUNT):
        if kind in attempt.keys and _paused(rows.get(kind), at):
            return kind
    return None


def count_refusal(username_key: str, user: User | None, origin: SignInOrigin, kind: str) -> None:
    """A refused (paused) attempt: counted on the pausing row, never an event of its own."""
    key = _attempt(username_key, user, origin).keys[kind]
    SignInThrottle.objects.filter(key=key).update(unreported=F("unreported") + 1)


def _locked_row(
    key: str, kind: str, at: datetime, *, address: str, target: User | None
) -> SignInThrottle:
    row = SignInThrottle.objects.select_for_update().filter(key=key).first()
    if row is None:
        row, created = SignInThrottle.objects.get_or_create(
            key=key,
            defaults={
                "kind": kind,
                "window_started": at,
                "last_failure_at": at,
                "address": address,
                "target_user": target,
                "expires_at": at + _window(),
            },
        )
        if not created:  # another request created it first
            row = SignInThrottle.objects.select_for_update().get(key=key)
    return row


def record_failure(
    username_key: str, origin: SignInOrigin, at: datetime, *, target: User | None
) -> list[str]:
    """Count one wrong password and write the events the audit throttle allows. Returns the
    kinds of counter this failure paused."""
    attempt = _attempt(username_key, target, origin)
    paused: list[str] = []
    events: list[dict[str, Any]] = []
    # Pruning commits on its own first, so its row locks are never held while this attempt
    # takes its own (identity follow-up review, P2-2).
    prune(at)
    with transaction.atomic():
        # One lock order for every request (sorted keys), so two requests never wait on each
        # other; nothing else in this transaction locks a throttle row.
        rows: dict[str, SignInThrottle] = {}
        for kind, key in sorted(attempt.keys.items(), key=lambda item: item[1]):
            rows[kind] = _locked_row(
                key,
                kind,
                at,
                address="" if kind == ACCOUNT else origin.address,
                target=None if kind == ADDRESS else target,
            )
        for row in rows.values():
            if row.expires_at <= at:  # forgotten, but not pruned yet: start it afresh
                if row.unreported:
                    events.append(_summary_event(row))
                row.failures, row.unreported, row.window_started = 0, 0, at
                row.struck, row.blocked_until = False, None
        fresh_source = not rows[PAIR].struck  # this source has not been spent yet
        # A request that passed the unlocked pause check while another request from the same
        # source paused it (the two-worker race) is counted on its source only, so a spent
        # source cannot put two failures into the account window per pause (re-review 2, P2).
        raced = _paused(rows[PAIR], at)
        first = False
        # The account first, so the pair knows whether this failure spends its source.
        for kind in (k for k in (ACCOUNT, ADDRESS, PAIR) if k in rows):
            row = rows[kind]
            if kind == ACCOUNT and raced:
                continue
            rolls = kind == ACCOUNT or not row.struck
            if rolls and at >= row.window_started + _window():
                if row.unreported:  # summarise the window that ends (review P3-10)
                    events.append(_summary_event(row))
                row.failures, row.unreported, row.window_started = 0, 0, at
            row.failures += 1
            row.last_failure_at = at
            again = row.struck and (kind != ACCOUNT or fresh_source)
            spends = kind == PAIR and ACCOUNT in rows and rows[ACCOUNT].struck and not raced
            if spends:
                # A failure while the account counter is struck spends this source (GI-01): a
                # spent source cannot pause the account again at once, and is paused longer.
                until = at + _spent()
                if row.blocked_until is None or row.blocked_until < until:
                    row.blocked_until, row.struck = until, True
                    paused.append(kind)
                    events.append(_pause_event(kind, row, origin, target, spent=True))
            elif not _paused(row, at) and (again or row.failures >= _limit(kind)):
                row.blocked_until = at + _pause()
                row.struck = True
                paused.append(kind)
                events.append(_pause_event(kind, row, origin, target))
            if kind == PAIR:
                first = row.failures == 1 and not row.struck
        pair = rows[PAIR]
        if first:
            events.append(_failure_event(origin, target, attempt, pair))
        elif not paused:
            pair.unreported += 1
        for row in rows.values():
            row.expires_at = _expiry(row)
            row.save()
        for event in events:
            IdentityEvent.objects.create(at=at, **event)
    return paused


def record_success(username_key: str, user: User, origin: SignInOrigin, at: datetime) -> int:
    """A correct password from this source clears its pair counter (never the account or
    address counters: an attacker's own correct sign-in must not reset what it counts). Returns
    the failures the counter held."""
    key = _attempt(username_key, user, origin).keys[PAIR]
    with transaction.atomic():
        row = SignInThrottle.objects.select_for_update().filter(key=key).first()
        if row is None:
            return 0
        if row.unreported:
            IdentityEvent.objects.create(at=at, **_summary_event(row))
        row.delete()
    return row.failures


def clear_account(username_key: str, at: datetime) -> int:
    """The console's unlock and the password resets: forget the account's pair and account
    counters (after summarising them). Address counters are left: they count other names too."""
    tag = account_tag(username_key)
    with transaction.atomic():
        rows = list(
            SignInThrottle.objects.select_for_update()
            .filter(Q(key=f"u|{tag}") | Q(key__startswith=f"p|{tag}|"))
            .order_by("key")  # the same lock order as record_failure (review P3-6)
        )
        for row in rows:
            if row.unreported:
                IdentityEvent.objects.create(at=at, **_summary_event(row))
            row.delete()
    return len(rows)


def clear_address(address: str, at: datetime) -> int:
    """The console's ``unlock_address``: forget one address's counter across names (after
    summarising it). Pair counters at that address are cleared per account by
    ``unlock_account``."""
    with transaction.atomic():
        rows = list(SignInThrottle.objects.select_for_update().filter(key=f"a|{address}"))
        for row in rows:
            if row.unreported:
                IdentityEvent.objects.create(at=at, **_summary_event(row))
            row.delete()
    return len(rows)


def prune(at: datetime) -> int:
    """Delete expired counters, summarising unreported failures first: a bounded batch in its
    own transaction, in key order, skipping rows another request holds."""
    with transaction.atomic():
        rows = list(
            SignInThrottle.objects.select_for_update(skip_locked=True)
            .filter(expires_at__lte=at)
            .order_by("key")[:PRUNE_BATCH]
        )
        for row in rows:
            if row.unreported:
                IdentityEvent.objects.create(at=at, **_summary_event(row))
            row.delete()
    return len(rows)


# --- events -----------------------------------------------------------------------------------


def _failure_event(
    origin: SignInOrigin, target: User | None, attempt: _Attempt, row: SignInThrottle
) -> dict[str, Any]:
    return {
        "action": "signin.failed",
        "outcome": "denied",
        "target_user": target,
        "request_id": origin.request_id,
        "detail": {
            "known": target is not None,
            "address": origin.address,
            "source": "device" if attempt.known else "address",
            "failures": row.failures,
            "note": "later failures in this window are summarised, not recorded one by one",
        },
    }


def _pause_event(
    kind: str,
    row: SignInThrottle,
    origin: SignInOrigin,
    target: User | None,
    *,
    spent: bool = False,
) -> dict[str, Any]:
    return {
        "action": "signin.throttled",
        "outcome": "denied",
        "target_user": None if kind == ADDRESS else target,
        "request_id": origin.request_id,
        "detail": {
            "counter": kind,
            "failures": row.failures,
            "address": origin.address,
            "until": row.blocked_until.isoformat() if row.blocked_until else "",
            **({"known": target is not None} if kind != ADDRESS else {}),
            **({"spent": True} if spent else {}),
        },
    }


def _summary_event(row: SignInThrottle) -> dict[str, Any]:
    return {
        "action": "signin.failed_summary",
        "outcome": "denied",
        "target_user_id": row.target_user_id,
        "detail": {
            "counter": row.kind,
            "failures": row.failures,
            "not_recorded_singly": row.unreported,
            "address": row.address,
            "from": row.window_started.isoformat(),
            "last": row.last_failure_at.isoformat(),
        },
    }
