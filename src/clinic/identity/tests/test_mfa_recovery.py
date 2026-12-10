"""MFA, recovery codes, resets and leaver revocation with a synthetic account (T20)."""

from collections.abc import Callable
from datetime import timedelta

import pytest

from clinic.identity import services, totp
from clinic.identity.models import IdentityEvent, RecoveryCode, User
from clinic.identity.permissions import Authority, holds_privileged
from clinic.identity.testing import Clock, caps, enrol
from clinic.shared.errors import ClinicError, ErrorCode

pytestmark = pytest.mark.django_db

MakeUser = Callable[..., User]
AuthorityFor = Callable[..., Authority]


def _code(user: User, at_offset: int = 0, *, at: object) -> str:
    user.refresh_from_db()
    return totp.code_for(user.mfa_secret, totp.step_at(at) + at_offset)  # type: ignore[arg-type]


def test_enrolment_needs_a_first_valid_code_and_gives_ten_distinct_recovery_codes(
    make_user: MakeUser, frozen_clock: Clock
) -> None:
    person = make_user("nurse")
    secret = services.begin_mfa_enrolment(person, mfa_verified=False, at=frozen_clock.now())
    with pytest.raises(ClinicError):
        services.confirm_mfa_enrolment(person, "000000", at=frozen_clock.now())
    assert not person.mfa_enrolled
    codes = services.confirm_mfa_enrolment(
        person, totp.code_for(secret, totp.step_at(frozen_clock.now())), at=frozen_clock.now()
    )
    assert person.mfa_enrolled and len(codes) == len(set(codes)) == 10
    assert RecoveryCode.objects.filter(user=person, used_at__isnull=True).count() == 10


def test_recovery_codes_are_stored_hashed_not_in_clear(
    make_user: MakeUser, frozen_clock: Clock
) -> None:
    person = make_user("nurse")
    codes = enrol(person, frozen_clock.now())
    stored = set(RecoveryCode.objects.values_list("code_hash", flat=True))
    assert not stored & {code for code in codes} and not stored & {
        c.replace("-", "") for c in codes
    }


def test_a_totp_code_works_once_per_step(make_user: MakeUser, frozen_clock: Clock) -> None:
    person = make_user("nurse")
    enrol(person, frozen_clock.now())
    frozen_clock.advance(seconds=31)  # the enrolment code's step is used up
    code = _code(person, at=frozen_clock.now())
    services.verify_mfa(person, code, at=frozen_clock.now())
    with pytest.raises(ClinicError):
        services.verify_mfa(person, code, at=frozen_clock.now())  # replay in the same step
    frozen_clock.advance(seconds=30)
    services.verify_mfa(person, _code(person, at=frozen_clock.now()), at=frozen_clock.now())


def test_five_wrong_codes_lock_the_account_for_fifteen_minutes(
    make_user: MakeUser, frozen_clock: Clock
) -> None:
    person = make_user("nurse")
    enrol(person, frozen_clock.now())
    frozen_clock.advance(seconds=31)
    for _ in range(5):
        with pytest.raises(ClinicError):
            services.verify_mfa(person, "000000", at=frozen_clock.now())
    person.refresh_from_db()
    assert person.locked_until is not None
    with pytest.raises(ClinicError):  # even the right code is refused while locked
        services.verify_mfa(person, _code(person, at=frozen_clock.now()), at=frozen_clock.now())
    frozen_clock.advance(minutes=16)
    services.verify_mfa(person, _code(person, at=frozen_clock.now()), at=frozen_clock.now())


def test_a_recovery_code_works_once_and_reports_what_remains(
    make_user: MakeUser, frozen_clock: Clock
) -> None:
    person = make_user("nurse")
    codes = enrol(person, frozen_clock.now())
    assert services.use_recovery_code(person, codes[0], at=frozen_clock.now()) == 9
    with pytest.raises(ClinicError):
        services.use_recovery_code(person, codes[0], at=frozen_clock.now())
    # Case, spaces and dashes in a typed code do not matter.
    typed = codes[1].replace("-", " ").lower()
    assert services.use_recovery_code(person, typed, at=frozen_clock.now()) == 8


def test_an_unknown_recovery_code_is_refused_and_counts_toward_lockout(
    make_user: MakeUser, frozen_clock: Clock
) -> None:
    person = make_user("nurse")
    enrol(person, frozen_clock.now())
    for _ in range(5):
        with pytest.raises(ClinicError):
            services.use_recovery_code(person, "AAAA-AAAA-AAAA-AAAA", at=frozen_clock.now())
    person.refresh_from_db()
    assert person.locked_until is not None


def test_changing_the_authenticator_needs_the_current_one(
    make_user: MakeUser, frozen_clock: Clock
) -> None:
    person = make_user("nurse")
    enrol(person, frozen_clock.now())
    with pytest.raises(ClinicError):
        services.begin_mfa_enrolment(person, mfa_verified=False, at=frozen_clock.now())
    services.begin_mfa_enrolment(person, mfa_verified=True, at=frozen_clock.now())


def test_lost_authenticator_and_codes_an_admin_resets_it_audited_and_sessions_end(
    designated: User, make_user: MakeUser, authority_for: AuthorityFor, frozen_clock: Clock
) -> None:
    nurse = make_user("nurse")
    enrol(nurse, frozen_clock.now())
    generation = nurse.session_generation
    services.admin_reset_mfa(
        authority_for(designated), nurse, reason="identified in person with clinic ID"
    )
    nurse.refresh_from_db()
    assert not nurse.mfa_enrolled and nurse.mfa_secret == ""
    assert nurse.session_generation == generation + 1  # every session of theirs is now void
    assert RecoveryCode.objects.filter(user=nurse).count() == 0
    event = IdentityEvent.objects.get(action="mfa.reset", outcome="ok")
    assert event.actor_id == designated.pk and event.target_user_id == nurse.pk
    assert "identified in person" in str(event.detail)


