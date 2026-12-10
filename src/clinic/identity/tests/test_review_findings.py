"""Regression tests for the Opus refutation review of the identity code (task record F-01..).

Each test reproduces a scenario the reviewer described and asserts the refusal. Names carry the
finding ID: C = critical, M = major, N = minor.
"""

from collections.abc import Callable
from datetime import timedelta
from typing import Any

import pytest
from django.test import Client

from clinic.identity import services, totp
from clinic.identity.models import CapabilityGrant, Delegation, IdentityEvent, User
from clinic.identity.permissions import Authority, holds_privileged
from clinic.identity.testing import Clock, caps, enrol
from clinic.shared.errors import ClinicError

pytestmark = pytest.mark.django_db

MakeUser = Callable[..., User]
AuthorityFor = Callable[..., Authority]


def _grant_reviewed(
    designated: User,
    second_admin: User,
    authority_for: AuthorityFor,
    who: User,
    name: str,
    **kw: Any,
) -> CapabilityGrant:
    grant = services.grant_capability(
        authority_for(designated), grantee=who, capability=name, reason="synthetic", **kw
    )
    services.review_grant(authority_for(second_admin), grant, approve=True)
    return grant


def test_c1_a_correct_password_does_not_reset_the_count_of_wrong_codes(
    make_user: MakeUser, password: str, frozen_clock: Clock
) -> None:
    person = make_user("nurse")
    enrol(person, frozen_clock.now())
    frozen_clock.advance(seconds=31)
    for _ in range(4):
        with pytest.raises(ClinicError):
            services.verify_mfa(person, "000000", at=frozen_clock.now())
        # The thief signs in again with the stolen password between guesses.
        services.authenticate_credentials(person.username, password, at=frozen_clock.now())
    with pytest.raises(ClinicError):
        services.verify_mfa(person, "000000", at=frozen_clock.now())  # the fifth wrong code
    person.refresh_from_db()
    assert person.locked_until is not None  # locked despite the interleaved sign-ins


def test_c1_a_correct_code_resets_only_the_code_counter(
    make_user: MakeUser, frozen_clock: Clock
) -> None:
    person = make_user("nurse")
    enrol(person, frozen_clock.now())
    frozen_clock.advance(seconds=31)
    for _ in range(3):
        with pytest.raises(ClinicError):
            services.verify_mfa(person, "000000", at=frozen_clock.now())
    code = totp.code_for(person.mfa_secret, totp.step_at(frozen_clock.now()))
    services.verify_mfa(person, code, at=frozen_clock.now())
    person.refresh_from_db()
    assert person.failed_second_steps == 0


def test_c2_a_future_dated_privileged_grant_still_counts_as_privileged(
    designated: User, second_admin: User, make_user: MakeUser, authority_for: AuthorityFor,
    frozen_clock: Clock,
) -> None:  # fmt: skip
    bob = make_user("bob")
    _grant_reviewed(
        designated, second_admin, authority_for, bob, "stock.adjust",
        effective_from=frozen_clock.now() + timedelta(days=7),
    )  # fmt: skip
    assert holds_privileged(bob, frozen_clock.now())
    with pytest.raises(ClinicError):  # user.manage alone cannot reset the account's password
        services.reset_password(authority_for(second_admin), bob, reason="x")
    with pytest.raises(ClinicError):
        services.admin_reset_mfa(authority_for(second_admin), bob, reason="x")
    with pytest.raises(ClinicError):
        services.deactivate_user(authority_for(second_admin), bob, reason="x")
    # The designated authority can, and it is audited.
    assert services.reset_password(authority_for(designated), bob, reason="forgot it")


