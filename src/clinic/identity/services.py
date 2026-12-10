"""Identity commands: sign-in, MFA, recovery, grants, delegation, leavers.

Every command takes an :class:`Authority` (the acting, authenticated person and the
capabilities effective in their session) or, for the maintainer's console path, a labelled
console actor. Refusals are ``ClinicError`` and are recorded as ``IdentityEvent`` rows with
outcome ``denied``; successes are recorded with outcome ``ok``. No event carries a password,
a one-time code, a recovery code or a secret.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
from datetime import datetime, timedelta
from typing import Any, Final

from django.conf import settings
from django.contrib.auth.hashers import check_password, make_password
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import F

from clinic.identity import capabilities as registry
from clinic.identity import throttle, totp
from clinic.identity.models import (
    Capability,
    CapabilityGrant,
    Delegation,
    IdentityEvent,
    RecoveryCode,
    User,
    normalize_username,
    valid_username,
)
from clinic.identity.permissions import Authority, ever_held_privileged, holds_privileged
from clinic.shared import clock
from clinic.shared.errors import ClinicError, ErrorCode

RECOVERY_CODE_COUNT: Final = 10
CONSOLE_ACTOR: Final = "console:maintainer"
# The same words for every refusal (unknown name, wrong password, paused, locked, inactive).
SIGN_IN_REFUSED: Final = (
    "The username or password is not right, or sign-in is paused after repeated failures. "
    "Try again later or from a device you have used before."
)
# For a signed-in person whose account is locked by wrong codes or current passwords: they
# already passed the password, so the message can say what happened (review P3-7).
ACCOUNT_LOCKED: Final = (
    "This account is locked for a while after repeated wrong codes or passwords. Try again "
    "later, or ask the person who manages access."
)
_DUMMY_HASH: Final = make_password("dummy-password-for-timing")


# --- events -----------------------------------------------------------------------------------


def record_event(
    action: str,
    *,
    outcome: str = "ok",
    actor: User | None = None,
    actor_label: str = "",
    target: User | None = None,
    capability: str = "",
    detail: dict[str, Any] | None = None,
    request_id: str = "",
    at: datetime | None = None,
) -> IdentityEvent:
    return IdentityEvent.objects.create(
        at=at or clock.now(),
        action=action,
        outcome=outcome,
        actor=actor,
        actor_label=actor_label,
        target_user=target,
        capability=capability,
        detail=detail or {},
        request_id=request_id,
    )


def _deny(
    authority: Authority,
    action: str,
    message: str,
    *,
    target: User | None = None,
    capability: str = "",
    code: ErrorCode = ErrorCode.FORBIDDEN,
) -> ClinicError:
    """Record a refused privileged attempt and return the error to raise."""
    record_event(
        action,
        outcome="denied",
        actor=authority.user,
        target=target,
        capability=capability,
        detail={"reason": message},
        at=authority.at,
    )
    return ClinicError(code, message)


def _invalid(message: str) -> ClinicError:
    return ClinicError(ErrorCode.INVALID_VALUE, message)


# --- sign-in, lockout and passwords -----------------------------------------------------------


def _locked(user: User, at: datetime) -> bool:
    return user.locked_until is not None and user.locked_until > at


def _register_failure(user: User, at: datetime, *, second_step: bool = False) -> None:
    """Count a wrong current password in a password change (or, with ``second_step``, a wrong
    code) and lock the account at the limit. Only a session that has passed the password can
    send these, so someone without the password cannot use them to lock anyone out; wrong
    passwords at sign-in go to the sign-in throttle instead (D01-23). Anyone who has the
    password can: five wrong codes lock the account on every source, and while it is locked
    the correct password is refused everywhere, the person's known devices included (GI-03,
    an owner question in the identity follow-up record).

    The two counters are separate on purpose: a correct password must not reset the count of
    wrong codes, or a thief holding the password could guess codes without limit.
    """
    field = "failed_second_steps" if second_step else "failed_sign_ins"
    User.objects.filter(pk=user.pk).update(**{field: F(field) + 1})
    user.refresh_from_db(fields=[field])
    if getattr(user, field) >= settings.CLINIC_MAX_FAILED_SIGN_INS:
        until = at + timedelta(minutes=settings.CLINIC_LOCKOUT_MINUTES)
        # The counter is kept: after the lock ends the next failure locks again at once.
        User.objects.filter(pk=user.pk).update(locked_until=until)
        user.locked_until = until
        record_event("signin.locked", outcome="denied", target=user, at=at)


def _bump_generation(user: User) -> None:
    """End every session of the user; an atomic increment so concurrent changes cannot lose it."""
    User.objects.filter(pk=user.pk).update(session_generation=F("session_generation") + 1)
    user.refresh_from_db(fields=["session_generation"])


def _require(
    authority: Authority,
    name: str,
    action: str,
    *,
    target: User | None = None,
    capability: str = "",
) -> None:
    """Require a capability and record the refusal as an event (the contract audits them)."""
    if not authority.has(name):
        raise _deny(
            authority, action, f"This needs {name}.", target=target, capability=capability or name
        )


def authenticate_credentials(
    username: str,
    password: str,
    *,
    at: datetime | None = None,
    origin: throttle.SignInOrigin | None = None,
) -> User:
    """Return the user for a correct username and password, else raise one uniform refusal.

    ``origin`` is where the attempt comes from (``throttle.origin_for(request)``); without it
    every attempt counts as one unknown address. A paused attempt is refused before the
    password is looked at, so a guess is never confirmed while paused (D01-23)."""
    moment = at or clock.now()
    source = origin or throttle.SignInOrigin()
    key = normalize_username(username)
    user = User.objects.filter(username_key=key).first()
    paused = throttle.refusal(key, user, source, moment)
    if paused is not None:
        throttle.count_refusal(key, user, source, paused)
        raise ClinicError(ErrorCode.FORBIDDEN, SIGN_IN_REFUSED)
    if user is None:
        check_password(password, _DUMMY_HASH)  # comparable work; no enumeration by timing
        throttle.record_failure(key, source, moment, target=None)
        raise ClinicError(ErrorCode.FORBIDDEN, SIGN_IN_REFUSED)
    # An inactive or code-locked account is refused even with the right password, and that
    # refusal counts like a wrong one, so the response never says which it was.
    if not user.check_password(password) or not user.is_active or _locked(user, moment):
        throttle.record_failure(key, source, moment, target=user)
        raise ClinicError(ErrorCode.FORBIDDEN, SIGN_IN_REFUSED)
    failures = throttle.record_success(key, user, source, moment)
    if user.failed_sign_ins:
        User.objects.filter(pk=user.pk).update(failed_sign_ins=0)
    record_event(
        "signin.password_ok",
        target=user,
        actor=user,
        detail={
            "address": source.address,
            "source": "device" if throttle.known_source(key, user, source) else "address",
            **({"failures_before": failures} if failures else {}),
        },
        request_id=source.request_id,
        at=moment,
    )
    return user


def validate_new_password(password: str, user: User) -> None:
    try:
        validate_password(password, user)
    except ValidationError as error:
        raise ClinicError(
            ErrorCode.INVALID_VALUE,
            "That password is not allowed.",
            field_errors={"password": list(error.messages)},
        ) from None


def change_password(user: User, old: str, new: str, *, at: datetime | None = None) -> None:
    moment = at or clock.now()
    if _locked(user, moment):
        record_event("password.change", outcome="denied", actor=user, target=user, at=moment)
        raise ClinicError(ErrorCode.FORBIDDEN, ACCOUNT_LOCKED)
    if not user.check_password(old):
        _register_failure(user, moment)
        record_event("password.change", outcome="denied", actor=user, target=user, at=moment)
        raise ClinicError(
            ErrorCode.INVALID_VALUE,
            "The current password is not right.",
            field_errors={"old_password": ["The current password is not right."]},
        )
    if old == new:
        raise ClinicError(
            ErrorCode.INVALID_VALUE,
            "Choose a different password.",
            field_errors={"password": ["Choose a different password."]},
        )
    validate_new_password(new, user)
    user.set_password(new)
    user.must_change_password = False
    user.save(update_fields=["password", "must_change_password"])
    _bump_generation(user)
    record_event("password.change", actor=user, target=user, at=moment)


# --- people -----------------------------------------------------------------------------------


def create_user(authority: Authority, *, username: str, full_name: str) -> tuple[User, str]:
    """Create a named account with a one-time temporary password (returned once, never stored
    in clear). The person must change it at first sign-in. No shared or generic accounts."""
    authority.require("user.manage")
    if not valid_username(username):
        raise ClinicError(
            ErrorCode.INVALID_VALUE,
            "Usernames use 3 to 64 letters, digits, dot, dash or underscore.",
            field_errors={"username": ["Use 3 to 64 letters, digits, dot, dash or underscore."]},
        )
    if not full_name.strip():
        raise ClinicError(
            ErrorCode.INVALID_VALUE,
            "Enter the person's own name.",
            field_errors={"full_name": ["Enter the person's own name."]},
        )
    if User.objects.filter(username_key=normalize_username(username)).exists():
        raise ClinicError(
            ErrorCode.INVALID_VALUE,
            "That username is taken.",
            field_errors={"username": ["That username is taken."]},
        )
    temporary = secrets.token_urlsafe(12)
    user = User.objects.create_user(username, full_name, temporary, must_change_password=True)
    record_event("user.create", actor=authority.user, target=user, at=authority.at)
    return user, temporary


def reset_password(authority: Authority, target: User, *, reason: str = "") -> str:
    """Issue a new one-time temporary password and end the person's sessions."""
    authority.require("user.manage")
    if target.pk == authority.user.pk:  # type: ignore[union-attr]
        raise _deny(
            authority, "password.reset", "Change your own password yourself.", target=target
        )
    _require_authority_over(authority, target, "password.reset", credentials=True)
    temporary = secrets.token_urlsafe(12)
    target.set_password(temporary)
    target.must_change_password = True
    target.failed_sign_ins = 0
    target.failed_second_steps = 0
    target.locked_until = None
    target.save(
        update_fields=[
            "password",
            "must_change_password",
            "failed_sign_ins",
            "failed_second_steps",
            "locked_until",
        ]
    )
    _bump_generation(target)
    throttle.clear_account(target.username_key, authority.at)
    record_event(
        "password.reset",
        actor=authority.user,
        target=target,
        detail={"reason": reason[:300]},
        at=authority.at,
    )
    return temporary


