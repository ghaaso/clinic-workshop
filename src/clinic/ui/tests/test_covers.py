"""Your cover (S01 remainder G01-23): a lender without ``user.manage`` can see and end their cover.

Before this screen, the only list of covers was the person's access page, which needs
``user.manage``. The list shows only the signed-in person's own covers (lent and received) and
reads, never changes, anything.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import timedelta

import pytest
from django.test import Client

from clinic.identity import services as identity
from clinic.identity.models import Delegation, User
from clinic.identity.permissions import Authority
from clinic.identity.testing import Clock, sign_in_client
from clinic.ui.screens import BY_KEY
from clinic.ui.tests.test_screens import check_page
from clinic.ui.views import SOON, cover_status

pytestmark = pytest.mark.django_db


@pytest.fixture
def world(frozen_clock: Clock, password: str) -> dict[str, object]:
    """A lender holding one ordinary capability (no user.manage), a borrower, and a bystander."""
    lender, _ = identity.console_bootstrap(
        "syn-lender", "SYN Lender", ["count.capture"], reason="synthetic", at=frozen_clock.now()
    )
    lender.set_password(password)
    lender.must_change_password = False
    lender.save()
    borrower = User.objects.create_user("syn-borrower", "SYN Borrower", password)
    bystander = User.objects.create_user("syn-bystander", "SYN Bystander", password)
    now = frozen_clock.now()
    cover = identity.create_delegation(
        Authority(lender, mfa_verified=False, at=now),
        delegator=lender,
        delegate=borrower,
        capability="count.capture",
        starts_at=now - timedelta(hours=1),
        ends_at=now + timedelta(days=2),
        reason="synthetic holiday cover",
    )
    return {
        "lender": lender, "borrower": borrower, "bystander": bystander, "cover": cover,
        "password": password, "clock": frozen_clock,
    }  # fmt: skip


def _client(user: User, world: dict[str, object]) -> Client:
    return sign_in_client(user, str(world["password"]), world["clock"])  # type: ignore[arg-type]


def test_a_signed_out_caller_is_sent_to_sign_in() -> None:
    response = Client().get("/covers/")
    assert response.status_code == 302 and response["Location"].startswith("/login/?next=")


def test_a_lender_without_user_manage_sees_their_cover_and_can_end_it(
    world: dict[str, object],
) -> None:
    lender: User = world["lender"]  # type: ignore[assignment]
    cover: Delegation = world["cover"]  # type: ignore[assignment]
    client = _client(lender, world)
    assert client.get("/people/").status_code == 403, "the lender cannot manage people"
    response = client.get("/covers/")
    assert response.status_code == 200
    html = response.content.decode()
    check_page(html, BY_KEY["covers"].regions)
    assert "You lent this" in html and "SYN Borrower" in html
    assert "count.capture" in html and "In force" in html
    assert f'href="/people/covers/{cover.pk}/revoke/"' in html
    assert "ends" in html and "Warning:" in html, "cover ending within three days is flagged"
    assert client.get(f"/people/covers/{cover.pk}/revoke/").status_code == 200
    assert 'href="/covers/"' in html and 'aria-current="page"' in html


def test_the_borrower_sees_cover_lent_to_them_but_cannot_end_it(world: dict[str, object]) -> None:
    html = _client(world["borrower"], world).get("/covers/").content.decode()  # type: ignore[arg-type]
    assert "Lent to you" in html and "SYN Lender" in html and "You lent this" not in html
    assert "End this cover now" not in html


def test_a_third_person_sees_none_of_it(world: dict[str, object]) -> None:
    html = _client(world["bystander"], world).get("/covers/").content.decode()  # type: ignore[arg-type]
    assert "SYN Lender" not in html and "SYN Borrower" not in html
    assert "No cover lent by you or to you in this window." in html
    check_page(html, BY_KEY["covers"].regions)


def test_the_page_changes_nothing_and_answers_get_only(world: dict[str, object]) -> None:
    client = _client(world["lender"], world)  # type: ignore[arg-type]
    before = Delegation.objects.count()
    assert client.post("/covers/").status_code == 405
    assert Delegation.objects.count() == before


def test_ended_cover_stays_visible_for_ninety_days_as_text(world: dict[str, object]) -> None:
    cover: Delegation = world["cover"]  # type: ignore[assignment]
    clock: Clock = world["clock"]  # type: ignore[assignment]
    lender: User = world["lender"]  # type: ignore[assignment]
    client = _client(lender, world)
    identity.revoke_delegation(Authority(lender, mfa_verified=False, at=clock.now()), cover)
    html = client.get("/covers/").content.decode()
    assert "Ended early" in html and "End this cover now" not in html
    now = clock.now()
    for label, ended_days_ago in (("SYN Recent", 10), ("SYN Old", 100)):
        other = User.objects.create_user(f"syn-{label[4:].lower()}", label, "SYN-unused-1234567")
        Delegation.objects.create(
            delegator=lender, delegate=other, capability_id="count.capture",
            starts_at=now - timedelta(days=ended_days_ago + 5),
            ends_at=now - timedelta(days=ended_days_ago), created_by=lender, reason="synthetic",
        )  # fmt: skip
    html = client.get("/covers/").content.decode()
    assert "SYN Recent" in html and "Ended" in html
    assert "SYN Old" not in html, "cover that ended more than 90 days ago is not listed"


def test_status_wording(frozen_clock: Clock) -> None:
    now = frozen_clock.now()

    def cover(**fields: object) -> Delegation:
        base: dict[str, object] = {
            "capability_id": "count.capture", "starts_at": now - timedelta(days=1),
            "ends_at": now + timedelta(days=5),
        }  # fmt: skip
        return Delegation(**{**base, **fields})

    assert cover_status(cover(), now) == "In force"
    assert cover_status(cover(starts_at=now + timedelta(hours=1)), now) == "Not started"
    assert cover_status(cover(ends_at=now - timedelta(minutes=1)), now) == "Ended"
    assert cover_status(cover(revoked_at=now), now) == "Ended early"
    assert cover_status(cover(capability_id="stock.adjust"), now) == "Waiting for confirmation"
    assert cover_status(cover(capability_id="stock.adjust", reviewed_at=now), now) == "In force"
    assert SOON == timedelta(days=3)


def test_every_signed_in_person_has_the_link(
    world: dict[str, object], make_user: Callable[..., User], password: str
) -> None:
    html = _client(world["bystander"], world).get("/covers/").content.decode()  # type: ignore[arg-type]
    assert 'nav aria-label="Main"' in html and 'href="/covers/"' in html


def test_a_cover_whose_lender_lost_the_capability_does_not_read_in_force(
    world: dict[str, object],
) -> None:
    """Cover ends the moment the lender stops holding the capability: the row says so."""
    from clinic.identity.models import CapabilityGrant

    clock: Clock = world["clock"]  # type: ignore[assignment]
    lender: User = world["lender"]  # type: ignore[assignment]
    CapabilityGrant.objects.filter(user=lender, capability_id="count.capture").update(
        revoked_at=clock.now(), revoked_by=lender
    )
    html = _client(world["borrower"], world).get("/covers/").content.decode()  # type: ignore[arg-type]
    assert "Lender no longer holds this" in html and "In force" not in html.split("<tbody>")[1]
    assert cover_status(world["cover"], clock.now(), lender_holds=False) == (  # type: ignore[arg-type]
        "Lender no longer holds this"
    )


def test_cover_the_lender_holds_only_through_cover_gives_nothing_and_says_so(
    world: dict[str, object],
) -> None:
    """Gate finding U5: a lender who has the capability only as someone else's cover cannot lend
    it on (the identity app counts only direct holdings), so the row must not read In force."""
    clock: Clock = world["clock"]  # type: ignore[assignment]
    borrower: User = world["borrower"]  # type: ignore[assignment]
    middle = borrower  # holds count.capture through the lender's cover (the fixture's cover)
    third = User.objects.create_user("syn-third", "SYN Third", str(world["password"]))
    now = clock.now()
    Delegation.objects.create(
        delegator=middle, delegate=third, capability_id="count.capture",
        starts_at=now - timedelta(hours=1), ends_at=now + timedelta(days=1),
        created_by=middle, reason="synthetic chain",
    )  # fmt: skip
    from clinic.identity.permissions import effective_capabilities

    assert "count.capture" in effective_capabilities(middle, mfa_verified=True, at=now)
    assert "count.capture" not in effective_capabilities(third, mfa_verified=True, at=now)
    html = _client(third, world).get("/covers/").content.decode()
    assert "Lender no longer holds this" in html
    assert "In force" not in html.split("<tbody>")[1]