def test_c2_credentials_of_a_restricted_holder_are_reset_only_from_the_console(
    designated: User, make_user: MakeUser, authority_for: AuthorityFor, frozen_clock: Clock
) -> None:
    other_owner, _ = services.console_bootstrap(
        "syn-owner2", "SYN Owner2", ["user.manage", "grant.restricted"],
        reason="second authority", at=frozen_clock.now(),
    )  # fmt: skip
    with pytest.raises(ClinicError):  # one designated authority cannot take over another
        services.reset_password(authority_for(designated), other_owner, reason="x")
    with pytest.raises(ClinicError):
        services.admin_reset_mfa(authority_for(designated), other_owner, reason="x")
    denied = IdentityEvent.objects.filter(outcome="denied", target_user=other_owner)
    assert denied.count() == 2
    services.console_reset_mfa("syn-owner2", reason="verified by phone", at=frozen_clock.now())


def test_m1_a_user_manager_cannot_strip_the_designated_authority(
    designated: User, second_admin: User, authority_for: AuthorityFor
) -> None:
    grant = designated.grants.get(capability_id="user.manage")
    with pytest.raises(ClinicError):
        services.revoke_grant(authority_for(second_admin), grant, reason="coup")
    grant.refresh_from_db()
    assert grant.revoked_at is None
    assert IdentityEvent.objects.filter(action="grant.revoke", outcome="denied").exists()


def test_m1_revoking_an_ordinary_persons_privileged_grant_stays_possible(
    designated: User, second_admin: User, make_user: MakeUser, authority_for: AuthorityFor,
    frozen_clock: Clock,
) -> None:  # fmt: skip
    keeper = make_user("keeper")
    grant = _grant_reviewed(designated, second_admin, authority_for, keeper, "stock.adjust")
    services.revoke_grant(authority_for(second_admin), grant, reason="misused")
    assert "stock.adjust" not in caps(keeper, frozen_clock.now())


def test_m2_a_privileged_grant_cannot_be_confirmed_before_the_person_chose_a_password(
    designated: User, second_admin: User, authority_for: AuthorityFor
) -> None:
    newcomer, _temporary = services.create_user(
        authority_for(designated), username="syn-newcomer", full_name="SYN Newcomer"
    )
    grant = services.grant_capability(
        authority_for(designated), grantee=newcomer, capability="stock.adjust", reason="x"
    )
    with pytest.raises(ClinicError):  # the creator still knows the temporary password
        services.review_grant(authority_for(second_admin), grant, approve=True)
    newcomer.must_change_password = False  # the person signs in and chooses their own
    newcomer.save()
    services.review_grant(authority_for(second_admin), grant, approve=True)


def test_m3_replacing_the_authenticator_ends_other_sessions(
    make_user: MakeUser, frozen_clock: Clock
) -> None:
    person = make_user("nurse")
    enrol(person, frozen_clock.now())
    before = person.session_generation
    secret = services.begin_mfa_enrolment(person, mfa_verified=True, at=frozen_clock.now())
    frozen_clock.advance(seconds=31)
    services.confirm_mfa_enrolment(
        person, totp.code_for(secret, totp.step_at(frozen_clock.now())), at=frozen_clock.now()
    )
    assert person.session_generation == before + 1


def test_m4_a_refused_bundle_self_grant_leaves_an_audit_record(
    designated: User, authority_for: AuthorityFor
) -> None:
    with pytest.raises(ClinicError):
        services.apply_bundle(
            authority_for(designated), grantee=designated, bundle="counter", reason="x"
        )
    assert IdentityEvent.objects.filter(
        action="grant.bundle", outcome="denied", actor=designated
    ).exists()
    assert CapabilityGrant.objects.filter(user=designated).count() == 2  # only the bootstrap


def test_m5_refusals_about_restricted_powers_are_recorded(
    designated: User, second_admin: User, make_user: MakeUser, authority_for: AuthorityFor
) -> None:
    clerk = make_user("clerk")
    grant = services.grant_capability(
        authority_for(designated), grantee=clerk, capability="payroll.read", reason="x"
    )
    with pytest.raises(ClinicError):
        services.review_grant(authority_for(second_admin), grant, approve=True)
    with pytest.raises(ClinicError):
        services.revoke_grant(authority_for(second_admin), grant, reason="x")
    actions = set(
        IdentityEvent.objects.filter(outcome="denied", actor=second_admin).values_list(
            "action", flat=True
        )
    )
    assert {"grant.review", "grant.revoke"} <= actions


