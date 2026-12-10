"""Sign-in, MFA, session revocation and direct-URL denial through the real HTTP stack (T12, T20)."""

from collections.abc import Callable
from datetime import timedelta

import pytest
from django.test import Client

from clinic.identity import services, totp
from clinic.identity.models import IdentityEvent, User
from clinic.identity.permissions import Authority
from clinic.identity.testing import Clock, enrol

pytestmark = pytest.mark.django_db

MakeUser = Callable[..., User]
AuthorityFor = Callable[..., Authority]


def _code(user: User, clock: Clock) -> str:
    user.refresh_from_db()
    return totp.code_for(user.mfa_secret, totp.step_at(clock.now()))


def sign_in(client: Client, user: User, password: str, clock: Clock | None = None) -> None:
    response = client.post("/login/", {"username": user.username, "password": password})
    assert response.status_code == 302, response.content
    if user.mfa_enrolled and clock is not None:
        client.post("/login/mfa/", {"code": _code(user, clock)})


@pytest.fixture
def owner(designated: User, password: str, frozen_clock: Clock) -> User:
    designated.set_password(password)
    designated.must_change_password = False
    designated.save()
    enrol(designated, frozen_clock.now())
    frozen_clock.advance(seconds=31)
    return designated


def test_anonymous_requests_are_sent_to_sign_in_or_get_401_for_json() -> None:
    client = Client()
    for path in ("/people/", "/people/new/", "/stock/"):
        response = client.get(path)
        assert response.status_code in {302, 404}
    response = client.get("/people/", HTTP_ACCEPT="application/json")
    assert response.status_code == 401
    body = response.json()
    assert body["code"] == "AUTH_EXPIRED" and body["request_id"]
    assert set(body) >= {"code", "message", "field_errors", "retryable", "request_id"}


def test_an_anonymous_page_request_redirects_to_sign_in_with_a_return_path() -> None:
    response = Client().get("/people/")
    assert response.status_code == 302
    assert response["Location"].startswith("/login/?next=")


def test_a_signed_in_person_without_the_capability_is_denied_and_it_is_recorded(
    make_user: MakeUser, password: str
) -> None:
    nurse = make_user("nurse")
    client = Client()
    sign_in(client, nurse, password)
    for path in ("/people/", "/people/new/", f"/people/{nurse.pk}/access/"):
        response = client.get(path)
        assert response.status_code == 403
        assert b"cannot perform or view" in response.content
        assert b"SYN Nurse" not in response.content.replace(b"syn-nurse", b"")  # no data leaks
    assert IdentityEvent.objects.filter(action="access.denied", actor=nurse).count() == 3


def test_the_denial_carries_the_error_envelope_for_json_callers(
    make_user: MakeUser, password: str
) -> None:
    nurse = make_user("nurse")
    client = Client()
    sign_in(client, nurse, password)
    response = client.get("/people/", HTTP_ACCEPT="application/json")
    assert response.status_code == 403
    assert response.json()["code"] == "FORBIDDEN"


def test_posting_to_a_protected_route_without_the_capability_changes_nothing(
    make_user: MakeUser, password: str
) -> None:
    nurse = make_user("nurse")
    client = Client()
    sign_in(client, nurse, password)
    before = User.objects.count()
    response = client.post(
        "/people/new/", {"username": "syn-intruder", "full_name": "SYN Intruder"}
    )
    assert response.status_code == 403
    assert User.objects.count() == before


def test_a_privileged_holder_without_mfa_is_sent_to_set_it_up(
    designated: User, password: str
) -> None:
    designated.set_password(password)
    designated.must_change_password = False
    designated.save()
    client = Client()
    sign_in(client, designated, password)
    assert client.get("/people/")["Location"] == "/mfa/setup/"
    assert client.get("/mfa/setup/").status_code == 200


