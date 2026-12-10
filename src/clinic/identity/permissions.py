"""Who may do what, right now: effective capabilities, the per-request Authority and the
view decorator that every route uses (deny by default, server-enforced).

A capability is effective for a person when a grant of it is unrevoked, inside its window,
reviewed (for privileged and restricted names), the account is active, and either the name is
ordinary or the session has passed MFA. A delegation adds a capability the delegator still
holds directly, only for its window, and never a restricted one.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from functools import wraps
from typing import Any, Final

from django.conf import settings
from django.db.models import Q
from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect
from django.utils.http import url_has_allowed_host_and_scheme, urlencode

from clinic.identity import capabilities as registry
from clinic.identity.models import CapabilityGrant, Delegation, User
from clinic.shared import clock
from clinic.shared.errors import ClinicError, ErrorCode

SESSION_GENERATION_KEY: Final = "clinic_session_generation"
SESSION_MFA_KEY: Final = "clinic_mfa_generation"
SESSION_STARTED_KEY: Final = "clinic_session_started"


def _grant_filter(at: datetime) -> Q:
    return (
        Q(revoked_at__isnull=True)
        & Q(effective_from__lte=at)
        & (Q(effective_until__isnull=True) | Q(effective_until__gt=at))
    )


def _held_directly(user: User, at: datetime) -> set[str]:
    """Names with an unrevoked, in-window, (where needed) reviewed grant; MFA is not applied.

    A grant that rests on a written self-approval exception lapses if nobody else has done
    the follow-up review within CLINIC_FOLLOWUP_DAYS. Console grants (the maintainer's
    bootstrap) do not lapse; they are listed for follow-up on the People screen instead, so a
    one-person clinic is never locked out of its own installation.
    """
    names: set[str] = set()
    limit = timedelta(days=settings.CLINIC_FOLLOWUP_DAYS)
    rows = CapabilityGrant.objects.filter(_grant_filter(at), user=user)
    for grant in rows:
        name = grant.capability_id
        # Held at ``at`` only if already reviewed by then: a grant confirmed later was still
        # pending at ``at`` (G03-16; S03's approval-time check needs no local rule).
        if registry.needs_review(name) and (grant.reviewed_at is None or grant.reviewed_at > at):
            continue
        if (
            grant.origin == "app"
            and grant.review_exception_note
            and grant.followup_reviewed_at is None
            and grant.reviewed_at is not None
            and at > grant.reviewed_at + limit
        ):
            continue
        names.add(name)
    return names


def _held_by_delegation(user: User, at: datetime) -> set[str]:
    names: set[str] = set()
    rows = Delegation.objects.filter(
        delegate=user,
        revoked_at__isnull=True,
        starts_at__lte=at,
        ends_at__gt=at,
        delegator__is_active=True,
    ).select_related("delegator")
    for row in rows:
        name = row.capability_id
        if not registry.can_delegate(name):
            continue
        if registry.needs_review(name) and (row.reviewed_at is None or row.reviewed_at > at):
            continue
        # Cover ends the moment the delegator loses the capability themselves.
        if name in _held_directly(row.delegator, at):
            names.add(name)
    return names


def effective_capabilities(
    user: User | None, *, mfa_verified: bool, at: datetime | None = None
) -> frozenset[str]:
    if user is None or not user.is_active:
        return frozenset()
    moment = at or clock.now()
    held = _held_directly(user, moment) | _held_by_delegation(user, moment)
    if not mfa_verified:
        held = {name for name in held if not registry.needs_mfa(name)}
    return frozenset(held)


def holds_privileged(
    user: User, at: datetime | None = None, *, restricted_only: bool = False
) -> bool:
    """Whether any privileged (or, with ``restricted_only``, restricted) grant or cover is
    pending, effective or merely future-dated. Anything not revoked and not yet over counts, so
    a reset cannot be aimed at someone whose privileged access has not started."""
    moment = at or clock.now()
    grants = CapabilityGrant.objects.filter(user=user, revoked_at__isnull=True).filter(
        Q(effective_until__isnull=True) | Q(effective_until__gt=moment)
    )
    delegated = Delegation.objects.filter(
        delegate=user, revoked_at__isnull=True, ends_at__gt=moment
    )
    names = [*grants.values_list("capability_id", flat=True)]
    names += [*delegated.values_list("capability_id", flat=True)]
    if restricted_only:
        return any(registry.level_of(name) is registry.Level.RESTRICTED for name in names)
    return any(registry.needs_mfa(name) for name in names)


def ever_held_privileged(user: User, *, restricted_only: bool = False) -> bool:
    """Whether any privileged or restricted grant or cover was ever created for the person,
    in any state: effective, expired, revoked, rejected, or still pending. Revoking or rejecting
    access does not make a person ordinary again for the purpose of credential resets (gate
    findings G01-01 and V1): a pending grant that someone revokes would otherwise let a user
    manager reset the person's credentials and wait for the grant to be made again."""
    names = [
        *CapabilityGrant.objects.filter(user=user).values_list("capability_id", flat=True),
        *Delegation.objects.filter(delegate=user).values_list("capability_id", flat=True),
    ]
    if restricted_only:
        return any(registry.level_of(name) is registry.Level.RESTRICTED for name in names)
    return any(registry.needs_mfa(name) for name in names)


