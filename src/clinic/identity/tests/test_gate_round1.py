"""Regression tests for the root's gate round 1 on S01 (identity findings G01-01, 03, 08-11)."""

from __future__ import annotations

from collections.abc import Callable
from datetime import timedelta
from io import StringIO

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from clinic.identity import services
from clinic.identity.models import CapabilityGrant, IdentityEvent, User
from clinic.identity.permissions import Authority
from clinic.identity.testing import Clock, caps, enrol, sign_in_client
from clinic.shared.errors import ClinicError

pytestmark = pytest.mark.django_db(databases=["default", "migrator"])

MakeUser = Callable[..., User]
AuthorityFor = Callable[..., Authority]


def _privileged_person(
    designated: User, second_admin: User, authority_for: AuthorityFor, make_user: MakeUser
) -> tuple[User, CapabilityGrant]:
    person = make_user("keeper")
    grant = services.grant_capability(
        authority_for(designated), grantee=person, capability="stock.adjust", reason="synthetic"
    )
    services.review_grant(authority_for(second_admin), grant, approve=True)
    return person, grant


def test_g01_01_revoke_then_reset_does_not_take_over_a_privileged_account(
    designated: User, second_admin: User, make_user: MakeUser, authority_for: AuthorityFor
) -> None:
    keeper, grant = _privileged_person(designated, second_admin, authority_for, make_user)
    # The user manager (no grant.restricted) may revoke an ordinary holder's privileged grant...
    services.revoke_grant(authority_for(second_admin), grant, reason="misused")
    assert not keeper.grants.filter(revoked_at__isnull=True).exists()
    # ...but that does not make the person ordinary again: no password or MFA reset.
    with pytest.raises(ClinicError):
        services.reset_password(authority_for(second_admin), keeper, reason="x")
    with pytest.raises(ClinicError):
        services.admin_reset_mfa(authority_for(second_admin), keeper, reason="x")
    # The designated authority can (the person never held restricted powers).
    assert services.reset_password(authority_for(designated), keeper, reason="forgot")


def test_g01_01_one_designated_authority_never_resets_another_even_after_revoking_it(
    designated: User, authority_for: AuthorityFor, frozen_clock: Clock
) -> None:
    other, _ = services.console_bootstrap(
        "syn-owner2", "SYN Owner2", ["user.manage", "grant.restricted"],
        reason="second authority", at=frozen_clock.now(),
    )  # fmt: skip
    restricted = other.grants.get(capability_id="grant.restricted")
    services.revoke_grant(authority_for(designated), restricted, reason="stepping down")
    with pytest.raises(ClinicError):
        services.reset_password(authority_for(designated), other, reason="x")
    with pytest.raises(ClinicError):
        services.admin_reset_mfa(authority_for(designated), other, reason="x")
    denied = IdentityEvent.objects.filter(outcome="denied", target_user=other)
    assert {e.action for e in denied} >= {"password.reset", "mfa.reset"}


def test_v1_a_grant_rejected_before_it_took_effect_still_marks_the_person(
    designated: User, second_admin: User, make_user: MakeUser, authority_for: AuthorityFor
) -> None:
    person = make_user("hopeful")
    grant = services.grant_capability(
        authority_for(designated), grantee=person, capability="stock.adjust", reason="x"
    )
    services.review_grant(authority_for(second_admin), grant, approve=False, note="no")
    # A grant that was ever requested marks the person: a user manager cannot reset them, or
    # revoke a pending grant, reset the credentials, and wait for it to be made again.
    with pytest.raises(ClinicError):
        services.reset_password(authority_for(second_admin), person, reason="forgot")
    with pytest.raises(ClinicError):
        services.admin_reset_mfa(authority_for(second_admin), person, reason="forgot")
    assert services.reset_password(authority_for(designated), person, reason="forgot")


def test_v1_revoking_a_pending_grant_does_not_open_the_account_to_a_user_manager(
    designated: User, second_admin: User, make_user: MakeUser, authority_for: AuthorityFor
) -> None:
    target = make_user("target")  # has chosen their own password already
    pending = services.grant_capability(
        authority_for(designated), grantee=target, capability="stock.adjust", reason="x"
    )
    services.revoke_grant(authority_for(second_admin), pending, reason="withdrawn")
    with pytest.raises(ClinicError):
        services.reset_password(authority_for(second_admin), target, reason="x")
    with pytest.raises(ClinicError):
        services.admin_reset_mfa(authority_for(second_admin), target, reason="x")


