"""Identity tables: named accounts, capability grants, delegation, recovery codes, audit trail.

Data model: docs/technical-plan/domain-and-data-model.md (identity row) and the capability
model in contracts-and-permissions.md. Rules that need other rows (a grantor's authority,
reviewer distinctness for privileged names) live in ``clinic.identity.services``; the
constraints here are the ones a single row can state.
"""

from __future__ import annotations

import re
import unicodedata
import uuid
from datetime import timedelta
from typing import Any, ClassVar, Final

from django.contrib.auth.base_user import AbstractBaseUser, BaseUserManager
from django.db import models
from django.db.models import F, Q

from clinic.identity.capabilities import Level

USERNAME_PATTERN: Final = re.compile(r"[a-z0-9][a-z0-9._-]{2,63}")
MAX_DELEGATION_HARD_LIMIT: Final = timedelta(days=14)


def normalize_username(text: str) -> str:
    """Comparison key for a username: NFKC, trimmed, case-folded."""
    return unicodedata.normalize("NFKC", text).strip().casefold()


def valid_username(text: str) -> bool:
    return USERNAME_PATTERN.fullmatch(normalize_username(text)) is not None


class UserManager(BaseUserManager["User"]):
    def get_by_natural_key(self, username: str | None) -> User:
        return self.get(username_key=normalize_username(username or ""))

    def create_user(
        self, username: str, full_name: str, password: str | None = None, **extra: Any
    ) -> User:
        key = normalize_username(username)
        if not USERNAME_PATTERN.fullmatch(key):
            raise ValueError("Usernames use 3 to 64 letters, digits, dot, dash or underscore.")
        if not full_name.strip():
            raise ValueError("A named account needs the person's name.")
        user = self.model(username=username.strip(), username_key=key, full_name=full_name.strip())
        for field, value in extra.items():
            setattr(user, field, value)
        if password:
            user.set_password(password)
        else:
            user.set_unusable_password()
        user.save(using=self._db)
        return user


