"""The maintainer's console commands, and the append-only event table."""

from collections.abc import Callable
from io import StringIO

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import DatabaseError, connections, transaction

from clinic.identity import services
from clinic.identity.models import CapabilityGrant, IdentityEvent, User
from clinic.identity.testing import Clock, caps, enrol

pytestmark = pytest.mark.django_db(databases=["default", "migrator"])


def test_bootstrap_creates_one_named_account_with_console_grants(frozen_clock: Clock) -> None:
    out = StringIO()
    call_command(
        "bootstrap_access",
        "syn-owner",
        "SYN Owner",
        "user.manage",
        "grant.restricted",
        reason="initial installation",
        stdout=out,
    )
    user = User.objects.get(username_key="syn-owner")
    assert "Temporary password" in out.getvalue() and user.must_change_password
    grants = CapabilityGrant.objects.filter(user=user)
    assert {g.capability_id for g in grants} == {"user.manage", "grant.restricted"}
    assert all(g.origin == "console" and g.granted_by is None for g in grants)
    assert all(g.review_exception_note.startswith("console bootstrap:") for g in grants)
    assert caps(user, frozen_clock.now()) >= {"user.manage", "grant.restricted"}
    assert IdentityEvent.objects.filter(actor_label=services.CONSOLE_ACTOR).count() == 3


def test_bootstrap_is_repeatable_without_duplicating_grants(frozen_clock: Clock) -> None:
    for _ in range(2):
        call_command(
            "bootstrap_access",
            "syn-owner",
            "SYN Owner",
            "user.manage",
            reason="initial installation",
            stdout=StringIO(),
        )
    assert CapabilityGrant.objects.count() == 1


def test_bootstrap_refuses_an_unknown_capability_and_a_missing_reason() -> None:
    with pytest.raises(CommandError):
        call_command("bootstrap_access", "syn-owner", "SYN Owner", "nope.nope", reason="x")
    with pytest.raises(CommandError):
        call_command("bootstrap_access", "syn-owner", "SYN Owner", "user.manage", reason=" ")


def test_reset_mfa_command_and_explain_access_command(
    frozen_clock: Clock, make_user: Callable[..., User]
) -> None:
    person = make_user("nurse")
    enrol(person, frozen_clock.now())
    out = StringIO()
    call_command("reset_mfa", "syn-nurse", reason="identified at the counter", stdout=out)
    person.refresh_from_db()
    assert not person.mfa_enrolled and "sessions have ended" in out.getvalue()
    explained = StringIO()
    call_command("explain_access", "syn-nurse", stdout=explained)
    assert "SYN Nurse" in explained.getvalue()


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE clinic_identity_identityevent SET outcome = 'tampered'",
        "DELETE FROM clinic_identity_identityevent",
        "TRUNCATE clinic_identity_identityevent",
    ],
)
def test_the_runtime_role_cannot_change_or_delete_events(statement: str) -> None:
    event = services.record_event("probe", detail={"k": "v"})
    assert IdentityEvent.objects.filter(pk=event.pk).exists()  # it can add and read
    with (
        pytest.raises(DatabaseError, match="permission denied"),
        transaction.atomic(using="default"),
        connections["default"].cursor() as cursor,
    ):
        cursor.execute(statement)
    assert IdentityEvent.objects.filter(pk=event.pk, outcome="ok").exists()


def test_the_model_refuses_to_update_or_delete_an_event_too() -> None:
    event = services.record_event("probe")
    event.outcome = "changed"
    with pytest.raises(RuntimeError):
        event.save()
    with pytest.raises(RuntimeError):
        event.delete()
