"""The staging probe's other identity findings: password hashing and session facts (F-S01-3),
where sign-in lands (F-S01-4) and a grant that was still pending at a past moment (G03-16)."""

from __future__ import annotations

from collections.abc import Callable
from datetime import timedelta
from typing import Any

import pytest
from django.contrib.auth.hashers import make_password
from django.test import Client

from clinic.identity import services
from clinic.identity.capabilities import BUNDLES, CAPABILITIES
from clinic.identity.models import User
from clinic.identity.permissions import Authority
from clinic.identity.testing import Clock, caps, enrol, sign_in_client
from clinic.settings import base
from clinic.shared.errors import ClinicError

pytestmark = pytest.mark.django_db
MakeUser = Callable[..., User]
AuthorityFor = Callable[..., Authority]
SCRYPT = "django.contrib.auth.hashers.ScryptPasswordHasher"
PBKDF2 = "django.contrib.auth.hashers.PBKDF2PasswordHasher"


# --- F-S01-3: hashing and session facts -------------------------------------------------------


def test_the_settings_hash_with_scrypt_and_still_read_pbkdf2() -> None:
    # The test settings use a fast hasher; these are the settings every other environment uses.
    assert base.PASSWORD_HASHERS == [SCRYPT, PBKDF2]


def test_an_existing_pbkdf2_hash_is_rewritten_as_scrypt_at_the_next_correct_sign_in(
    make_user: MakeUser, password: str, frozen_clock: Clock, settings: Any
) -> None:
    settings.PASSWORD_HASHERS = [SCRYPT, PBKDF2]
    person = make_user("nurse")
    User.objects.filter(pk=person.pk).update(
        password=make_password(password, hasher="pbkdf2_sha256")
    )
    with pytest.raises(ClinicError):  # a wrong password changes nothing
        services.authenticate_credentials("syn-nurse", "SYN-wrong", at=frozen_clock.now())
    person.refresh_from_db()
    assert person.password.startswith("pbkdf2_sha256$")
    services.authenticate_credentials("syn-nurse", password, at=frozen_clock.now())
    person.refresh_from_db()
    assert person.password.startswith("scrypt$")
    assert services.authenticate_credentials("syn-nurse", password, at=frozen_clock.now())


def test_the_idle_limit_is_one_setting_and_the_csrf_cookie_is_not_script_readable() -> None:
    assert base.SESSION_COOKIE_AGE == 60 * 60  # unchanged until the plan documents agree
    assert base.CSRF_COOKIE_HTTPONLY is True
    response = Client().get("/login/")
    assert response.cookies["csrftoken"]["httponly"]


# --- F-S01-4: where sign-in lands -------------------------------------------------------------


@pytest.fixture
def person(frozen_clock: Clock, password: str) -> Callable[[str, list[str]], Client]:
    """A signed-in client for a person holding exactly these capabilities (reviewed through
    the console path, MFA passed), as the UI tests build them."""

    def make(username: str, capabilities: list[str]) -> Client:
        user, _ = services.console_bootstrap(
            username, username.upper(), capabilities, reason="synthetic", at=frozen_clock.now()
        )
        user.set_password(password)
        user.must_change_password = False
        user.save()
        enrol(user, frozen_clock.now())
        return sign_in_client(user, password, frozen_clock)

    return make


@pytest.mark.parametrize("bundle", sorted(BUNDLES))
def test_each_suggested_bundle_lands_on_a_screen_it_can_open(
    bundle: str, person: Callable[[str, list[str]], Client]
) -> None:
    client = person(f"syn-{bundle.replace('_', '-')}", list(BUNDLES[bundle]))
    landing = client.get("/start/")
    assert landing.status_code == 302
    assert client.get(landing["Location"]).status_code == 200, landing["Location"]


@pytest.mark.parametrize(
    "capabilities",
    [["money.receive"], ["expense.post"], ["report.finance"], ["user.manage"], ["audit.read"]],
)
def test_a_cashier_or_finance_person_no_longer_lands_on_a_refusal(
    capabilities: list[str], person: Callable[[str, list[str]], Client]
) -> None:
    client = person(f"syn-{capabilities[0].replace('.', '-')}", capabilities)
    landing = client.get("/start/")
    assert landing.status_code == 302 and landing["Location"] != "/stock/"
    assert client.get(landing["Location"]).status_code == 200, landing["Location"]