def test_m6_an_exception_grant_lapses_without_a_followup_review(
    designated: User, second_admin: User, make_user: MakeUser, authority_for: AuthorityFor,
    frozen_clock: Clock, settings: object,
) -> None:  # fmt: skip
    settings.CLINIC_SELF_APPROVAL_EXCEPTIONS = {"stock.adjust"}  # type: ignore[attr-defined]
    keeper = make_user("keeper")
    grant = services.grant_capability(
        authority_for(designated), grantee=keeper, capability="stock.adjust",
        reason="small team", review_exception_note="only two of us",
    )  # fmt: skip
    assert "stock.adjust" in caps(keeper, frozen_clock.now())
    frozen_clock.advance(days=29)
    assert "stock.adjust" in caps(keeper, frozen_clock.now())
    frozen_clock.advance(days=2)
    assert "stock.adjust" not in caps(keeper, frozen_clock.now())  # nobody followed up
    services.followup_review(authority_for(second_admin), grant)
    assert "stock.adjust" in caps(keeper, frozen_clock.now())  # the follow-up restores it


def test_m6_console_bootstrap_grants_do_not_lapse(designated: User, frozen_clock: Clock) -> None:
    frozen_clock.advance(days=400)
    assert {"user.manage", "grant.restricted"} <= caps(designated, frozen_clock.now())


def test_m7_following_up_a_restricted_grant_needs_the_restricted_authority(
    designated: User, second_admin: User, authority_for: AuthorityFor, frozen_clock: Clock
) -> None:
    restricted = designated.grants.get(capability_id="grant.restricted")
    with pytest.raises(ClinicError):
        services.followup_review(authority_for(second_admin), restricted)
    other_owner, _ = services.console_bootstrap(
        "syn-owner2", "SYN Owner2", ["user.manage", "grant.restricted"],
        reason="second authority", at=frozen_clock.now(),
    )  # fmt: skip
    services.followup_review(authority_for(other_owner), restricted)


def test_m8_cover_does_not_come_back_when_the_lender_is_regranted(
    designated: User, second_admin: User, make_user: MakeUser, authority_for: AuthorityFor,
    frozen_clock: Clock,
) -> None:  # fmt: skip
    lender, borrower = make_user("lender"), make_user("borrower")
    grant = services.grant_capability(
        authority_for(designated), grantee=lender, capability="receipt.post", reason="x"
    )
    services.create_delegation(
        authority_for(lender), delegator=lender, delegate=borrower, capability="receipt.post",
        starts_at=frozen_clock.now(), ends_at=frozen_clock.now() + timedelta(days=5), reason="away",
    )  # fmt: skip
    services.revoke_grant(authority_for(designated), grant, reason="role ended")
    assert Delegation.objects.get(delegate=borrower).revoked_at is not None
    services.grant_capability(
        authority_for(designated), grantee=lender, capability="receipt.post", reason="back again"
    )
    assert "receipt.post" in caps(lender, frozen_clock.now())
    assert "receipt.post" not in caps(borrower, frozen_clock.now())  # old cover stays ended


def test_n1_guessing_the_current_password_through_password_change_locks_the_account(
    make_user: MakeUser, frozen_clock: Clock
) -> None:
    person = make_user("nurse")
    for _ in range(5):
        with pytest.raises(ClinicError):
            services.change_password(
                person, "wrong", "SYN-a-new-long-passphrase-1", at=frozen_clock.now()
            )
    person.refresh_from_db()
    assert person.locked_until is not None


def test_n9_enrolment_confirmation_is_refused_while_locked(
    make_user: MakeUser, frozen_clock: Clock
) -> None:
    person = make_user("nurse")
    secret = services.begin_mfa_enrolment(person, mfa_verified=False, at=frozen_clock.now())
    for _ in range(5):
        with pytest.raises(ClinicError):
            services.confirm_mfa_enrolment(person, "000000", at=frozen_clock.now())
    good = totp.code_for(secret, totp.step_at(frozen_clock.now()))
    with pytest.raises(ClinicError):
        services.confirm_mfa_enrolment(person, good, at=frozen_clock.now())
    assert not person.mfa_enrolled