def _require_authority_over(
    authority: Authority, target: User, action: str, *, credentials: bool = False
) -> None:
    """Whoever holds user.manage alone may not act on people who hold privileged powers.

    Resetting a password or MFA (``credentials``) of someone holding restricted powers is not
    available in the application at all: it would let one designated authority take over
    another, so it goes through the maintainer's console path, which is audited.
    """
    if credentials and (
        holds_privileged(target, authority.at, restricted_only=True)
        or ever_held_privileged(target, restricted_only=True)
    ):
        raise _deny(
            authority,
            action,
            "Credentials of someone who holds or ever held restricted powers are reset from "
            "the server console by the maintainer.",
            target=target,
            capability="grant.restricted",
        )
    # Revoking access does not make a person ordinary again: anyone who holds or has ever held
    # privileged access needs the designated authority, so revoke-then-reset cannot be used.
    privileged = holds_privileged(target, authority.at) or (
        credentials and ever_held_privileged(target)
    )
    if privileged and not authority.has("grant.restricted"):
        raise _deny(
            authority,
            action,
            "This person holds privileged access; the designated authority must do this.",
            target=target,
            capability="grant.restricted",
        )


def deactivate_user(authority: Authority, target: User, *, reason: str) -> None:
    """Leaver: end access now. Sessions end, grants and delegations in both directions revoked."""
    authority.require("user.manage")
    if target.pk == authority.user.pk:  # type: ignore[union-attr]
        raise _deny(authority, "user.deactivate", "You cannot deactivate yourself.", target=target)
    _require_authority_over(authority, target, "user.deactivate")
    if not reason.strip():
        raise _invalid("Say why access is ending.")
    moment = authority.at
    with transaction.atomic():
        target.is_active = False
        target.deactivated_at = moment
        target.save(update_fields=["is_active", "deactivated_at"])
        _bump_generation(target)
        CapabilityGrant.objects.filter(user=target, revoked_at__isnull=True).update(
            revoked_at=moment, revoked_by=authority.user, revoke_reason=f"leaver: {reason}"[:300]
        )
        Delegation.objects.filter(delegate=target, revoked_at__isnull=True).update(
            revoked_at=moment, revoked_by=authority.user
        )
        Delegation.objects.filter(delegator=target, revoked_at__isnull=True).update(
            revoked_at=moment, revoked_by=authority.user
        )
        record_event(
            "user.deactivate",
            actor=authority.user,
            target=target,
            detail={"reason": reason[:300]},
            at=moment,
        )