def test_nobody_resets_their_own_mfa(designated: User, authority_for: AuthorityFor) -> None:
    with pytest.raises(ClinicError):
        services.admin_reset_mfa(authority_for(designated), designated, reason="lost")


def test_resetting_the_mfa_of_a_privileged_holder_needs_the_designated_authority(
    designated: User, second_admin: User, make_user: MakeUser,
    authority_for: AuthorityFor, frozen_clock: Clock,
) -> None:  # fmt: skip
    # second_admin holds user.manage (privileged) but not the restricted authority; resetting
    # the designated owner's MFA, or anyone holding privileged access, is refused to them.
    enrol(designated, frozen_clock.now())
    with pytest.raises(ClinicError) as excinfo:
        services.admin_reset_mfa(authority_for(second_admin), designated, reason="lost phone")
    assert excinfo.value.code is ErrorCode.FORBIDDEN
    designated.refresh_from_db()
    assert designated.mfa_enrolled


def test_after_a_reset_privileged_powers_stay_inert_until_the_person_enrols_again(
    designated: User, second_admin: User, authority_for: AuthorityFor, frozen_clock: Clock
) -> None:
    enrol(second_admin, frozen_clock.now())
    assert "user.manage" in caps(second_admin, frozen_clock.now(), mfa=True)
    services.admin_reset_mfa(authority_for(designated), second_admin, reason="lost phone")
    second_admin.refresh_from_db()
    assert holds_privileged(second_admin, frozen_clock.now())  # forces enrolment at next sign-in
    assert "user.manage" not in caps(second_admin, frozen_clock.now(), mfa=False)


def test_the_console_path_resets_mfa_when_nobody_in_the_clinic_can(
    make_user: MakeUser, frozen_clock: Clock
) -> None:
    owner = make_user("lonely-owner")
    enrol(owner, frozen_clock.now())
    services.console_reset_mfa(
        "SYN-Lonely-Owner",
        reason="sole owner lost phone; verified by phone call",
        at=frozen_clock.now(),
    )
    owner.refresh_from_db()
    assert not owner.mfa_enrolled
    event = IdentityEvent.objects.get(action="mfa.reset")
    assert event.actor is None and event.actor_label == services.CONSOLE_ACTOR


def test_a_leaver_loses_everything_at_once(
    designated: User, make_user: MakeUser, authority_for: AuthorityFor, frozen_clock: Clock
) -> None:
    leaver, cover = make_user("leaver"), make_user("cover")
    services.grant_capability(
        authority_for(designated), grantee=leaver, capability="stock.read", reason="counter"
    )
    services.create_delegation(
        authority_for(leaver),
        delegator=leaver,
        delegate=cover,
        capability="stock.read",
        starts_at=frozen_clock.now(),
        ends_at=frozen_clock.now() + timedelta(days=3),
        reason="holiday",
    )
    assert "stock.read" in caps(cover, frozen_clock.now())
    generation = leaver.session_generation
    services.deactivate_user(authority_for(designated), leaver, reason="left the clinic")
    leaver.refresh_from_db()
    assert not leaver.is_active and leaver.session_generation == generation + 1
    assert caps(leaver, frozen_clock.now()) == frozenset()
    assert "stock.read" not in caps(cover, frozen_clock.now())  # their cover ended with them


def test_a_user_manager_cannot_end_access_for_a_privileged_holder_or_themselves(
    designated: User, second_admin: User, authority_for: AuthorityFor
) -> None:
    with pytest.raises(ClinicError):
        services.deactivate_user(authority_for(second_admin), designated, reason="coup")
    with pytest.raises(ClinicError):
        services.deactivate_user(authority_for(second_admin), second_admin, reason="self")


def test_changing_a_password_ends_other_sessions(
    make_user: MakeUser, password: str, frozen_clock: Clock
) -> None:
    person = make_user("nurse")
    generation = person.session_generation
    services.change_password(
        person, password, "SYN-a-completely-different-passphrase-9", at=frozen_clock.now()
    )
    assert person.session_generation == generation + 1
    assert not person.must_change_password


def test_weak_and_unchanged_passwords_are_refused(
    make_user: MakeUser, password: str, frozen_clock: Clock
) -> None:
    person = make_user("nurse")
    for new in ("short", "12345678901234", "password1234", password):
        with pytest.raises(ClinicError):
            services.change_password(person, password, new, at=frozen_clock.now())


def test_wrong_passwords_lock_the_account_and_give_one_uniform_refusal(
    make_user: MakeUser, password: str, frozen_clock: Clock
) -> None:
    make_user("nurse")
    messages = set()
    for _ in range(5):
        with pytest.raises(ClinicError) as excinfo:
            services.authenticate_credentials("syn-nurse", "wrong", at=frozen_clock.now())
        messages.add(excinfo.value.message)
    with pytest.raises(ClinicError) as unknown:
        services.authenticate_credentials("syn-nobody", "wrong", at=frozen_clock.now())
    messages.add(unknown.value.message)
    with pytest.raises(ClinicError) as locked:  # right password, but locked
        services.authenticate_credentials("syn-nurse", password, at=frozen_clock.now())
    messages.add(locked.value.message)
    assert messages == {services.SIGN_IN_REFUSED}  # no hint whether the name exists or is locked
    frozen_clock.advance(minutes=16)
    assert services.authenticate_credentials("SYN-Nurse", password, at=frozen_clock.now())
