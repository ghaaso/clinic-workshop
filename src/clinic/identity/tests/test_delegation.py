"""Expiring delegation (cover): never exceeds the delegator, never chains, always ends (T20)."""

from collections.abc import Callable
from datetime import timedelta

import pytest
from django.db import IntegrityError, transaction

from clinic.identity import services
from clinic.identity.models import Delegation, User
from clinic.identity.permissions import Authority
from clinic.identity.testing import Clock, caps
from clinic.shared.errors import ClinicError

pytestmark = pytest.mark.django_db

MakeUser = Callable[..., User]
AuthorityFor = Callable[..., Authority]


@pytest.fixture
def lender(designated: User, make_user: MakeUser, authority_for: AuthorityFor) -> User:
    person = make_user("lender")
    services.grant_capability(
        authority_for(designated), grantee=person, capability="receipt.post", reason="receives"
    )
    return person


def _cover(authority: Authority, lender: User, borrower: User, clock: Clock, **overrides: object):  # type: ignore[no-untyped-def]
    values: dict[str, object] = {
        "delegator": lender,
        "delegate": borrower,
        "capability": "receipt.post",
        "starts_at": clock.now(),
        "ends_at": clock.now() + timedelta(days=2),
        "reason": "holiday cover",
    }
    values.update(overrides)
    return services.create_delegation(authority, **values)  # type: ignore[arg-type]


def test_cover_works_inside_its_window_and_then_ends_by_itself(
    lender: User, make_user: MakeUser, authority_for: AuthorityFor, frozen_clock: Clock
) -> None:
    borrower = make_user("borrower")
    _cover(authority_for(lender), lender, borrower, frozen_clock)
    assert "receipt.post" in caps(borrower, frozen_clock.now())
    assert "receipt.post" not in caps(borrower, frozen_clock.now() + timedelta(days=2, seconds=1))


def test_cover_ends_the_moment_the_lender_loses_the_capability(
    lender: User, designated: User, make_user: MakeUser, authority_for: AuthorityFor,
    frozen_clock: Clock,
) -> None:  # fmt: skip
    borrower = make_user("borrower")
    _cover(authority_for(lender), lender, borrower, frozen_clock)
    grant = lender.grants.get(capability_id="receipt.post")
    services.revoke_grant(authority_for(designated), grant, reason="role ended")
    assert "receipt.post" not in caps(borrower, frozen_clock.now())


def test_cover_cannot_exceed_what_the_lender_holds(
    lender: User, make_user: MakeUser, authority_for: AuthorityFor, frozen_clock: Clock
) -> None:
    borrower = make_user("borrower")
    with pytest.raises(ClinicError):
        _cover(authority_for(lender), lender, borrower, frozen_clock, capability="stock.adjust")


def test_cover_cannot_be_chained(
    lender: User, make_user: MakeUser, authority_for: AuthorityFor, frozen_clock: Clock
) -> None:
    borrower, third = make_user("borrower"), make_user("third")
    _cover(authority_for(lender), lender, borrower, frozen_clock)
    with pytest.raises(ClinicError):  # the borrower holds it only by cover, not directly
        _cover(authority_for(borrower), borrower, third, frozen_clock)


def test_restricted_powers_cannot_be_delegated(
    designated: User, make_user: MakeUser, authority_for: AuthorityFor, frozen_clock: Clock
) -> None:
    borrower = make_user("borrower")
    with pytest.raises(ClinicError):
        _cover(
            authority_for(designated), designated, borrower, frozen_clock,
            capability="grant.restricted",
        )  # fmt: skip


def test_cover_is_capped_in_the_service_and_in_the_database(
    lender: User, make_user: MakeUser, authority_for: AuthorityFor, frozen_clock: Clock
) -> None:
    borrower = make_user("borrower")
    with pytest.raises(ClinicError):
        _cover(
            authority_for(lender), lender, borrower, frozen_clock,
            ends_at=frozen_clock.now() + timedelta(days=15),
        )  # fmt: skip
    with pytest.raises(IntegrityError), transaction.atomic():
        Delegation.objects.create(
            delegator=lender,
            delegate=borrower,
            capability_id="receipt.post",
            starts_at=frozen_clock.now(),
            ends_at=frozen_clock.now() + timedelta(days=15),
            created_by=lender,
            reason="too long",
        )


def test_nobody_creates_their_own_cover(
    lender: User, authority_for: AuthorityFor, frozen_clock: Clock, make_user: MakeUser
) -> None:
    borrower = make_user("borrower")
    with pytest.raises(ClinicError):
        _cover(authority_for(borrower), lender, borrower, frozen_clock)


def test_a_stranger_cannot_create_cover_for_someone_elses_capability(
    lender: User, make_user: MakeUser, authority_for: AuthorityFor, frozen_clock: Clock
) -> None:
    stranger, borrower = make_user("stranger"), make_user("borrower")
    with pytest.raises(ClinicError):
        _cover(authority_for(stranger), lender, borrower, frozen_clock)


def test_privileged_cover_is_inert_until_a_third_person_reviews_it(
    designated: User, second_admin: User, make_user: MakeUser, authority_for: AuthorityFor,
    frozen_clock: Clock,
) -> None:  # fmt: skip
    keeper = make_user("keeper")
    adjust = services.grant_capability(
        authority_for(designated), grantee=keeper, capability="stock.adjust", reason="corrections"
    )
    services.review_grant(authority_for(second_admin), adjust, approve=True)
    stand_in = make_user("standin")
    cover = _cover(authority_for(keeper), keeper, stand_in, frozen_clock, capability="stock.adjust")
    assert "stock.adjust" not in caps(stand_in, frozen_clock.now())
    with pytest.raises(ClinicError):  # the maker cannot review their own cover
        services.review_delegation(authority_for(keeper), cover)
    services.review_delegation(authority_for(designated), cover)
    assert "stock.adjust" in caps(stand_in, frozen_clock.now(), mfa=True)
    assert "stock.adjust" not in caps(stand_in, frozen_clock.now(), mfa=False)


def test_the_lender_or_a_manager_can_end_cover_early_a_stranger_cannot(
    lender: User, designated: User, make_user: MakeUser, authority_for: AuthorityFor,
    frozen_clock: Clock,
) -> None:  # fmt: skip
    borrower, stranger = make_user("borrower"), make_user("stranger")
    cover = _cover(authority_for(lender), lender, borrower, frozen_clock)
    with pytest.raises(ClinicError):
        services.revoke_delegation(authority_for(stranger), cover)
    services.revoke_delegation(authority_for(designated), cover)
    assert "receipt.post" not in caps(borrower, frozen_clock.now())