@dataclass(slots=True)
class Authority:
    """The acting person for one request: who, whether MFA passed, which capabilities."""

    user: User | None
    mfa_verified: bool = False
    at: datetime = field(default_factory=lambda: clock.now())
    _caps: frozenset[str] | None = None

    @property
    def authenticated(self) -> bool:
        return self.user is not None and self.user.is_active

    @property
    def capabilities(self) -> frozenset[str]:
        if self._caps is None:
            self._caps = effective_capabilities(
                self.user, mfa_verified=self.mfa_verified, at=self.at
            )
        return self._caps

    def has(self, *names: str) -> bool:
        for name in names:
            if not registry.is_known(name):
                raise KeyError(f"Unknown capability {name!r}")
        return all(name in self.capabilities for name in names)

    def require(self, *names: str) -> None:
        """Raise FORBIDDEN unless every named capability is effective. Deny by default."""
        if not self.authenticated:
            raise ClinicError(ErrorCode.AUTH_EXPIRED, "Sign in again to continue.")
        if not self.has(*names):
            raise ClinicError(
                ErrorCode.FORBIDDEN,
                "You cannot perform or view this.",
                suggested_next_action="Ask the person who manages access.",
            )

    def refresh(self) -> None:
        self._caps = None


def wants_json(request: HttpRequest) -> bool:
    return request.path.startswith("/api/") or "application/json" in request.headers.get(
        "Accept", ""
    )


def error_response(request: HttpRequest, error: ClinicError) -> HttpResponse:
    from clinic.ui.responses import render_error

    return render_error(request, error)


def requires(
    *names: str, tried: Sequence[Sequence[str]] = ()
) -> Callable[[Callable[..., HttpResponse]], Callable[..., HttpResponse]]:
    """Gate a view on capabilities. Unauthenticated callers are sent to sign in (401 for JSON);
    signed-in callers without the capability get FORBIDDEN and a recorded refusal.

    A route several capability sets open names the whole list in ``tried`` (every alternative,
    each a tuple that must all be held); the refusal event then lists all of them in its detail
    instead of only the first set it was guarded with."""
    for name in (*names, *(name for alternative in tried for name in alternative)):
        if not registry.is_known(name):
            raise KeyError(f"Unknown capability {name!r}")

    def decorate(view: Callable[..., HttpResponse]) -> Callable[..., HttpResponse]:
        @wraps(view)
        def wrapped(request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
            authority: Authority = request.authority  # type: ignore[attr-defined]
            if not authority.authenticated:
                if wants_json(request):
                    from clinic.ui.responses import render_error

                    return render_error(
                        request, ClinicError(ErrorCode.AUTH_EXPIRED, "Sign in again to continue.")
                    )
                target = urlencode({"next": request.get_full_path()})
                return redirect(f"/login/?{target}")
            try:
                authority.require(*names)
            except ClinicError as error:
                from clinic.identity import services

                services.record_event(
                    "access.denied",
                    outcome="denied",
                    actor=authority.user,
                    capability=",".join(names),
                    detail={
                        "path": request.path,
                        "method": request.method,
                        **({"alternatives": [list(a) for a in tried]} if tried else {}),
                    },
                )
                return error_response(request, error)
            return view(request, *args, **kwargs)

        return wrapped

    return decorate


def safe_next(request: HttpRequest, default: str = "/start/") -> str:
    target = request.POST.get("next") or request.GET.get("next") or default
    if url_has_allowed_host_and_scheme(
        target, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ):
        return target
    return default