# --- grants -----------------------------------------------------------------------------------


def _capability(name: str) -> Capability:
    if not registry.is_known(name):
        raise _invalid(f"Unknown capability {name!r}.")
    return Capability.objects.get(pk=name)


def grant_capability(
    authority: Authority,
    *,
    grantee: User,
    capability: str,
    reason: str,
    effective_from: datetime | None = None,
    effective_until: datetime | None = None,
    review_exception_note: str = "",
) -> CapabilityGrant:
    """Grant one capability. Privileged and restricted names stay inert until another person
    reviews the grant (or the documented exception is used and followed up)."""
    authority.require("user.manage")
    cap = _capability(capability)
    level = registry.level_of(capability)
    if grantee.pk == authority.user.pk:  # type: ignore[union-attr]
        raise _deny(
            authority, "grant.create", "Nobody can grant access to themselves.",
            target=grantee, capability=capability,
        )  # fmt: skip
    if not grantee.is_active:
        raise _invalid("That account is not active.")
    if level is registry.Level.RESTRICTED and not authority.has("grant.restricted"):
        raise _deny(
            authority,
            "grant.create",
            "Only the designated authority can grant restricted powers.",
            target=grantee,
            capability=capability,
        )
    if not reason.strip():
        raise _invalid("Say why this access is needed.")
    start = effective_from or authority.at
    if start < authority.at - timedelta(minutes=5):
        raise _invalid(
            "Access cannot start in the past; the record would claim it existed earlier.",
        )
    if effective_until is not None and effective_until <= start:
        raise _invalid("The end of access must be after its start.")
    grant = CapabilityGrant(
        user=grantee,
        capability=cap,
        granted_by=authority.user,
        reason=reason.strip()[:300],
        effective_from=start,
        effective_until=effective_until,
    )
    if review_exception_note.strip():
        _apply_exception(authority, grant, capability, review_exception_note)
    with transaction.atomic():
        User.objects.select_for_update().get(pk=grantee.pk)  # serialize grants to one person
        held = CapabilityGrant.objects.filter(
            user=grantee, capability=cap, revoked_at__isnull=True
        ).exclude(effective_until__lte=authority.at)
        if held.exists():
            raise _invalid("That person already has this access; revoke it first to change it.")
        grant.save()
        record_event(
            "grant.create",
            actor=authority.user,
            target=grantee,
            capability=capability,
            detail={
                "grant": str(grant.pk),
                "needs_review": registry.needs_review(capability) and grant.reviewed_at is None,
            },
            at=authority.at,
        )
    return grant