class User(AbstractBaseUser):
    """One named person. There are no shared logins and no superuser or staff flags."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    username = models.CharField(max_length=64)
    username_key = models.CharField(max_length=64, unique=True, editable=False)
    full_name = models.CharField(max_length=120)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    deactivated_at = models.DateTimeField(null=True, blank=True)
    # Raised to end every session of this account (leaver, MFA reset, password change).
    session_generation = models.PositiveIntegerField(default=1)
    must_change_password = models.BooleanField(default=False)
    failed_sign_ins = models.PositiveSmallIntegerField(default=0)
    # Wrong authenticator or recovery codes count separately from wrong passwords, so a correct
    # password never resets them.
    failed_second_steps = models.PositiveSmallIntegerField(default=0)
    locked_until = models.DateTimeField(null=True, blank=True)
    # TOTP: base32 secret kept in the database in clear (PROPOSED limitation D01-06); the last
    # consumed step blocks replay of the same code.
    mfa_secret = models.CharField(max_length=64, blank=True)
    mfa_enabled_at = models.DateTimeField(null=True, blank=True)
    mfa_last_step = models.BigIntegerField(null=True, blank=True)
    # A secret generated during enrolment but not yet confirmed with a first code.
    mfa_pending_secret = models.CharField(max_length=64, blank=True)

    USERNAME_FIELD = "username_key"
    REQUIRED_FIELDS: ClassVar[list[str]] = ["full_name"]
    objects: ClassVar[UserManager] = UserManager()

    class Meta:
        constraints: ClassVar[list[Any]] = [
            models.CheckConstraint(
                condition=Q(is_active=True) | Q(deactivated_at__isnull=False),
                name="identity_user_inactive_has_date",
            ),
            models.CheckConstraint(condition=~Q(full_name=""), name="identity_user_has_a_name"),
        ]

    def __str__(self) -> str:
        return f"{self.full_name} ({self.username})"

    @property
    def mfa_enrolled(self) -> bool:
        return bool(self.mfa_secret) and self.mfa_enabled_at is not None


class Capability(models.Model):
    """A seeded capability name. The registry in capabilities.py is the source; a test keeps
    this table equal to it."""

    name = models.CharField(max_length=64, primary_key=True)
    level = models.CharField(max_length=16, choices=[(level.value, level.value) for level in Level])
    description = models.CharField(max_length=200)

    def __str__(self) -> str:
        return self.name


class CapabilityGrant(models.Model):
    """One capability for one person over a window, with a separate actor and reviewer."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(User, on_delete=models.PROTECT, related_name="grants")
    capability = models.ForeignKey(Capability, on_delete=models.PROTECT, related_name="grants")
    # The actor. Null only for a grant made from the server console by the maintainer
    # (origin "console"), which records the reason and counts as its own documented exception.
    granted_by = models.ForeignKey(
        User, on_delete=models.PROTECT, null=True, blank=True, related_name="grants_made"
    )
    origin = models.CharField(
        max_length=16, choices=[("app", "app"), ("console", "console")], default="app"
    )
    reason = models.CharField(max_length=300)
    effective_from = models.DateTimeField()
    effective_until = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    # The reviewer. Privileged and restricted names are inert until reviewed_at is set.
    reviewed_by = models.ForeignKey(
        User, on_delete=models.PROTECT, null=True, blank=True, related_name="grants_reviewed"
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)
    # A documented exception when no distinct reviewer exists; subsequent review is required.
    review_exception_note = models.CharField(max_length=300, blank=True)
    # The follow-up review an exception requires (made by someone other than the maker).
    followup_reviewed_by = models.ForeignKey(
        User, on_delete=models.PROTECT, null=True, blank=True, related_name="grants_followed_up"
    )
    followup_reviewed_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)
    revoked_by = models.ForeignKey(
        User, on_delete=models.PROTECT, null=True, blank=True, related_name="grants_revoked"
    )
    revoke_reason = models.CharField(max_length=300, blank=True)

    class Meta:
        constraints: ClassVar[list[Any]] = [
            models.CheckConstraint(
                condition=Q(effective_until__isnull=True)
                | Q(effective_until__gt=F("effective_from")),
                name="identity_grant_window_is_ordered",
            ),
            # Nobody grants themselves anything (privilege self-grant, T20).
            models.CheckConstraint(
                condition=Q(granted_by__isnull=True) | ~Q(granted_by=F("user")),
                name="identity_grant_not_to_self",
            ),
            models.CheckConstraint(
                condition=Q(granted_by__isnull=False) | Q(origin="console"),
                name="identity_grant_actor_or_console",
            ),
            # A reviewer different from the maker, unless an exception is written down.
            models.CheckConstraint(
                condition=Q(reviewed_by__isnull=True)
                | ~Q(reviewed_by=F("granted_by"))
                | ~Q(review_exception_note=""),
                name="identity_grant_reviewer_distinct_or_excepted",
            ),
            models.CheckConstraint(
                condition=Q(reviewed_at__isnull=True)
                | Q(reviewed_by__isnull=False)
                | ~Q(review_exception_note=""),
                name="identity_grant_review_has_reviewer_or_exception",
            ),
            models.CheckConstraint(
                condition=Q(revoked_at__isnull=True) | Q(revoked_by__isnull=False),
                name="identity_grant_revocation_has_actor",
            ),
            models.CheckConstraint(
                condition=Q(reviewed_by__isnull=True)
                | ~Q(reviewed_by=F("user"))
                | ~Q(review_exception_note=""),
                name="identity_grant_reviewer_not_the_grantee_without_exception",
            ),
        ]
        indexes: ClassVar[list[Any]] = [
            models.Index(
                fields=["user", "capability"],
                condition=Q(revoked_at__isnull=True),
                name="identity_grant_active_by_user",
            )
        ]

    def __str__(self) -> str:
        return f"{self.capability_id} for {self.user_id}"