def test_n10_bootstrap_regrants_an_expired_grant(frozen_clock: Clock) -> None:
    user, _ = services.console_bootstrap(
        "syn-owner", "SYN Owner", ["user.manage"], reason="first", at=frozen_clock.now()
    )
    CapabilityGrant.objects.filter(user=user).update(
        effective_until=frozen_clock.now() + timedelta(hours=1)
    )
    frozen_clock.advance(days=2)
    assert "user.manage" not in caps(user, frozen_clock.now())
    services.console_bootstrap(
        "syn-owner", "SYN Owner", ["user.manage"], reason="again", at=frozen_clock.now()
    )
    assert "user.manage" in caps(user, frozen_clock.now())


def test_n11_the_lender_cannot_confirm_their_own_cover(
    designated: User, make_user: MakeUser, authority_for: AuthorityFor, frozen_clock: Clock,
    second_admin: User,
) -> None:  # fmt: skip
    lender, borrower = make_user("lender"), make_user("borrower")
    grant = services.grant_capability(
        authority_for(designated), grantee=lender, capability="stock.adjust", reason="x"
    )
    services.review_grant(authority_for(second_admin), grant, approve=True)
    # A manager creates the cover on the lender's behalf; the lender is also a user manager.
    cover = services.create_delegation(
        authority_for(designated), delegator=lender, delegate=borrower, capability="stock.adjust",
        starts_at=frozen_clock.now(), ends_at=frozen_clock.now() + timedelta(days=2), reason="away",
    )  # fmt: skip
    with pytest.raises(ClinicError):
        services.review_delegation(authority_for(lender), cover)


def test_n13_user_manage_can_never_be_a_self_approval_exception(
    designated: User, make_user: MakeUser, authority_for: AuthorityFor, settings: object
) -> None:
    settings.CLINIC_SELF_APPROVAL_EXCEPTIONS = {"user.manage"}  # type: ignore[attr-defined]
    with pytest.raises(ClinicError):
        services.grant_capability(
            authority_for(designated), grantee=make_user("friend"), capability="user.manage",
            reason="x", review_exception_note="sock puppet",
        )  # fmt: skip


def test_n3_the_session_key_changes_after_the_second_step_and_sessions_expire(
    designated: User, password: str, frozen_clock: Clock
) -> None:
    designated.set_password(password)
    designated.must_change_password = False
    designated.save()
    enrol(designated, frozen_clock.now())
    frozen_clock.advance(seconds=31)
    client = Client()
    client.post("/login/", {"username": designated.username, "password": password})
    before = client.session.session_key
    designated.refresh_from_db()
    code = totp.code_for(designated.mfa_secret, totp.step_at(frozen_clock.now()))
    client.post("/login/mfa/", {"code": code})
    assert client.session.session_key != before
    assert client.get("/people/").status_code == 200
    frozen_clock.advance(hours=13)  # beyond the absolute lifetime, however active
    response = client.get("/people/")
    assert response.status_code == 302 and response["Location"].startswith("/login/")


def test_json_callers_with_a_pending_step_get_401_not_a_redirect(
    designated: User, password: str, frozen_clock: Clock
) -> None:
    designated.set_password(password)
    designated.must_change_password = False
    designated.save()
    enrol(designated, frozen_clock.now())
    client = Client()
    client.post("/login/", {"username": designated.username, "password": password})
    response = client.get("/people/", HTTP_ACCEPT="application/json")
    assert response.status_code == 401
    assert response.json()["code"] == "AUTH_EXPIRED"


def test_deactivating_an_already_inactive_person_is_harmless(
    designated: User, make_user: MakeUser, authority_for: AuthorityFor
) -> None:
    leaver = make_user("leaver")
    services.deactivate_user(authority_for(designated), leaver, reason="left")
    leaver.refresh_from_db()
    services.deactivate_user(authority_for(designated), leaver, reason="left again")
    assert not leaver.is_active