def _apply_exception(
    authority: Authority, grant: CapabilityGrant, capability: str, note: str
) -> None:
    """Self-approval for a named capability only when the clinic wrote that exception down in
    settings (CLINIC_SELF_APPROVAL_EXCEPTIONS); never for restricted powers."""
    allowed = set(getattr(settings, "CLINIC_SELF_APPROVAL_EXCEPTIONS", ()))
    never = {"user.manage", "grant.restricted"}
    if (
        capability not in allowed
        or capability in never
        or registry.level_of(capability) is registry.Level.RESTRICTED
    ):
        raise _deny(
            authority,
            "grant.create",
            "No documented self-approval exception covers this access.",
            target=grant.user,
            capability=capability,
        )
    if grant.user.must_change_password:
        raise _deny(
            authority,
            "grant.create",
            "The person has not chosen their own password yet; use an exception only after that.",
            target=grant.user,
            capability=capability,
        )
    grant.review_exception_note = note.strip()[:300]
    grant.reviewed_by = authority.user
    grant.reviewed_at = authority.at


def review_grant(
    authority: Authority, grant: CapabilityGrant, *, approve: bool, note: str = ""
) -> None:
    """A second person confirms (or rejects) a privileged or restricted grant."""
    authority.require("user.manage")
    name = grant.capability_id
    if registry.level_of(name) is registry.Level.RESTRICTED:
        _require(authority, "grant.restricted", "grant.review", target=grant.user, capability=name)
    if grant.revoked_at is not None or grant.reviewed_at is not None:
        raise _invalid("This grant is already reviewed or revoked.")
    if not approve and holds_privileged(grant.user, authority.at, restricted_only=True):
        # Rejecting revokes: the same rule as revoke_grant for people holding restricted powers.
        _require(authority, "grant.restricted", "grant.reject", target=grant.user, capability=name)
    if approve and grant.user.must_change_password:
        raise _deny(
            authority,
            "grant.review",
            "The person has not signed in and chosen their own password yet; confirm after that.",
            target=grant.user,
            capability=name,
        )
    me = authority.user
    if me is not None and me.pk in {grant.granted_by_id, grant.user_id}:
        raise _deny(
            authority,
            "grant.review",
            "A grant must be reviewed by someone other than its maker and its holder.",
            target=grant.user,
            capability=name,
        )
    with transaction.atomic():
        if approve:
            grant.reviewed_by = me
            grant.reviewed_at = authority.at
            grant.save(update_fields=["reviewed_by", "reviewed_at"])
        else:
            grant.revoked_at = authority.at
            grant.revoked_by = me
            grant.revoke_reason = f"review rejected: {note}"[:300]
            grant.save(update_fields=["revoked_at", "revoked_by", "revoke_reason"])
        record_event(
            "grant.review" if approve else "grant.reject",
            actor=me,
            target=grant.user,
            capability=name,
            detail={"grant": str(grant.pk)},
            at=authority.at,
        )


def followup_review(authority: Authority, grant: CapabilityGrant) -> None:
    """The review an exception owes: someone other than the maker looks at it afterwards."""
    authority.require("user.manage")
    if registry.level_of(grant.capability_id) is registry.Level.RESTRICTED:
        _require(
            authority,
            "grant.restricted",
            "grant.followup",
            target=grant.user,
            capability=grant.capability_id,
        )
    if not grant.review_exception_note or grant.followup_reviewed_at is not None:
        raise _invalid("This grant has no follow-up review pending.")
    me = authority.user
    if me is not None and me.pk in {grant.granted_by_id, grant.user_id}:
        raise _deny(
            authority,
            "grant.followup",
            "The follow-up review needs someone other than the maker and the holder.",
            target=grant.user,
            capability=grant.capability_id,
        )
    grant.followup_reviewed_by = me
    grant.followup_reviewed_at = authority.at
    grant.save(update_fields=["followup_reviewed_by", "followup_reviewed_at"])
    record_event(
        "grant.followup",
        actor=me,
        target=grant.user,
        capability=grant.capability_id,
        at=authority.at,
    )


def revoke_grant(authority: Authority, grant: CapabilityGrant, *, reason: str) -> None:
    """End a grant now, together with any cover that rested on it.

    Revoking restricted powers, or anything held by a person who holds restricted powers,
    needs the designated authority, so a user manager cannot strip the authority of its own.
    """
    authority.require("user.manage")
    name = grant.capability_id
    if registry.level_of(name) is registry.Level.RESTRICTED or holds_privileged(
        grant.user, authority.at, restricted_only=True
    ):
        _require(authority, "grant.restricted", "grant.revoke", target=grant.user, capability=name)
    if grant.revoked_at is not None:
        return
    if not reason.strip():
        raise _invalid("Say why access is being revoked.")
    with transaction.atomic():
        grant.revoked_at = authority.at
        grant.revoked_by = authority.user
        grant.revoke_reason = reason.strip()[:300]
        grant.save(update_fields=["revoked_at", "revoked_by", "revoke_reason"])
        # Cover lent from this grant ends for good; a later re-grant does not revive it.
        Delegation.objects.filter(
            delegator=grant.user, capability_id=name, revoked_at__isnull=True
        ).update(revoked_at=authority.at, revoked_by=authority.user)
        record_event(
            "grant.revoke",
            actor=authority.user,
            target=grant.user,
            capability=name,
            detail={"grant": str(grant.pk)},
            at=authority.at,
        )