class Delegation(models.Model):
    """Cover: a delegator's current capability lent to someone else until a hard end."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    delegator = models.ForeignKey(User, on_delete=models.PROTECT, related_name="delegations_given")
    delegate = models.ForeignKey(
        User, on_delete=models.PROTECT, related_name="delegations_received"
    )
    capability = models.ForeignKey(Capability, on_delete=models.PROTECT, related_name="delegations")
    starts_at = models.DateTimeField()
    ends_at = models.DateTimeField()
    created_by = models.ForeignKey(User, on_delete=models.PROTECT, related_name="delegations_made")
    reason = models.CharField(max_length=300)
    created_at = models.DateTimeField(auto_now_add=True)
    reviewed_by = models.ForeignKey(
        User, on_delete=models.PROTECT, null=True, blank=True, related_name="delegations_reviewed"
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)
    review_exception_note = models.CharField(max_length=300, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)
    revoked_by = models.ForeignKey(
        User, on_delete=models.PROTECT, null=True, blank=True, related_name="delegations_revoked"
    )

    class Meta:
        constraints: ClassVar[list[Any]] = [
            models.CheckConstraint(
                condition=Q(ends_at__gt=F("starts_at")), name="identity_delegation_window_ordered"
            ),
            models.CheckConstraint(
                condition=Q(ends_at__lte=F("starts_at") + MAX_DELEGATION_HARD_LIMIT),
                name="identity_delegation_within_hard_limit",
            ),
            models.CheckConstraint(
                condition=~Q(delegator=F("delegate")), name="identity_delegation_not_to_self"
            ),
            models.CheckConstraint(
                condition=Q(reviewed_by__isnull=True)
                | ~Q(reviewed_by=F("created_by"))
                | ~Q(review_exception_note=""),
                name="identity_delegation_reviewer_distinct_or_excepted",
            ),
            models.CheckConstraint(
                condition=Q(reviewed_at__isnull=True)
                | Q(reviewed_by__isnull=False)
                | ~Q(review_exception_note=""),
                name="identity_delegation_review_has_reviewer_or_exception",
            ),
        ]
        indexes: ClassVar[list[Any]] = [
            models.Index(fields=["delegate", "ends_at"], name="identity_deleg_by_delegate")
        ]

    def __str__(self) -> str:
        return f"{self.capability_id}: {self.delegator_id} to {self.delegate_id}"


class RecoveryCode(models.Model):
    """A single-use MFA recovery code, stored as a hash; the code is shown once."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="recovery_codes")
    code_hash = models.CharField(max_length=64)
    created_at = models.DateTimeField(auto_now_add=True)
    used_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints: ClassVar[list[Any]] = [
            models.UniqueConstraint(fields=["user", "code_hash"], name="identity_recovery_unique"),
        ]

    def __str__(self) -> str:
        return f"recovery code of {self.user_id}"


class IdentityEvent(models.Model):
    """Append-only trail of identity actions and refusals. No secrets, passwords or codes.

    The runtime database role may only insert and read this table (see migration 0003 and
    its test). S02's general audit event supersedes or absorbs it (task record, proposal).
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    at = models.DateTimeField()
    action = models.CharField(max_length=48)
    outcome = models.CharField(max_length=16)  # "ok" or "denied"
    actor = models.ForeignKey(
        User, on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    actor_label = models.CharField(max_length=64, blank=True)  # for example "console:maintainer"
    target_user = models.ForeignKey(
        User, on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    capability = models.CharField(max_length=64, blank=True)
    detail = models.JSONField(default=dict, blank=True)
    request_id = models.CharField(max_length=64, blank=True)

    class Meta:
        indexes: ClassVar[list[Any]] = [
            models.Index(fields=["target_user", "at"], name="identity_event_by_target"),
            models.Index(fields=["action", "at"], name="identity_event_by_action"),
        ]
        ordering: ClassVar[list[str]] = ["at", "id"]

    def __str__(self) -> str:
        return f"{self.action} ({self.outcome})"

    def save(self, *args: Any, **kwargs: Any) -> None:
        if not self._state.adding:
            raise RuntimeError("Identity events are append-only.")
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any) -> tuple[int, dict[str, int]]:
        raise RuntimeError("Identity events are append-only.")


class SignInThrottle(models.Model):
    """One sign-in failure counter (``clinic.identity.throttle``, D01-23).

    ``kind`` is ``pair`` (one account from one source: a known device or a client address),
    ``account`` (one account from every source) or ``address`` (one client address, every
    account). The key never holds the typed username: accounts appear as a keyed digest of
    the username key, so a password typed into the username field is not stored. Rows are
    working state, not audit: they are deleted when they expire, after a summary event for any
    failures no event recorded one by one.
    """

    key = models.CharField(max_length=200, unique=True)
    kind = models.CharField(max_length=8)
    failures = models.PositiveIntegerField(default=0)
    window_started = models.DateTimeField()
    last_failure_at = models.DateTimeField()
    blocked_until = models.DateTimeField(null=True, blank=True)
    # Set by the first block and kept until the counter is forgotten: while it is set, every
    # failure after a block has ended blocks again at once (guesses stay capped, N5).
    struck = models.BooleanField(default=False)
    # Failures and refusals that no event row records individually (the audit throttle).
    unreported = models.PositiveIntegerField(default=0)
    address = models.CharField(max_length=64, blank=True)
    target_user = models.ForeignKey(
        User, on_delete=models.CASCADE, null=True, blank=True, related_name="+"
    )
    expires_at = models.DateTimeField(db_index=True)

    def __str__(self) -> str:
        return f"{self.kind} throttle ({self.failures})"


__all__ = [
    "Capability",
    "CapabilityGrant",
    "Delegation",
    "IdentityEvent",
    "RecoveryCode",
    "SignInThrottle",
    "User",
    "UserManager",
    "normalize_username",
    "valid_username",
]
