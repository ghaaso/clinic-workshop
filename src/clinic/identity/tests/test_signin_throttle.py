"""The sign-in throttle (F-S01-1, D01-23): guessing is slowed and stopped per source, account
and address, and nobody outside can shut a named person out of their own devices.

Addresses are documentation ranges (RFC 5737, RFC 3849); accounts are synthetic.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from datetime import timedelta
from io import StringIO
from typing import Any

import pytest
from django.core.management import call_command
from django.test import Client, RequestFactory

from clinic.identity import services, throttle, totp
from clinic.identity.models import IdentityEvent, SignInThrottle, User
from clinic.identity.testing import Clock, enrol, sign_in_client
from clinic.identity.throttle import SignInOrigin
from clinic.shared.errors import ClinicError

pytestmark = pytest.mark.django_db
MakeUser = Callable[..., User]

ATTACKER = "203.0.113.7"
HOME = "198.51.100.20"
WRONG = "SYN-not-the-password"


def _post(client: Client, username: str, password: str) -> int:
    return client.post("/login/", {"username": username, "password": password}).status_code


def _at(address: str) -> Client:
    return Client(REMOTE_ADDR=address)


def _signed_in_device(address: str, user: User, password: str) -> Client:
    """A browser that has signed in as ``user`` once (so it holds a device cookie), then out."""
    client = _at(address)
    assert _post(client, user.username, password) == 302
    client.post("/logout/")
    return client


def _actions() -> Counter[str]:
    """How many sign-in events of each action exist (events at one instant have no order)."""
    return Counter(
        IdentityEvent.objects.filter(action__startswith="signin.").values_list("action", flat=True)
    )


def _fail(username: str, origin: SignInOrigin, clock: Clock, times: int = 1) -> None:
    for _ in range(times):
        with pytest.raises(ClinicError):
            services.authenticate_credentials(username, WRONG, at=clock.now(), origin=origin)


# --- the attack the probe found ---------------------------------------------------------------


def test_an_attacker_at_one_address_cannot_stop_the_person_signing_in_from_another(
    make_user: MakeUser, password: str
) -> None:
    nurse = make_user("nurse")
    attacker = _at(ATTACKER)
    for _ in range(12):
        assert _post(attacker, nurse.username, WRONG) == 200
    # Guessing from that address has stopped: even the right password is refused there.
    assert _post(attacker, nurse.username, password) == 200
    # The person, anywhere else, is not affected.
    assert _post(_at(HOME), nurse.username, password) == 302
    nurse.refresh_from_db()
    assert nurse.locked_until is None  # the account itself was never locked


def test_guessing_from_one_address_stops_after_five_and_each_later_failure_pauses_again(
    make_user: MakeUser, password: str, frozen_clock: Clock
) -> None:
    nurse = make_user("nurse")
    attacker = _at(ATTACKER)
    for _ in range(4):
        _post(attacker, nurse.username, WRONG)
    assert _post(attacker, nurse.username, WRONG) == 200  # the fifth pauses this source
    assert _post(attacker, nurse.username, password) == 200
    frozen_clock.advance(minutes=16)
    assert _post(attacker, nurse.username, WRONG) == 200  # one failure after the pause...
    assert _post(attacker, nurse.username, password) == 200  # ...pauses again at once (N5)
    frozen_clock.advance(minutes=16)
    assert _post(attacker, nurse.username, password) == 302


def test_guessing_from_many_addresses_is_capped_for_the_account_but_not_on_its_devices(
    make_user: MakeUser, password: str
) -> None:
    nurse = make_user("nurse")
    phone = _signed_in_device(HOME, nurse, password)
    for number in range(10):
        _post(_at(f"203.0.113.{number + 10}"), nurse.username, WRONG)
    # The tenth failure closed the account to sources it has not signed in from.
    assert _post(_at("192.0.2.50"), nurse.username, password) == 200
    assert IdentityEvent.objects.filter(
        action="signin.throttled", detail__counter="account", target_user=nurse
    ).exists()
    # The person's own device still has its own budget.
    assert _post(phone, nurse.username, password) == 302


def test_one_address_trying_many_names_is_paused_except_for_known_devices(
    make_user: MakeUser, password: str
) -> None:
    nurse, porter = make_user("nurse"), make_user("porter")
    shared = "198.51.100.9"  # the clinic's one public address, say
    desk = _signed_in_device(shared, nurse, password)
    attacker = _at(shared)
    for number in range(20):
        _post(attacker, f"syn-guess{number}", WRONG)
    assert IdentityEvent.objects.filter(action="signin.throttled", detail__counter="address")
    # Anyone at that address without a known device for their account waits...
    assert _post(_at(shared), porter.username, password) == 200
    # ...but the address pause never stops a device the account signed in on before.
    assert _post(desk, nurse.username, password) == 302


def test_a_device_cookie_only_helps_the_accounts_that_signed_in_on_it(
    make_user: MakeUser, password: str
) -> None:
    nurse, porter = make_user("nurse"), make_user("porter")
    porters_phone = _signed_in_device(HOME, porter, password)
    for number in range(10):
        _post(_at(f"203.0.113.{number + 10}"), nurse.username, WRONG)
        _post(_at(f"203.0.113.{number + 10}"), porter.username, WRONG)
    # Both accounts are closed to unknown sources; porter's own cookie lets porter in...
    assert _post(_at("192.0.2.59"), porter.username, password) == 200
    genuine = porters_phone.cookies[throttle.DEVICE_COOKIE].value
    # ...but not nurse, and a copy with its signature altered, or garbage, lets nobody in.
    assert _post(porters_phone, nurse.username, password) == 200
    forged = _at("192.0.2.60")
    forged.cookies[throttle.DEVICE_COOKIE] = genuine[:-2] + ("xx" if genuine[-2:] != "xx" else "yy")
    assert _post(forged, porter.username, password) == 200
    garbage = _at("192.0.2.61")
    garbage.cookies[throttle.DEVICE_COOKIE] = "not-a-signed-value"
    assert _post(garbage, porter.username, password) == 200
    assert _post(porters_phone, porter.username, password) == 302


def test_a_browser_is_remembered_only_once_the_second_step_is_passed(
    make_user: MakeUser, password: str, frozen_clock: Clock
) -> None:
    nurse = make_user("nurse")
    enrol(nurse, frozen_clock.now())
    client = _at(HOME)
    first = client.post("/login/", {"username": nurse.username, "password": password})
    assert first.status_code == 302 and throttle.DEVICE_COOKIE not in first.cookies
    frozen_clock.advance(seconds=31)
    nurse.refresh_from_db()
    code = totp.code_for(nurse.mfa_secret, totp.step_at(frozen_clock.now()))
    second = client.post("/login/mfa/", {"code": code})
    assert second.status_code == 302 and throttle.DEVICE_COOKIE in second.cookies


def test_a_temporary_password_does_not_make_a_known_device(
    make_user: MakeUser, password: str
) -> None:
    nurse = make_user("nurse", must_change_password=True)
    response = _at(HOME).post("/login/", {"username": nurse.username, "password": password})
    assert response.status_code == 302 and throttle.DEVICE_COOKIE not in response.cookies


def test_a_password_reset_ends_the_accounts_known_devices(
    make_user: MakeUser, password: str, frozen_clock: Clock
) -> None:
    nurse = make_user("nurse")
    phone = _signed_in_device(HOME, nurse, password)
    _user, temporary = services.console_reset_password(
        "syn-nurse", reason="password seen by someone else", at=frozen_clock.now()
    )
    for number in range(10):
        _post(_at(f"203.0.113.{number + 10}"), nurse.username, WRONG)
    # The phone's cookie names the old session generation: it is an unknown source now.
    assert _post(phone, nurse.username, temporary) == 200


def test_a_known_devices_failures_stay_on_its_own_counter(
    make_user: MakeUser, password: str
) -> None:
    nurse = make_user("nurse")
    phone = _signed_in_device(HOME, nurse, password)
    for _ in range(5):
        assert _post(phone, nurse.username, WRONG) == 200
    assert _post(phone, nurse.username, password) == 200  # that device is paused...
    assert not SignInThrottle.objects.filter(kind__in=["account", "address"]).exists()
    assert _post(_at("192.0.2.70"), nurse.username, password) == 302  # ...nothing else is


def test_two_sources_cannot_keep_the_account_closed_with_one_guess_a_quarter_hour(
    make_user: MakeUser, password: str, frozen_clock: Clock
) -> None:
    """Review P2-1, tightened by gate GI-01: after the account counter's first pause, sources
    already paused cannot pause it again (they are spent); a fresh source's failure does."""
    nurse = make_user("nurse")
    four, six = SignInOrigin("203.0.113.4"), SignInOrigin("2001:db8:6:6::/64")
    _fail("syn-nurse", four, frozen_clock, times=5)
    _fail("syn-nurse", six, frozen_clock, times=5)
    assert throttle.refusal("syn-nurse", nurse, SignInOrigin("192.0.2.1"), frozen_clock.now())
    for _ in range(4):  # one guess a quarter hour from the already-paused source
        frozen_clock.advance(minutes=16)
        _fail("syn-nurse", four, frozen_clock)
        assert (
            throttle.refusal("syn-nurse", nurse, SignInOrigin("192.0.2.1"), frozen_clock.now())
            is None
        )
    assert services.authenticate_credentials(
        "syn-nurse", password, at=frozen_clock.now(), origin=SignInOrigin("192.0.2.1")
    )
    _fail("syn-nurse", SignInOrigin("203.0.113.99"), frozen_clock)  # a fresh source
    assert throttle.refusal("syn-nurse", nurse, SignInOrigin("192.0.2.2"), frozen_clock.now())