def apply_bundle(
    authority: Authority,
    *,
    grantee: User,
    bundle: str,
    reason: str,
    effective_from: datetime | None = None,
    effective_until: datetime | None = None,
) -> list[CapabilityGrant]:
    """Grant a suggested bundle one capability at a time (each name is its own grant)."""
    if bundle not in registry.BUNDLES:
        raise _invalid("Unknown bundle.")
    created: list[CapabilityGrant] = []
    try:
        created = _apply_bundle(
            authority,
            grantee=grantee,
            bundle=bundle,
            reason=reason,
            effective_from=effective_from,
            effective_until=effective_until,
        )
    except ClinicError as error:
        # The atomic block below rolled back its own events; record the refusal here.
        record_event(
            "grant.bundle",
            outcome="denied",
            actor=authority.user,
            target=grantee,
            detail={"bundle": bundle, "reason": error.message},
            at=authority.at,
        )
        raise
    return created


def _apply_bundle(
    authority: Authority,
    *,
    grantee: User,
    bundle: str,
    reason: str,
    effective_from: datetime | None,
    effective_until: datetime | None,
) -> list[CapabilityGrant]:
    created: list[CapabilityGrant] = []
    with transaction.atomic():
        for name in registry.BUNDLES[bundle]:
            held = CapabilityGrant.objects.filter(
                user=grantee, capability_id=name, revoked_at__isnull=True
            ).exclude(effective_until__lte=authority.at)
            if held.exists():
                continue
            created.append(
                grant_capability(
                    authority,
                    grantee=grantee,
                    capability=name,
                    reason=f"{bundle}: {reason}",
                    effective_from=effective_from,
                    effective_until=effective_until,
                )
            )
    return created


# --- delegation -------------------------------------------------------------------------------


def create_delegation(
    authority: Authority,
    *,
    delegator: User,
    delegate: User,
    capability: str,
    starts_at: datetime,
    ends_at: datetime,
    reason: str,
) -> Delegation:
    """Lend a capability the delegator holds directly now, until a hard end (cover).

    The delegator or someone with user.manage may create it; the delegate may not create
    their own cover. A delegation can never exceed the delegator's authority or be chained,
    never carries a restricted power, and ends at most CLINIC_MAX_DELEGATION_DAYS later.
    """
    me = authority.user
    if me is None:
        authority.require("user.manage")
    if me is None:  # pragma: no cover - require() above refuses anonymous callers
        raise _invalid("Sign in first.")
    if me.pk == delegate.pk:
        raise _deny(
            authority, "delegation.create", "You cannot create your own cover.",
            target=delegate, capability=capability,
        )  # fmt: skip
    if me.pk != delegator.pk:
        authority.require("user.manage")
    cap = _capability(capability)
    if not registry.can_delegate(capability):
        raise _deny(
            authority,
            "delegation.create",
            "Restricted powers cannot be delegated.",
            target=delegate,
            capability=capability,
        )
    if delegator.pk == delegate.pk:
        raise _invalid("Cover is for someone else.")
    if not delegate.is_active or not delegator.is_active:
        raise _invalid("Both people need active accounts.")
    if ends_at <= starts_at:
        raise _invalid("Cover must end after it starts.")
    if ends_at - starts_at > timedelta(days=settings.CLINIC_MAX_DELEGATION_DAYS):
        raise _invalid(
            f"Cover can last at most {settings.CLINIC_MAX_DELEGATION_DAYS} days; renew it instead."
        )
    from clinic.identity.permissions import _held_directly

    if capability not in _held_directly(delegator, authority.at):
        raise _deny(
            authority,
            "delegation.create",
            "The delegator does not hold this capability directly, so it cannot be lent.",
            target=delegate,
            capability=capability,
        )
    if not reason.strip():
        raise _invalid("Say why cover is needed.")
    delegation = Delegation.objects.create(
        delegator=delegator,
        delegate=delegate,
        capability=cap,
        starts_at=starts_at,
        ends_at=ends_at,
        created_by=me,
        reason=reason.strip()[:300],
    )
    record_event(
        "delegation.create",
        actor=me,
        target=delegate,
        capability=capability,
        detail={"delegator": str(delegator.pk), "delegation": str(delegation.pk)},
        at=authority.at,
    )
    return delegation


def review_delegation(authority: Authority, delegation: Delegation) -> None:
    authority.require("user.manage")
    me = authority.user
    if me is not None and me.pk in {
        delegation.created_by_id,
        delegation.delegate_id,
        delegation.delegator_id,
    }:
        raise _deny(
            authority,
            "delegation.review",
            "Cover must be reviewed by someone other than its maker, the lender and the "
            "person covering.",
            target=delegation.delegate,
            capability=delegation.capability_id,
        )
    if delegation.reviewed_at is not None or delegation.revoked_at is not None:
        raise _invalid("This cover is already reviewed or revoked.")
    if delegation.delegate.must_change_password:
        raise _deny(
            authority,
            "delegation.review",
            "The person has not signed in and chosen their own password yet; confirm after that.",
            target=delegation.delegate,
            capability=delegation.capability_id,
        )
    delegation.reviewed_by = me
    delegation.reviewed_at = authority.at
    delegation.save(update_fields=["reviewed_by", "reviewed_at"])
    record_event(
        "delegation.review",
        actor=me,
        target=delegation.delegate,
        capability=delegation.capability_id,
        at=authority.at,
    )