def test_sign_in_with_mfa_opens_privileged_pages_only_after_the_second_step(
    owner: User, password: str, frozen_clock: Clock
) -> None:
    client = Client()
    assert (
        client.post("/login/", {"username": owner.username, "password": password}).status_code
        == 302
    )
    assert client.get("/people/")["Location"] == "/login/mfa/"
    wrong = client.post("/login/mfa/", {"code": "000000"})
    assert wrong.status_code == 200 and b"did not work" in wrong.content
    assert client.get("/people/")["Location"] == "/login/mfa/"
    ok = client.post("/login/mfa/", {"code": _code(owner, frozen_clock)})
    assert ok.status_code == 302
    assert client.get("/people/").status_code == 200


def test_a_recovery_code_stands_in_for_the_authenticator(
    designated: User, password: str, frozen_clock: Clock
) -> None:
    designated.set_password(password)
    designated.must_change_password = False
    designated.save()
    codes = enrol(designated, frozen_clock.now())
    client = Client()
    client.post("/login/", {"username": designated.username, "password": password})
    assert client.get("/people/")["Location"] == "/login/mfa/"
    assert client.post("/login/recovery/", {"code": codes[0]}).status_code == 302
    assert client.get("/people/").status_code == 200
    # The code is spent: a second session cannot reuse it.
    other = Client()
    other.post("/login/", {"username": designated.username, "password": password})
    bad = other.post("/login/recovery/", {"code": codes[0]})
    assert bad.status_code == 200 and other.get("/people/").status_code == 302


def test_an_mfa_reset_ends_the_live_session(
    owner: User, second_admin: User, password: str, frozen_clock: Clock,
    authority_for: AuthorityFor,
) -> None:  # fmt: skip
    client = Client()
    sign_in(client, owner, password, frozen_clock)
    assert client.get("/people/").status_code == 200
    services.console_reset_mfa(owner.username, reason="lost authenticator", at=frozen_clock.now())
    response = client.get("/people/")
    assert response.status_code == 302 and response["Location"].startswith("/login/")


def test_deactivating_a_leaver_ends_their_session_immediately(
    designated: User, make_user: MakeUser, password: str, authority_for: AuthorityFor
) -> None:
    nurse = make_user("nurse")
    services.grant_capability(
        authority_for(designated), grantee=nurse, capability="catalogue.read", reason="counter"
    )
    client = Client()
    sign_in(client, nurse, password)
    assert client.get("/people/").status_code == 403  # signed in
    services.deactivate_user(authority_for(designated), nurse, reason="left")
    response = client.get("/people/")
    assert response.status_code == 302 and "/login/" in response["Location"]


def test_a_temporary_password_must_be_replaced_before_anything_else(
    designated: User, password: str, frozen_clock: Clock, authority_for: AuthorityFor
) -> None:
    person, temporary = services.create_user(
        authority_for(designated), username="syn-newhire", full_name="SYN New Hire"
    )
    client = Client()
    client.post("/login/", {"username": "syn-newhire", "password": temporary})
    assert client.get("/stock/")["Location"] == "/password/change/"
    done = client.post(
        "/password/change/",
        {
            "old_password": temporary,
            "new_password": "SYN-a-fresh-passphrase-42",
            "confirm": "SYN-a-fresh-passphrase-42",
        },
    )
    assert done.status_code == 302
    person.refresh_from_db()
    assert not person.must_change_password


def test_sign_out_is_post_only_and_ends_the_session(make_user: MakeUser, password: str) -> None:
    nurse = make_user("nurse")
    client = Client()
    sign_in(client, nurse, password)
    assert client.get("/logout/").status_code == 405
    assert client.post("/logout/").status_code == 302
    assert client.get("/people/").status_code == 302


def test_the_return_address_cannot_leave_the_site(make_user: MakeUser, password: str) -> None:
    nurse = make_user("nurse")
    response = Client().post(
        "/login/?next=https://evil.example/phish",
        {"username": nurse.username, "password": password},
    )
    # The default landing is the /start/ route (D01-26), which picks the first screen the person
    # can open; the point of this test, that next= cannot leave the site, is unchanged.
    assert response.status_code == 302 and response["Location"] == "/start/"