def test_a_paused_attempt_is_refused_without_looking_at_the_password(
    make_user: MakeUser, password: str, frozen_clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_user("nurse")
    origin = SignInOrigin(ATTACKER)
    _fail("syn-nurse", origin, frozen_clock, times=5)
    _fail("syn-nobody", origin, frozen_clock, times=5)

    def boom(*args: Any, **kwargs: Any) -> bool:
        raise AssertionError("the password was checked while paused")

    monkeypatch.setattr(User, "check_password", boom)
    monkeypatch.setattr(services, "check_password", boom)
    for name in ("syn-nurse", "syn-nobody"):
        with pytest.raises(ClinicError) as refused:
            services.authenticate_credentials(name, password, at=frozen_clock.now(), origin=origin)
        assert refused.value.message == services.SIGN_IN_REFUSED


def test_unknown_names_are_counted_exactly_like_accounts(
    make_user: MakeUser, frozen_clock: Clock
) -> None:
    make_user("nurse")
    origin = SignInOrigin(ATTACKER)
    for name in ("syn-nurse", "syn-nobody"):
        _fail(name, origin, frozen_clock, times=5)
        user = User.objects.filter(username_key=name).first()
        assert throttle.refusal(name, user, origin, frozen_clock.now()) == "pair"
    pairs = SignInThrottle.objects.filter(kind="pair")
    assert sorted(pairs.values_list("failures", flat=True)) == [5, 5]
    # No row holds a typed name, so a password typed into the name field is not stored either.
    assert not SignInThrottle.objects.filter(key__contains="nurse").exists()
    assert not SignInThrottle.objects.filter(key__contains="nobody").exists()


# --- reset rules ------------------------------------------------------------------------------


def test_a_correct_sign_in_clears_the_counter_of_its_own_source(
    make_user: MakeUser, password: str, frozen_clock: Clock
) -> None:
    make_user("nurse")
    origin = SignInOrigin(HOME)
    for _ in range(2):
        _fail("syn-nurse", origin, frozen_clock, times=4)
        assert services.authenticate_credentials(
            "syn-nurse", password, at=frozen_clock.now(), origin=origin
        )


def test_an_unpaused_counter_starts_again_after_its_window(
    make_user: MakeUser, password: str, frozen_clock: Clock
) -> None:
    make_user("nurse")
    origin = SignInOrigin(HOME)
    _fail("syn-nurse", origin, frozen_clock, times=4)
    frozen_clock.advance(minutes=16)
    _fail("syn-nurse", origin, frozen_clock, times=4)
    assert services.authenticate_credentials(
        "syn-nurse", password, at=frozen_clock.now(), origin=origin
    )


def test_a_paused_counter_is_forgotten_after_a_quiet_day(
    make_user: MakeUser, password: str, frozen_clock: Clock
) -> None:
    make_user("nurse")
    origin = SignInOrigin(HOME)
    _fail("syn-nurse", origin, frozen_clock, times=5)
    frozen_clock.advance(hours=25)
    _fail("syn-nurse", origin, frozen_clock, times=4)  # a fresh budget, not one guess a pause
    assert services.authenticate_credentials(
        "syn-nurse", password, at=frozen_clock.now(), origin=origin
    )


def test_a_correct_sign_in_does_not_reset_the_account_or_address_counters(
    make_user: MakeUser, password: str, frozen_clock: Clock
) -> None:
    make_user("nurse")
    for number in range(9):
        _fail("syn-nurse", SignInOrigin(f"203.0.113.{number + 10}"), frozen_clock)
    services.authenticate_credentials(
        "syn-nurse", password, at=frozen_clock.now(), origin=SignInOrigin("192.0.2.1")
    )
    _fail("syn-nurse", SignInOrigin("203.0.113.99"), frozen_clock)  # the tenth closes it
    with pytest.raises(ClinicError):
        services.authenticate_credentials(
            "syn-nurse", password, at=frozen_clock.now(), origin=SignInOrigin("192.0.2.2")
        )


def test_the_console_unlock_and_password_resets_clear_the_accounts_counters(
    make_user: MakeUser, password: str, frozen_clock: Clock
) -> None:
    make_user("nurse")
    origin = SignInOrigin(ATTACKER)
    _fail("syn-nurse", origin, frozen_clock, times=5)
    call_command("unlock_account", "syn-nurse", reason="paused by guessing")
    assert services.authenticate_credentials(
        "syn-nurse", password, at=frozen_clock.now(), origin=origin
    )
    _fail("syn-nurse", origin, frozen_clock, times=5)
    _user, temporary = services.console_reset_password(
        "syn-nurse", reason="identified in person", at=frozen_clock.now()
    )
    assert services.authenticate_credentials(
        "syn-nurse", temporary, at=frozen_clock.now(), origin=origin
    )


# --- the audit throttle -----------------------------------------------------------------------


def test_repeated_failures_write_a_few_events_with_address_and_request_id(
    make_user: MakeUser, frozen_clock: Clock
) -> None:
    nurse = make_user("nurse")
    origin = SignInOrigin(ATTACKER, request_id="SYN-request-0001")
    _fail("syn-nurse", origin, frozen_clock, times=12)
    assert _actions() == Counter({"signin.failed": 1, "signin.throttled": 1})
    failed = IdentityEvent.objects.get(action="signin.failed")
    assert failed.target_user == nurse and failed.request_id == "SYN-request-0001"
    assert failed.detail["address"] == ATTACKER and failed.detail["source"] == "address"
    paused = IdentityEvent.objects.get(action="signin.throttled")
    assert paused.detail["counter"] == "pair" and paused.detail["failures"] == 5
    # The three later failures and seven paused attempts are summarised when the counter goes.
    services.console_unlock("syn-nurse", reason="paused by guessing", at=frozen_clock.now())
    summary = IdentityEvent.objects.get(action="signin.failed_summary")
    assert summary.detail["not_recorded_singly"] == 10 and summary.detail["failures"] == 5
    assert summary.target_user == nurse and summary.detail["address"] == ATTACKER


def test_an_expired_counter_is_summarised_before_it_is_deleted(
    make_user: MakeUser, frozen_clock: Clock
) -> None:
    make_user("nurse")
    origin = SignInOrigin(ATTACKER)
    _fail("syn-nurse", origin, frozen_clock, times=3)
    frozen_clock.advance(hours=1)
    _fail("syn-nurse", origin, frozen_clock)
    assert _actions() == Counter({"signin.failed": 2, "signin.failed_summary": 1})
    summary = IdentityEvent.objects.get(action="signin.failed_summary")
    assert summary.detail["not_recorded_singly"] == 2 and summary.detail["counter"] == "pair"
    assert SignInThrottle.objects.filter(kind="pair").get().failures == 1


def test_a_failed_sign_in_through_the_page_records_the_client_address(
    make_user: MakeUser, password: str
) -> None:
    nurse = make_user("nurse")
    _post(_at(ATTACKER), nurse.username, WRONG)
    failed = IdentityEvent.objects.get(action="signin.failed")
    assert failed.detail["address"] == ATTACKER and failed.detail["known"] is True
    response = _at(HOME).post("/login/", {"username": nurse.username, "password": password})
    cookie = response.cookies[throttle.DEVICE_COOKIE]
    # The whole site since gate GI-02 (the password change completes a sign-in outside /login/).
    assert cookie["httponly"] and cookie["path"] == "/" and cookie["samesite"] == "Lax"
    assert nurse.username not in cookie.value and nurse.username_key not in cookie.value
    ok = IdentityEvent.objects.get(action="signin.password_ok")
    assert ok.detail["address"] == HOME


# --- where the address and request id come from -----------------------------------------------


def test_the_client_address_comes_from_the_proxy_header_only_behind_the_proxy(
    settings: Any,
) -> None:
    factory = RequestFactory()
    request = factory.post(
        "/login/", REMOTE_ADDR="127.0.0.1", HTTP_X_FORWARDED_FOR="192.0.2.1, 203.0.113.9"
    )
    assert throttle.client_address(request) == "127.0.0.1"  # a client cannot choose its address
    settings.CLINIC_CLIENT_ADDRESS_FROM_PROXY = True
    assert throttle.client_address(request) == "203.0.113.9"  # the value the proxy wrote
    cases = {
        "2001:db8:1:2:3:4:5:6": "2001:db8:1:2::/64",  # one IPv6 connection holds a /64
        "::ffff:192.0.2.1": "192.0.2.1",
        "not an address": "-",
        "": "-",
    }
    for header, expected in cases.items():
        request = factory.post("/login/", HTTP_X_FORWARDED_FOR=header)
        assert throttle.client_address(request) == expected, header


def test_the_request_id_is_taken_when_the_request_log_middleware_set_one() -> None:
    request = RequestFactory().post("/login/")
    assert throttle.origin_for(request).request_id == ""
    request.request_id = "0123456789abcdef"  # type: ignore[attr-defined]
    assert throttle.origin_for(request).request_id == "0123456789abcdef"
    request.request_id = "bad id\nwith a newline"  # type: ignore[attr-defined]
    assert throttle.origin_for(request).request_id == ""


def test_the_pause_lasts_the_lockout_setting(
    make_user: MakeUser, frozen_clock: Clock, settings: Any
) -> None:
    settings.CLINIC_LOCKOUT_MINUTES = 30
    make_user("nurse")
    origin = SignInOrigin(ATTACKER)
    _fail("syn-nurse", origin, frozen_clock, times=5)
    row = SignInThrottle.objects.get(kind="pair")
    assert row.blocked_until == frozen_clock.now() + timedelta(minutes=30)


def test_a_window_that_rolls_over_is_summarised_even_if_pruning_missed_it(
    make_user: MakeUser, frozen_clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review P3-10: the summary is written when a counter starts a new window, not only when
    the row is pruned."""
    make_user("nurse")
    monkeypatch.setattr(throttle, "prune", lambda at: 0)
    origin = SignInOrigin(ATTACKER)
    _fail("syn-nurse", origin, frozen_clock, times=3)
    frozen_clock.advance(minutes=16)
    _fail("syn-nurse", origin, frozen_clock)
    summary = IdentityEvent.objects.get(action="signin.failed_summary", detail__counter="pair")
    assert summary.detail["not_recorded_singly"] == 2 and summary.detail["failures"] == 3
    pair = SignInThrottle.objects.get(kind="pair")
    assert pair.failures == 1 and pair.unreported == 0


# --- identity follow-up gate, round 1 ---------------------------------------------------------


def _person_from_a_new_browser(username: str, password: str) -> int:
    """The real person signing in from a browser that is not a known device (no cookie)."""
    return _post(_at(HOME), username, password)


def test_one_source_cannot_keep_the_account_closed_after_spending_itself(
    make_user: MakeUser, password: str, frozen_clock: Clock
) -> None:
    """GI-01: close the account with 4 + 4 + 2 failures from three sources, then one failure
    from the first source every 16 minutes for two hours. The first source spends itself on
    its one renewed pause; from the second cycle on the person signs in from a new browser."""
    nurse = make_user("nurse")
    first, second, third = (SignInOrigin(f"203.0.113.{n}") for n in (31, 32, 33))
    _fail("syn-nurse", first, frozen_clock, times=4)
    _fail("syn-nurse", second, frozen_clock, times=4)
    _fail("syn-nurse", third, frozen_clock, times=2)  # the tenth closes the account
    assert _person_from_a_new_browser(nurse.username, password) == 200
    for cycle in range(1, 9):  # 8 x 16 minutes: just over two hours
        frozen_clock.advance(minutes=16)
        _fail("syn-nurse", first, frozen_clock)
        outcome = _person_from_a_new_browser(nurse.username, password)
        assert outcome == (200 if cycle == 1 else 302), cycle
    assert (
        IdentityEvent.objects.filter(
            action="signin.throttled", detail__counter="account", target_user=nurse
        ).count()
        == 2
    )  # the close and the first source's one renewed pause


def test_each_source_buys_at_most_one_renewed_pause_of_the_account(
    make_user: MakeUser, password: str, frozen_clock: Clock
) -> None:
    """GI-01: ten sources that closed the account with one failure each, then each fail once
    every 16 minutes, hold it closed for at most one pause per source, not for good."""
    nurse = make_user("nurse")
    pool = [SignInOrigin(f"203.0.113.{n + 40}") for n in range(10)]
    for origin in pool:
        _fail("syn-nurse", origin, frozen_clock)
    refused = 0
    for _cycle in range(14):
        frozen_clock.advance(minutes=16)
        for origin in pool:
            _fail("syn-nurse", origin, frozen_clock)
        if _person_from_a_new_browser(nurse.username, password) == 200:
            refused += 1
    assert refused <= len(pool) - 1  # the tenth source spent itself on the close
    assert _person_from_a_new_browser(nurse.username, password) == 302


def test_a_spent_source_is_paused_for_the_spent_time_then_let_in(
    make_user: MakeUser, password: str, frozen_clock: Clock
) -> None:
    """Gate re-review N1: spending pauses a source for CLINIC_SIGNIN_SPENT_MINUTES, never
    longer, so neither an outsider nor the person's own typo keeps that address out for a day."""
    nurse = make_user("nurse")
    _fail("syn-nurse", SignInOrigin("203.0.113.51"), frozen_clock, times=5)
    _fail("syn-nurse", SignInOrigin("203.0.113.52"), frozen_clock, times=5)  # closes it
    frozen_clock.advance(minutes=16)
    home = SignInOrigin(HOME)
    _fail("syn-nurse", home, frozen_clock)  # the person's typo on a new browser: spent
    assert IdentityEvent.objects.filter(action="signin.throttled", detail__spent=True).exists()
    frozen_clock.advance(minutes=16)  # the account's own pause has ended
    assert throttle.refusal("syn-nurse", nurse, home, frozen_clock.now()) == "pair"
    assert (
        throttle.refusal("syn-nurse", nurse, SignInOrigin("192.0.2.9"), frozen_clock.now()) is None
    )
    assert throttle.refusal("syn-nurse", nurse, home, frozen_clock.now() + timedelta(minutes=27))
    frozen_clock.advance(minutes=45)  # 61 minutes after the typo
    assert services.authenticate_credentials(
        "syn-nurse", password, at=frozen_clock.now(), origin=home
    )


def test_the_spent_pause_is_the_setting(
    make_user: MakeUser, frozen_clock: Clock, settings: Any
) -> None:
    settings.CLINIC_SIGNIN_SPENT_MINUTES = 90
    make_user("nurse")
    for number in range(10):
        _fail("syn-nurse", SignInOrigin(f"203.0.113.{number + 60}"), frozen_clock)
    spent = SignInThrottle.objects.get(key__endswith="|a:203.0.113.69")
    assert spent.struck and spent.blocked_until == frozen_clock.now() + timedelta(minutes=90)


def _send_only_cookies_for(client: Client, path: str) -> None:
    """Drop the cookies a browser would not send to ``path`` (the test client sends every
    cookie whatever its path, which is how GI-02 stayed hidden)."""
    for name in list(client.cookies):
        cookie_path = client.cookies[name]["path"] or "/"
        if not path.startswith(cookie_path):
            del client.cookies[name]


def _device_of(response: Any) -> tuple[str, tuple[str, ...]]:
    request = RequestFactory().get("/")
    request.COOKIES[throttle.DEVICE_COOKIE] = response.cookies[throttle.DEVICE_COOKIE].value
    return throttle._read_device(request)


def test_a_password_change_keeps_the_shared_browsers_device_and_its_other_accounts(
    make_user: MakeUser, password: str
) -> None:
    """GI-02: the password change re-remembers the browser it was made on, so it must receive
    the device cookie the browser holds, and keep that device's id and its other accounts."""
    nurse, porter = make_user("nurse"), make_user("porter")
    desk = _at(HOME)
    first = desk.post("/login/", {"username": nurse.username, "password": password})
    device, tags = _device_of(first)
    desk.post("/logout/")
    desk.post("/login/", {"username": porter.username, "password": password})
    porter.refresh_from_db()
    _send_only_cookies_for(desk, "/password/change/")
    assert throttle.DEVICE_COOKIE in desk.cookies
    new = "SYN-a-new-long-passphrase-1"
    changed = desk.post(
        "/password/change/", {"old_password": password, "new_password": new, "confirm": new}
    )
    assert changed.status_code == 302
    kept_device, kept_tags = _device_of(changed)
    assert kept_device == device  # the same front-desk device, not a new one
    assert tags[0] in kept_tags  # nurse is still a known account of this browser
    old_porter = throttle.device_tag(porter)  # before the change
    porter.refresh_from_db()
    assert throttle.device_tag(porter) in kept_tags  # porter, under the new generation
    assert old_porter not in kept_tags  # the dead tag does not take a slot (re-review N4)


def test_the_console_clears_a_paused_address(
    make_user: MakeUser, password: str, frozen_clock: Clock
) -> None:
    """GI-04: an address pause re-pauses at every failure until a quiet day; the console
    clears it, and only it."""
    make_user("porter")
    shared = SignInOrigin("198.51.100.9")
    for number in range(20):
        _fail(f"syn-guess{number}", shared, frozen_clock)
    assert throttle.refusal("syn-porter", None, shared, frozen_clock.now()) == "address"
    out = StringIO()
    call_command("unlock_address", "198.51.100.9", reason="patient on the Wi-Fi", stdout=out)
    assert "198.51.100.9" in out.getvalue()
    assert services.authenticate_credentials(
        "syn-porter", password, at=frozen_clock.now(), origin=shared
    )
    event = IdentityEvent.objects.get(action="signin.unlock_address")
    assert event.detail["address"] == "198.51.100.9" and event.detail["counters_cleared"] == 1
    with pytest.raises(ClinicError):
        services.console_unlock_address("not an address", reason="x")
    with pytest.raises(ClinicError):
        services.console_unlock_address("198.51.100.9", reason=" ")
    # Nothing held: refused, so a mistyped address is noticed (re-review N3).
    with pytest.raises(ClinicError) as nothing:
        services.console_unlock_address("198.51.100.9", reason="x")
    assert "No sign-in pause" in nothing.value.message
    # An IPv6 address is cleared as the /64 it is counted under; "-" is the unreadable bucket.
    for raw, counted in (("2001:db8:1:2::99", "2001:db8:1:2::/64"), ("-", "-")):
        for number in range(20):
            _fail(f"syn-guess{number}", SignInOrigin(counted), frozen_clock)
        assert services.console_unlock_address(raw, reason="x") == counted


def test_a_forgotten_counter_that_pruning_missed_starts_afresh(
    make_user: MakeUser, password: str, frozen_clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A struck counter past its quiet day is not struck any more, pruned or not (GI-01 relies
    on the 24-hour memory being exact)."""
    make_user("nurse")
    monkeypatch.setattr(throttle, "prune", lambda at: 0)
    origin = SignInOrigin(ATTACKER)
    _fail("syn-nurse", origin, frozen_clock, times=5)
    frozen_clock.advance(hours=25)
    _fail("syn-nurse", origin, frozen_clock, times=4)  # a fresh budget, not one guess a pause
    assert services.authenticate_credentials(
        "syn-nurse", password, at=frozen_clock.now(), origin=origin
    )


def test_a_confirmed_mfa_replacement_remembers_the_browser_it_was_made_on(
    make_user: MakeUser, password: str, frozen_clock: Clock
) -> None:
    """Gate re-review N5: like the password change, the replacement re-remembers its browser."""
    nurse = make_user("nurse")
    enrol(nurse, frozen_clock.now())
    client = sign_in_client(nurse, password, frozen_clock)
    client.post("/mfa/setup/", {"action": "start"})
    nurse.refresh_from_db()
    frozen_clock.advance(seconds=31)
    code = totp.code_for(nurse.mfa_pending_secret, totp.step_at(frozen_clock.now()))
    confirmed = client.post("/mfa/setup/", {"action": "confirm", "code": code})
    assert confirmed.status_code == 200
    nurse.refresh_from_db()
    _device, tags = _device_of(confirmed)
    assert throttle.device_tag(nurse) in tags


def test_ten_spent_failures_in_one_window_close_the_account_again(
    make_user: MakeUser, password: str, frozen_clock: Clock
) -> None:
    """Re-review 2: the window count is what a fixed pool relies on; each spent source counts
    once per spent pause, so 10 of them in one window close the account again."""
    nurse = make_user("nurse")
    pool = [SignInOrigin(f"203.0.113.{n + 100}") for n in range(10)]
    for origin in pool[:2]:
        _fail("syn-nurse", origin, frozen_clock, times=5)  # closed; both sources spent
    for origin in pool[2:]:  # each fresh source pauses the account once and is spent
        frozen_clock.advance(minutes=16)
        _fail("syn-nurse", origin, frozen_clock)
    frozen_clock.advance(minutes=61)  # every spent pause has ended
    for origin in pool[:9]:
        _fail("syn-nurse", origin, frozen_clock)  # spent sources: counted, no pause yet
    assert _person_from_a_new_browser(nurse.username, password) == 302
    _fail("syn-nurse", pool[9], frozen_clock)  # the tenth counted failure in this window
    assert _person_from_a_new_browser(nurse.username, password) == 200


def test_a_raced_failure_counts_once_in_the_account_window(
    make_user: MakeUser, frozen_clock: Clock
) -> None:
    """Re-review 2, P2: two requests from one source that both passed the unlocked pause check
    put one failure, not two, into the account counter."""
    make_user("nurse")
    for number in range(2):
        _fail("syn-nurse", SignInOrigin(f"203.0.113.{number + 120}"), frozen_clock, times=5)
    frozen_clock.advance(minutes=61)
    spent = SignInOrigin("203.0.113.120")
    user = User.objects.get(username_key="syn-nurse")
    throttle.record_failure("syn-nurse", spent, frozen_clock.now(), target=user)
    throttle.record_failure("syn-nurse", spent, frozen_clock.now(), target=user)  # the racer
    account = SignInThrottle.objects.get(kind="account")
    assert account.failures == 1
    pair = SignInThrottle.objects.get(key__endswith="|a:203.0.113.120")
    assert pair.failures == 7 and pair.blocked_until == frozen_clock.now() + timedelta(minutes=60)


def test_the_settings_keep_the_window_within_the_pause_within_the_spent_pause() -> None:
    from clinic.settings import base

    window, lockout = base.CLINIC_SIGNIN_WINDOW_MINUTES, base.CLINIC_LOCKOUT_MINUTES
    assert window <= lockout <= base.CLINIC_SIGNIN_SPENT_MINUTES