def revoke_delegation(authority: Authority, delegation: Delegation) -> None:
    me = authority.user
    if me is None or not (
        me.pk in {delegation.delegator_id, delegation.created_by_id} or authority.has("user.manage")
    ):
        raise _deny(
            authority, "delegation.revoke", "You cannot end this cover.",
            target=delegation.delegate, capability=delegation.capability_id,
        )  # fmt: skip
    if delegation.revoked_at is None:
        delegation.revoked_at = authority.at
        delegation.revoked_by = me
        delegation.save(update_fields=["revoked_at", "revoked_by"])
        record_event(
            "delegation.revoke",
            actor=me,
            target=delegation.delegate,
            capability=delegation.capability_id,
            at=authority.at,
        )


# --- MFA and recovery -------------------------------------------------------------------------


def _hash_code(code: str) -> str:
    # Recovery codes carry 80 bits of randomness, so a plain keyed digest is sufficient.
    key = settings.SECRET_KEY.encode()
    normalized = code.strip().replace("-", "").replace(" ", "").upper()
    return hmac.new(key, normalized.encode(), hashlib.sha256).hexdigest()


def _new_recovery_codes() -> list[str]:
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    return [
        "-".join("".join(secrets.choice(alphabet) for _ in range(4)) for _ in range(4))
        for _ in range(RECOVERY_CODE_COUNT)
    ]


def begin_mfa_enrolment(user: User, *, mfa_verified: bool, at: datetime | None = None) -> str:
    """Start (or restart) enrolment. A person who already has MFA must have passed it in this
    session; the new secret takes over only when a first code from it is confirmed."""
    if user.mfa_enrolled and not mfa_verified:
        raise ClinicError(
            ErrorCode.FORBIDDEN, "Confirm your current authenticator before changing it."
        )
    secret = totp.generate_secret()
    User.objects.filter(pk=user.pk).update(mfa_pending_secret=secret)
    user.mfa_pending_secret = secret
    record_event("mfa.enrol_begin", actor=user, target=user, at=at)
    return secret


def confirm_mfa_enrolment(user: User, code: str, *, at: datetime | None = None) -> list[str]:
    """Confirm a first code from the pending secret; returns the recovery codes, shown once."""
    moment = at or clock.now()
    if not user.mfa_pending_secret:
        raise _invalid("Start MFA setup first.")
    if _locked(user, moment):
        record_event("mfa.enrol_failed", outcome="denied", actor=user, target=user, at=moment)
        raise ClinicError(ErrorCode.FORBIDDEN, ACCOUNT_LOCKED)
    step = totp.verify(user.mfa_pending_secret, code, moment, after_step=None)
    if step is None:
        _register_failure(user, moment, second_step=True)
        record_event("mfa.enrol_failed", outcome="denied", actor=user, target=user, at=moment)
        raise ClinicError(
            ErrorCode.INVALID_VALUE,
            "That code did not match. Check the clock on your device and try again.",
            field_errors={"code": ["That code did not match."]},
        )
    codes = _new_recovery_codes()
    replacing = user.mfa_enrolled
    with transaction.atomic():
        user.mfa_secret = user.mfa_pending_secret
        user.mfa_pending_secret = ""
        user.mfa_enabled_at = moment
        user.mfa_last_step = step
        user.save(
            update_fields=["mfa_secret", "mfa_pending_secret", "mfa_enabled_at", "mfa_last_step"]
        )
        if replacing:
            _bump_generation(user)  # every other session, and the old authenticator, end
        RecoveryCode.objects.filter(user=user).delete()
        RecoveryCode.objects.bulk_create(
            RecoveryCode(user=user, code_hash=_hash_code(code)) for code in codes
        )
        record_event("mfa.enrol", actor=user, target=user, at=moment)
    return codes


def verify_mfa(user: User, code: str, *, at: datetime | None = None) -> None:
    """Check a TOTP code for the session. Each step is accepted once; failures count on the
    second-step counter (``failed_second_steps``) and lock the account at the limit."""
    moment = at or clock.now()
    if not user.mfa_enrolled:
        raise _invalid("MFA is not set up for this account.")
    if _locked(user, moment):
        record_event("mfa.failed", outcome="denied", actor=user, target=user, at=moment)
        raise ClinicError(ErrorCode.FORBIDDEN, ACCOUNT_LOCKED)
    step = totp.verify(user.mfa_secret, code, moment, after_step=user.mfa_last_step)
    if step is not None:
        # Conditional update so two simultaneous requests cannot both consume one step.
        won = (
            User.objects.filter(pk=user.pk)
            .exclude(mfa_last_step__gte=step)
            .update(mfa_last_step=step)
        )
        if won:
            user.mfa_last_step = step
            User.objects.filter(pk=user.pk).update(failed_second_steps=0)
            record_event("mfa.verify", actor=user, target=user, at=moment)
            return
    _register_failure(user, moment, second_step=True)
    record_event("mfa.failed", outcome="denied", actor=user, target=user, at=moment)
    raise ClinicError(
        ErrorCode.FORBIDDEN,
        "That code did not work.",
        suggested_next_action="Wait for the next code.",
    )