def test_v1_revoking_a_pending_restricted_grant_does_not_make_the_person_resettable(
    designated: User, authority_for: AuthorityFor, frozen_clock: Clock
) -> None:
    b, _ = services.console_bootstrap(
        "syn-owner-b", "SYN Owner B", ["user.manage"], reason="b", at=frozen_clock.now()
    )
    pending = services.grant_capability(
        authority_for(designated), grantee=b, capability="grant.restricted", reason="b becomes DA"
    )
    services.revoke_grant(authority_for(designated), pending, reason="changed mind")
    # A (the designated authority) can no longer reset B in the application: B was once
    # requested as a restricted holder, so only the audited console can.
    with pytest.raises(ClinicError):
        services.reset_password(authority_for(designated), b, reason="x")
    with pytest.raises(ClinicError):
        services.admin_reset_mfa(authority_for(designated), b, reason="x")


def test_g01_03_the_console_resets_a_password_with_an_audited_temporary_one(
    make_user: MakeUser, frozen_clock: Clock, password: str
) -> None:
    person = make_user("owner-like")
    before = person.session_generation
    out = StringIO()
    call_command(
        "reset_password", "syn-owner-like", reason="forgot; identified by phone", stdout=out
    )
    assert "Temporary password" in out.getvalue()
    person.refresh_from_db()
    assert person.must_change_password and person.session_generation == before + 1
    assert not person.check_password(password)
    event = IdentityEvent.objects.get(action="password.reset")
    assert event.actor is None and event.actor_label == services.CONSOLE_ACTOR
    assert "identified by phone" in str(event.detail)
    assert "Temporary" not in str(event.detail)  # the password itself is never recorded


def test_g01_03_the_console_reset_clears_a_lockout_and_needs_a_reason(
    make_user: MakeUser, frozen_clock: Clock
) -> None:
    person = make_user("owner-like")
    for _ in range(5):
        with pytest.raises(ClinicError):
            services.authenticate_credentials(person.username, "wrong", at=frozen_clock.now())
    with pytest.raises(CommandError):
        call_command("reset_password", "syn-owner-like", reason=" ", stdout=StringIO())
    out = StringIO()
    call_command("reset_password", "syn-owner-like", reason="locked out", stdout=out)
    person.refresh_from_db()
    assert person.locked_until is None and person.failed_sign_ins == 0
    # Since D01-23 wrong passwords pause the source instead of setting locked_until, so the two
    # fields above no longer show the lockout; the sign-in itself must work again (review P3-4).
    temporary = out.getvalue().rsplit("(shown once): ", 1)[1].strip()
    assert services.authenticate_credentials(person.username, temporary, at=frozen_clock.now())


def test_g01_03_djangos_unaudited_commands_are_refused() -> None:
    with pytest.raises(CommandError, match="reset_password"):
        call_command("changepassword", "syn-anyone")
    with pytest.raises(CommandError, match="bootstrap_access"):
        call_command("createsuperuser", no_input=True)


def test_g01_08_rejecting_a_pending_grant_of_a_restricted_holder_needs_the_authority(
    designated: User, second_admin: User, authority_for: AuthorityFor, frozen_clock: Clock
) -> None:
    other, _ = services.console_bootstrap(
        "syn-owner2", "SYN Owner2", ["user.manage", "grant.restricted"],
        reason="second authority", at=frozen_clock.now(),
    )  # fmt: skip
    third, _ = services.console_bootstrap(
        "syn-owner3", "SYN Owner3", ["user.manage", "grant.restricted"],
        reason="third authority", at=frozen_clock.now(),
    )  # fmt: skip
    pending = services.grant_capability(
        authority_for(designated), grantee=other, capability="stock.adjust", reason="y"
    )
    with pytest.raises(ClinicError):  # a user manager cannot reject (= revoke) it
        services.review_grant(authority_for(second_admin), pending, approve=False, note="no")
    pending.refresh_from_db()
    assert pending.revoked_at is None
    services.review_grant(
        authority_for(third), pending, approve=False, note="no"
    )  # the authority can


def test_g01_09_changing_a_password_is_refused_while_locked(
    make_user: MakeUser, frozen_clock: Clock, password: str
) -> None:
    person = make_user("nurse")
    for _ in range(5):
        with pytest.raises(ClinicError):
            services.change_password(
                person, "wrong", "SYN-a-new-long-passphrase-1", at=frozen_clock.now()
            )
    # Even the right current password does not get through while the account is locked.
    with pytest.raises(ClinicError):
        services.change_password(
            person, password, "SYN-a-new-long-passphrase-1", at=frozen_clock.now()
        )
    frozen_clock.advance(minutes=16)
    services.change_password(person, password, "SYN-a-new-long-passphrase-1", at=frozen_clock.now())