@pytest.mark.parametrize("capability", sorted(CAPABILITIES))
def test_a_person_holding_any_single_capability_never_lands_on_a_refusal(
    capability: str, person: Callable[[str, list[str]], Client]
) -> None:
    client = person(f"syn-only-{capability.replace('.', '-')}", [capability])
    landing = client.get("/start/")
    if landing.status_code == 200:  # nothing opens: the neutral page
        assert b"does not include any page yet" in landing.content
        return
    assert landing.status_code == 302
    assert client.get(landing["Location"]).status_code == 200, landing["Location"]


def test_a_person_who_can_open_nothing_gets_a_neutral_page(
    make_user: MakeUser, password: str
) -> None:
    client = sign_in_client(make_user("nobody"), password)
    page = client.get("/start/")
    assert page.status_code == 200
    assert b"does not include any page yet" in page.content


def test_sign_in_and_the_site_root_go_to_the_landing_route(
    make_user: MakeUser, password: str
) -> None:
    nurse = make_user("nurse")
    client = Client()
    response = client.post("/login/", {"username": nurse.username, "password": password})
    assert response["Location"] == "/start/"
    assert client.get("/")["Location"] == "/start/"
    assert Client().get("/start/")["Location"].startswith("/login/?next=")


# --- G03-16: a grant pending review at a past moment ------------------------------------------


def test_a_grant_reviewed_later_was_not_held_while_it_was_pending(
    designated: User, make_user: MakeUser, authority_for: AuthorityFor, frozen_clock: Clock
) -> None:
    approver = make_user("approver")
    granted_at = frozen_clock.now()
    grant = services.grant_capability(
        authority_for(designated), grantee=approver, capability="purchase.approve", reason="x"
    )
    frozen_clock.advance(hours=2)
    other, _ = services.console_bootstrap(
        "syn-owner2", "SYN Owner2", ["user.manage", "grant.restricted"],
        reason="second authority", at=frozen_clock.now(),
    )  # fmt: skip
    services.review_grant(authority_for(other), grant, approve=True)
    assert "purchase.approve" not in caps(approver, granted_at + timedelta(hours=1))
    assert "purchase.approve" in caps(approver, frozen_clock.now())
    assert "purchase.approve" in caps(approver, frozen_clock.now() + timedelta(minutes=1))


def test_cover_reviewed_later_was_not_held_while_it_was_pending(
    designated: User, second_admin: User, make_user: MakeUser,
    authority_for: AuthorityFor, frozen_clock: Clock,
) -> None:  # fmt: skip
    lender, borrower = make_user("lender"), make_user("borrower")
    grant = services.grant_capability(
        authority_for(designated), grantee=lender, capability="stock.adjust", reason="x"
    )
    services.review_grant(authority_for(second_admin), grant, approve=True)
    created_at = frozen_clock.now()
    cover = services.create_delegation(
        authority_for(lender),
        delegator=lender,
        delegate=borrower,
        capability="stock.adjust",
        starts_at=created_at,
        ends_at=created_at + timedelta(days=2),
        reason="leave",
    )
    frozen_clock.advance(hours=3)
    services.review_delegation(authority_for(designated), cover)
    assert "stock.adjust" not in caps(borrower, created_at + timedelta(hours=1))
    assert "stock.adjust" in caps(borrower, frozen_clock.now())


def test_the_access_listing_shows_a_grant_reviewed_later_as_pending_at_that_moment(
    designated: User, make_user: MakeUser, authority_for: AuthorityFor, frozen_clock: Clock
) -> None:
    """GI-08: the listing agrees with the permission rule for a moment before the review."""
    approver = make_user("approver")
    granted_at = frozen_clock.now()
    grant = services.grant_capability(
        authority_for(designated), grantee=approver, capability="purchase.approve", reason="x"
    )
    frozen_clock.advance(hours=2)
    other, _ = services.console_bootstrap(
        "syn-owner2", "SYN Owner2", ["user.manage", "grant.restricted"],
        reason="second authority", at=frozen_clock.now(),
    )  # fmt: skip
    services.review_grant(authority_for(other), grant, approve=True)
    earlier = services.explain_access(approver, at=granted_at + timedelta(hours=1))
    now = services.explain_access(approver, at=frozen_clock.now())
    assert [row["state"] for row in earlier] == ["awaiting review"]
    assert [row["state"] for row in now] == ["effective"]