def use_recovery_code(user: User, code: str, *, at: datetime | None = None) -> int:
    """Consume one recovery code in place of a TOTP code. Returns how many remain."""
    moment = at or clock.now()
    if _locked(user, moment):
        record_event("mfa.recovery_failed", outcome="denied", actor=user, target=user, at=moment)
        raise ClinicError(ErrorCode.FORBIDDEN, ACCOUNT_LOCKED)
    digest = _hash_code(code)
    consumed = RecoveryCode.objects.filter(
        user=user, code_hash=digest, used_at__isnull=True
    ).update(used_at=moment)
    if not consumed:
        _register_failure(user, moment, second_step=True)
        record_event("mfa.recovery_failed", outcome="denied", actor=user, target=user, at=moment)
        raise ClinicError(ErrorCode.FORBIDDEN, "That recovery code did not work.")
    User.objects.filter(pk=user.pk).update(failed_second_steps=0)
    remaining = RecoveryCode.objects.filter(user=user, used_at__isnull=True).count()
    record_event(
        "mfa.recovery_used",
        actor=user,
        target=user,
        detail={"remaining": remaining},
        at=moment,
    )
    return remaining


def _clear_mfa(target: User) -> None:
    target.mfa_secret = ""
    target.mfa_pending_secret = ""
    target.mfa_enabled_at = None
    target.mfa_last_step = None
    target.failed_second_steps = 0
    target.save(
        update_fields=[
            "mfa_secret",
            "mfa_pending_secret",
            "mfa_enabled_at",
            "mfa_last_step",
            "failed_second_steps",
        ]
    )
    _bump_generation(target)
    RecoveryCode.objects.filter(user=target).delete()


def admin_reset_mfa(authority: Authority, target: User, *, reason: str) -> None:
    """A person lost their authenticator and their recovery codes. Another person resets it;
    their sessions end; privileged powers stay inert until they enrol again."""
    authority.require("user.manage")
    if target.pk == authority.user.pk:  # type: ignore[union-attr]
        raise _deny(authority, "mfa.reset", "You cannot reset your own MFA.", target=target)
    _require_authority_over(authority, target, "mfa.reset", credentials=True)
    if not reason.strip():
        raise _invalid("Say how the person was identified before resetting MFA.")
    with transaction.atomic():
        _clear_mfa(target)
        record_event(
            "mfa.reset",
            actor=authority.user,
            target=target,
            detail={"reason": reason[:300]},
            at=authority.at,
        )


def console_reset_mfa(username: str, *, reason: str, at: datetime | None = None) -> User:
    """The maintainer's break-glass path from the server console (management command): used
    when nobody in the clinic holds the authority to reset. Audited with a console label."""
    moment = at or clock.now()
    user = User.objects.get(username_key=normalize_username(username))
    if not reason.strip():
        raise _invalid("A reason is required for console recovery.")
    with transaction.atomic():
        _clear_mfa(user)
        record_event(
            "mfa.reset",
            actor_label=CONSOLE_ACTOR,
            target=user,
            detail={"reason": reason[:300], "path": "console"},
            at=moment,
        )
    return user


# --- console bootstrap ------------------------------------------------------------------------


def console_bootstrap(
    username: str,
    full_name: str,
    capability_names: list[str],
    *,
    reason: str,
    at: datetime | None = None,
) -> tuple[User, str | None]:
    """First access for a new installation, from the server console: the maintainer creates one
    named account and its initial grants (typically user.manage and grant.restricted for the
    designated clinic authority). Each grant records origin "console" and its own written
    exception; a second person reviews them afterwards. Returns the user and the temporary
    password if the account was created."""
    moment = at or clock.now()
    if not reason.strip():
        raise _invalid("A reason is required for console access changes.")
    for name in capability_names:
        _capability(name)
    created: str | None = None
    with transaction.atomic():
        user = User.objects.filter(username_key=normalize_username(username)).first()
        if user is None:
            if not valid_username(username):
                raise _invalid("Usernames use 3 to 64 letters, digits, dot, dash or underscore.")
            created = secrets.token_urlsafe(12)
            user = User.objects.create_user(username, full_name, created, must_change_password=True)
            record_event("user.create", actor_label=CONSOLE_ACTOR, target=user, at=moment)
        for name in capability_names:
            if (
                CapabilityGrant.objects.filter(
                    user=user, capability_id=name, revoked_at__isnull=True
                )
                .exclude(effective_until__lte=moment)
                .exists()
            ):
                continue
            CapabilityGrant.objects.create(
                user=user,
                capability_id=name,
                granted_by=None,
                origin="console",
                reason=reason.strip()[:300],
                effective_from=moment,
                reviewed_at=moment,
                review_exception_note=f"console bootstrap: {reason.strip()}"[:300],
            )
            record_event(
                "grant.create",
                actor_label=CONSOLE_ACTOR,
                target=user,
                capability=name,
                detail={"origin": "console"},
                at=moment,
            )
    return user, created


# --- explanation ------------------------------------------------------------------------------