def test_g01_10_cover_can_be_confirmed_and_ended_in_the_application(
    designated: User, second_admin: User, make_user: MakeUser, authority_for: AuthorityFor,
    password: str, frozen_clock: Clock,
) -> None:  # fmt: skip
    keeper, _ = _privileged_person(designated, second_admin, authority_for, make_user)
    borrower = make_user("borrower")
    cover = services.create_delegation(
        authority_for(designated), delegator=keeper, delegate=borrower, capability="stock.adjust",
        starts_at=frozen_clock.now(), ends_at=frozen_clock.now() + timedelta(days=2), reason="away",
    )  # fmt: skip
    assert "stock.adjust" not in caps(borrower, frozen_clock.now())
    second_admin.set_password(password)
    second_admin.must_change_password = False
    second_admin.save()
    enrol(second_admin, frozen_clock.now())
    client = sign_in_client(second_admin, password, frozen_clock)
    page = client.get(f"/people/{borrower.pk}/access/").content.decode()
    assert f"/people/covers/{cover.pk}/review/" in page
    assert (
        client.post(f"/people/covers/{cover.pk}/review/", {"reason": "checked"}).status_code == 302
    )
    assert "stock.adjust" in caps(borrower, frozen_clock.now())
    assert (
        client.post(f"/people/covers/{cover.pk}/revoke/", {"reason": "back early"}).status_code
        == 302
    )
    assert "stock.adjust" not in caps(borrower, frozen_clock.now())
    assert client.get(f"/people/covers/{cover.pk}/bogus/").status_code == 404


def test_g01_10_cover_for_someone_who_has_not_chosen_a_password_is_not_confirmed(
    designated: User, second_admin: User, make_user: MakeUser, authority_for: AuthorityFor,
    frozen_clock: Clock,
) -> None:  # fmt: skip
    keeper, _ = _privileged_person(designated, second_admin, authority_for, make_user)
    newcomer, _temporary = services.create_user(
        authority_for(designated), username="syn-newcomer", full_name="SYN Newcomer"
    )
    cover = services.create_delegation(
        authority_for(designated), delegator=keeper, delegate=newcomer, capability="stock.adjust",
        starts_at=frozen_clock.now(), ends_at=frozen_clock.now() + timedelta(days=2), reason="x",
    )  # fmt: skip
    with pytest.raises(ClinicError):
        services.review_delegation(authority_for(second_admin), cover)


def test_g01_11_access_cannot_start_in_the_past(
    designated: User, make_user: MakeUser, authority_for: AuthorityFor, frozen_clock: Clock
) -> None:
    person = make_user("nurse")
    with pytest.raises(ClinicError):
        services.grant_capability(
            authority_for(designated), grantee=person, capability="stock.read", reason="x",
            effective_from=frozen_clock.now() - timedelta(days=30),
        )  # fmt: skip
    ok = services.grant_capability(
        authority_for(designated), grantee=person, capability="stock.read", reason="x",
        effective_from=frozen_clock.now() - timedelta(minutes=1),
    )  # fmt: skip
    assert ok.effective_from < frozen_clock.now()  # a minute of clock slack is allowed


def test_v5_the_lender_and_the_creator_can_end_their_own_cover_but_a_stranger_cannot(
    designated: User, second_admin: User, make_user: MakeUser, authority_for: AuthorityFor,
    password: str, frozen_clock: Clock,
) -> None:  # fmt: skip
    lender = make_user("lender")
    services.grant_capability(
        authority_for(designated), grantee=lender, capability="receipt.post", reason="x"
    )
    borrower, stranger = make_user("borrower"), make_user("stranger")
    cover = services.create_delegation(
        authority_for(lender), delegator=lender, delegate=borrower, capability="receipt.post",
        starts_at=frozen_clock.now(), ends_at=frozen_clock.now() + timedelta(days=2), reason="away",
    )  # fmt: skip
    outsider = sign_in_client(stranger, password)
    assert outsider.get(f"/people/covers/{cover.pk}/revoke/").status_code == 403
    assert outsider.post(f"/people/covers/{cover.pk}/revoke/", {"reason": "x"}).status_code == 403
    assert "receipt.post" in caps(borrower, frozen_clock.now())
    assert outsider.get(f"/people/covers/{cover.pk}/review/").status_code == 403
    owner = sign_in_client(lender, password)
    assert (
        owner.get(f"/people/covers/{cover.pk}/review/").status_code == 403
    )  # review: managers only
    assert owner.post(f"/people/covers/{cover.pk}/revoke/", {"reason": "back"}).status_code == 302
    assert "receipt.post" not in caps(borrower, frozen_clock.now())