def test_a_failed_sign_in_says_nothing_about_which_part_was_wrong(
    make_user: MakeUser, password: str
) -> None:
    make_user("nurse")
    unknown = Client().post("/login/", {"username": "syn-nobody", "password": "x" * 14})
    wrong = Client().post("/login/", {"username": "syn-nurse", "password": "x" * 14})
    assert unknown.status_code == wrong.status_code == 200
    assert services.SIGN_IN_REFUSED.encode() in unknown.content
    assert services.SIGN_IN_REFUSED.encode() in wrong.content


def test_posts_without_the_csrf_token_are_rejected(make_user: MakeUser, password: str) -> None:
    make_user("nurse")
    strict = Client(enforce_csrf_checks=True)
    response = strict.post("/login/", {"username": "syn-nurse", "password": password})
    assert response.status_code == 403


def test_pages_are_never_cached(make_user: MakeUser, password: str) -> None:
    response = Client().get("/login/")
    assert response["Cache-Control"] == "no-store"
    assert response["X-Frame-Options"] == "DENY"


def test_the_idle_timeout_is_one_hour_and_sessions_are_server_side() -> None:
    from django.conf import settings

    assert settings.SESSION_COOKIE_AGE == 3600 and settings.SESSION_SAVE_EVERY_REQUEST
    assert settings.SESSION_ENGINE == "django.contrib.sessions.backends.db"
    assert settings.SESSION_COOKIE_HTTPONLY


def test_cover_shown_on_the_people_screen_ends_with_the_window(
    designated: User, password: str, frozen_clock: Clock, make_user: MakeUser,
    authority_for: AuthorityFor,
) -> None:  # fmt: skip
    lender, borrower = make_user("lender"), make_user("borrower")
    services.grant_capability(
        authority_for(designated), grantee=lender, capability="receipt.post", reason="receives"
    )
    cover = services.create_delegation(
        authority_for(lender),
        delegator=lender,
        delegate=borrower,
        capability="receipt.post",
        starts_at=frozen_clock.now(),
        ends_at=frozen_clock.now() + timedelta(days=2),
        reason="holiday",
    )
    rows = {row["capability"]: row["state"] for row in services.explain_access(borrower)}
    assert rows["receipt.post"] == "effective"
    frozen_clock.advance(days=3)
    rows = {row["capability"]: row["state"] for row in services.explain_access(borrower)}
    assert rows["receipt.post"] == "expired"
    assert cover.pk is not None


def test_starting_the_second_step_setup_opens_the_code_field_without_an_error(
    designated: User, password: str
) -> None:
    """P-11: the start action carries no code, and its form opened showing a required error."""
    designated.set_password(password)
    designated.must_change_password = False
    designated.save()
    client = Client()
    sign_in(client, designated, password)
    response = client.post("/mfa/setup/", {"action": "start"})
    html = response.content.decode()
    assert response.status_code == 200
    assert "errorlist" not in html and 'aria-invalid="true"' not in html


def test_the_forced_password_change_names_the_temporary_password_and_actions_name_their_effect(
    owner: User, designated: User, password: str, frozen_clock: Clock, make_user: MakeUser
) -> None:
    """P-13 and P-19: the first form's field is the temporary password the person was given;
    an ending or a reset is a danger button that names the effect, a confirmation is not."""
    temporary = make_user("temp-person")
    temporary.set_password(password)
    temporary.must_change_password = True
    temporary.save()
    first = Client()
    sign_in(first, temporary, password)
    assert (
        "Temporary password (the one you were given)"
        in first.get("/password/change/").content.decode()
    )

    client = Client()
    sign_in(client, owner, password, frozen_clock)
    base = f"/people/{temporary.pk}"
    for action, name in (
        ("reset-mfa", "Reset second step"),
        ("reset-password", "Issue new temporary password"),
        ("deactivate", "End access"),
    ):
        html = client.get(f"{base}/{action}/").content.decode()
        assert f'<button type="submit" class="danger">{name}</button>' in html, action
        assert ">Confirm</button>" not in html