def explain_access(user: User, *, at: datetime | None = None) -> list[dict[str, Any]]:
    """Every grant and delegation of a person with its reason, maker, reviewer, window and
    state, so a maintainer can explain each assignment."""
    moment = at or clock.now()
    rows: list[dict[str, Any]] = []
    for grant in (
        CapabilityGrant.objects.filter(user=user)
        .select_related("granted_by", "reviewed_by", "revoked_by")
        .order_by("created_at")
    ):
        if grant.revoked_at is not None:
            state = "revoked"
        elif grant.effective_until is not None and grant.effective_until <= moment:
            state = "expired"
        elif grant.effective_from > moment:
            state = "not yet effective"
        elif registry.needs_review(grant.capability_id) and (
            grant.reviewed_at is None or grant.reviewed_at > moment
        ):  # reviewed after the moment asked: still pending then, as permissions rule (GI-08)
            state = "awaiting review"
        else:
            state = "effective"
        rows.append(
            {
                "kind": "grant",
                "capability": grant.capability_id,
                "level": registry.level_of(grant.capability_id).value,
                "state": state,
                "reason": grant.reason,
                "made_by": grant.granted_by.full_name if grant.granted_by else CONSOLE_ACTOR,
                "reviewed_by": grant.reviewed_by.full_name if grant.reviewed_by else "",
                "exception": grant.review_exception_note,
                "from": grant.effective_from,
                "until": grant.effective_until,
            }
        )
    for delegation in (
        Delegation.objects.filter(delegate=user)
        .select_related("delegator", "created_by", "reviewed_by")
        .order_by("created_at")
    ):
        if delegation.revoked_at is not None:
            state = "revoked"
        elif delegation.ends_at <= moment:
            state = "expired"
        elif delegation.starts_at > moment:
            state = "not yet effective"
        elif registry.needs_review(delegation.capability_id) and (
            delegation.reviewed_at is None or delegation.reviewed_at > moment
        ):
            state = "awaiting review"
        else:
            state = "effective"
        rows.append(
            {
                "kind": "delegation",
                "capability": delegation.capability_id,
                "level": registry.level_of(delegation.capability_id).value,
                "state": state,
                "reason": delegation.reason,
                "made_by": delegation.created_by.full_name,
                "reviewed_by": delegation.reviewed_by.full_name if delegation.reviewed_by else "",
                "exception": delegation.review_exception_note,
                "from": delegation.starts_at,
                "until": delegation.ends_at,
                "covering_for": delegation.delegator.full_name,
            }
        )
    return rows


def console_unlock(username: str, *, reason: str, at: datetime | None = None) -> User:
    """Clear a lockout from the server console. The designated authority's credentials cannot
    be reset in the application, so anyone able to lock that account by failing sign-ins is
    answered here, audited with a console label."""
    moment = at or clock.now()
    if not reason.strip():
        raise _invalid("A reason is required for console recovery.")
    user = User.objects.get(username_key=normalize_username(username))
    User.objects.filter(pk=user.pk).update(
        locked_until=None, failed_sign_ins=0, failed_second_steps=0
    )
    user.refresh_from_db()
    cleared = throttle.clear_account(user.username_key, moment)
    record_event(
        "signin.unlock",
        actor_label=CONSOLE_ACTOR,
        target=user,
        detail={"reason": reason[:300], "path": "console", "counters_cleared": cleared},
        at=moment,
    )
    return user


def console_unlock_address(address: str, *, reason: str, at: datetime | None = None) -> str:
    """Clear one client address's sign-in pause across names from the server console (GI-04):
    after its first pause an address counter re-pauses at every failure until a quiet day, so
    without this an outsider at a shared address keeps it paused. Returns the address as it is
    counted (IPv6 per /64); an unparsable address, or one with no counter, is refused."""
    moment = at or clock.now()
    if not reason.strip():
        raise _invalid("A reason is required for console recovery.")
    # "-" is the shared bucket of requests without a readable address (gate re-review N3).
    counted = "-" if address.strip() == "-" else throttle.counted_address(address)
    if counted == "-" and address.strip() != "-":
        raise _invalid("That is not an IPv4 or IPv6 address (or - for unreadable addresses).")
    cleared = throttle.clear_address(counted, moment)
    if not cleared:
        raise _invalid(f"No sign-in pause is held for the address {counted}.")
    record_event(
        "signin.unlock_address",
        actor_label=CONSOLE_ACTOR,
        detail={
            "reason": reason[:300],
            "path": "console",
            "address": counted,
            "counters_cleared": cleared,
        },
        at=moment,
    )
    return counted


def console_reset_password(
    username: str, *, reason: str, at: datetime | None = None
) -> tuple[User, str]:
    """The maintainer's audited password reset from the server console (the only way to reset
    the password of someone who holds or ever held restricted powers). A one-time temporary
    password is returned for the maintainer to hand over; the person must change it at next
    sign-in, every session of theirs ends, and any lockout is cleared."""
    moment = at or clock.now()
    if not reason.strip():
        raise _invalid("A reason is required for console recovery.")
    user = User.objects.get(username_key=normalize_username(username))
    temporary = secrets.token_urlsafe(12)
    with transaction.atomic():
        user.set_password(temporary)
        user.must_change_password = True
        user.failed_sign_ins = 0
        user.failed_second_steps = 0
        user.locked_until = None
        user.save(
            update_fields=[
                "password",
                "must_change_password",
                "failed_sign_ins",
                "failed_second_steps",
                "locked_until",
            ]
        )
        _bump_generation(user)
        throttle.clear_account(user.username_key, moment)
        record_event(
            "password.reset",
            actor_label=CONSOLE_ACTOR,
            target=user,
            detail={"reason": reason[:300], "path": "console"},
            at=moment,
        )
    return user, temporary
