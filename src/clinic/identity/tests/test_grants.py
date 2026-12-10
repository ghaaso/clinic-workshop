"""Capability grants: windows, reviewers, self-grant, restricted powers, exceptions (A09, T20)."""

from collections.abc import Callable
from datetime import timedelta

import pytest
from django.db import IntegrityError, transaction

from clinic.identity import services
from clinic.identity.models import CapabilityGrant, IdentityEvent, User
from clinic.identity.permissions import Authority
from clinic.identity.testing import Clock, caps
from clinic.shared.errors import ClinicError, ErrorCode

pytestmark = pytest.mark.django_db

MakeUser = Callable[..., User]
AuthorityFor = Callable[..., Authority]


def test_an_ordinary_grant_works_inside_its_window_only(
    designated: User, make_user: MakeUser, authority_for: AuthorityFor, frozen_clock: Clock
) -> None:
    nurse = make_user("nurse")
    start = frozen_clock.now() + timedelta(hours=1)
    services.grant_capability(
        authority_for(designated),
        grantee=nurse,
        capability="stock.read",
        reason="covers the counter",
        effective_from=start,
        effective_until=start + timedelta(days=1),
    )
    assert "stock.read" not in caps(nurse, frozen_clock.now())
    assert "stock.read" in caps(nurse, start + timedelta(minutes=1))
    assert "stock.read" not in caps(nurse, start + timedelta(days=1, seconds=1))


def test_nothing_is_granted_by_default(make_user: MakeUser, frozen_clock: Clock) -> None:
    assert caps(make_user("nobody"), frozen_clock.now()) == frozenset()


def test_a_revoked_grant_stops_at_once(
    designated: User, make_user: MakeUser, authority_for: AuthorityFor, frozen_clock: Clock
) -> None:
    nurse = make_user("nurse")
    grant = services.grant_capability(
        authority_for(designated), grantee=nurse, capability="stock.read", reason="counter"
    )
    assert "stock.read" in caps(nurse, frozen_clock.now())
    services.revoke_grant(authority_for(designated), grant, reason="role changed")
    assert "stock.read" not in caps(nurse, frozen_clock.now())


def test_a_person_without_user_manage_cannot_grant(
    make_user: MakeUser, authority_for: AuthorityFor
) -> None:
    nurse, other = make_user("nurse"), make_user("other")
    with pytest.raises(ClinicError) as excinfo:
        services.grant_capability(
            authority_for(nurse), grantee=other, capability="stock.read", reason="x"
        )
    assert excinfo.value.code in {ErrorCode.FORBIDDEN, ErrorCode.AUTH_EXPIRED}


def test_user_manage_without_mfa_is_inert(
    designated: User, make_user: MakeUser, authority_for: AuthorityFor
) -> None:
    other = make_user("other")
    with pytest.raises(ClinicError) as excinfo:
        services.grant_capability(
            authority_for(designated, mfa=False),
            grantee=other,
            capability="stock.read",
            reason="x",
        )
    assert excinfo.value.code is ErrorCode.FORBIDDEN


def test_nobody_grants_themselves_anything(designated: User, authority_for: AuthorityFor) -> None:
    with pytest.raises(ClinicError):
        services.grant_capability(
            authority_for(designated),
            grantee=designated,
            capability="payroll.read",
            reason="self-service",
        )
    event = IdentityEvent.objects.filter(action="grant.create", outcome="denied").get()
    assert event.actor_id == designated.pk and event.capability == "payroll.read"


def test_the_database_itself_refuses_a_self_grant(designated: User, frozen_clock: Clock) -> None:
    with pytest.raises(IntegrityError), transaction.atomic():
        CapabilityGrant.objects.create(
            user=designated,
            capability_id="stock.read",
            granted_by=designated,
            reason="x",
            effective_from=frozen_clock.now(),
        )


def test_a_privileged_grant_is_inert_until_someone_else_reviews_it(
    designated: User, second_admin: User, make_user: MakeUser,
    authority_for: AuthorityFor, frozen_clock: Clock,
) -> None:  # fmt: skip
    keeper = make_user("keeper")
    grant = services.grant_capability(
        authority_for(designated),
        grantee=keeper,
        capability="stock.adjust",
        reason="stock corrections",
    )
    assert "stock.adjust" not in caps(keeper, frozen_clock.now())
    with pytest.raises(ClinicError):  # the maker cannot review their own grant
        services.review_grant(authority_for(designated), grant, approve=True)
    with pytest.raises(ClinicError):  # nor can the holder
        services.review_grant(authority_for(keeper), grant, approve=True)
    services.review_grant(authority_for(second_admin), grant, approve=True)
    assert "stock.adjust" in caps(keeper, frozen_clock.now(), mfa=True)
    assert "stock.adjust" not in caps(keeper, frozen_clock.now(), mfa=False)


def test_a_rejected_review_ends_the_grant(
    designated: User, second_admin: User, make_user: MakeUser,
    authority_for: AuthorityFor, frozen_clock: Clock,
) -> None:  # fmt: skip
    keeper = make_user("keeper")
    grant = services.grant_capability(
        authority_for(designated), grantee=keeper, capability="stock.adjust", reason="x"
    )
    services.review_grant(authority_for(second_admin), grant, approve=False, note="not needed")
    grant.refresh_from_db()
    assert grant.revoked_at is not None
    assert "stock.adjust" not in caps(keeper, frozen_clock.now())


def test_user_manage_alone_cannot_grant_payroll(
    designated: User, second_admin: User, make_user: MakeUser, authority_for: AuthorityFor
) -> None:
    clerk = make_user("clerk")
    with pytest.raises(ClinicError) as excinfo:
        services.grant_capability(
            authority_for(second_admin), grantee=clerk, capability="payroll.read", reason="x"
        )
    assert excinfo.value.code is ErrorCode.FORBIDDEN


def test_a_user_manager_cannot_give_themselves_restricted_powers(
    second_admin: User, authority_for: AuthorityFor
) -> None:
    with pytest.raises(ClinicError):
        services.grant_capability(
            authority_for(second_admin),
            grantee=second_admin,
            capability="grant.restricted",
            reason="escalate",
        )


def test_the_designated_authority_grants_restricted_and_a_distinct_authority_reviews(
    designated: User, second_admin: User, make_user: MakeUser,
    authority_for: AuthorityFor, frozen_clock: Clock,
) -> None:  # fmt: skip
    payer = make_user("payer")
    grant = services.grant_capability(
        authority_for(designated), grantee=payer, capability="payroll.pay", reason="pay person"
    )
    # A second user manager without the restricted authority cannot confirm it.
    with pytest.raises(ClinicError):
        services.review_grant(authority_for(second_admin), grant, approve=True)
    # A distinct restricted authority can.
    other_owner, _ = services.console_bootstrap(
        "syn-owner2", "SYN Owner2", ["user.manage", "grant.restricted"],
        reason="second authority", at=frozen_clock.now(),
    )  # fmt: skip
    services.review_grant(authority_for(other_owner), grant, approve=True)
    assert "payroll.pay" in caps(payer, frozen_clock.now())


def test_the_self_approval_exception_is_off_unless_the_clinic_names_it(
    designated: User, make_user: MakeUser, authority_for: AuthorityFor, settings: object
) -> None:
    keeper = make_user("keeper")
    with pytest.raises(ClinicError):
        services.grant_capability(
            authority_for(designated),
            grantee=keeper,
            capability="stock.adjust",
            reason="x",
            review_exception_note="only two of us",
        )


def test_a_named_exception_takes_effect_and_owes_a_followup_review(
    designated: User, second_admin: User, make_user: MakeUser,
    authority_for: AuthorityFor, frozen_clock: Clock, settings: object,
) -> None:  # fmt: skip
    settings.CLINIC_SELF_APPROVAL_EXCEPTIONS = {"stock.adjust"}  # type: ignore[attr-defined]
    keeper = make_user("keeper")
    grant = services.grant_capability(
        authority_for(designated),
        grantee=keeper,
        capability="stock.adjust",
        reason="small team",
        review_exception_note="only two of us; owner reviews monthly",
    )
    assert "stock.adjust" in caps(keeper, frozen_clock.now())
    with pytest.raises(ClinicError):  # the maker cannot do their own follow-up
        services.followup_review(authority_for(designated), grant)
    services.followup_review(authority_for(second_admin), grant)
    grant.refresh_from_db()
    assert grant.followup_reviewed_by_id == second_admin.pk


def test_restricted_powers_can_never_use_the_exception(
    designated: User, make_user: MakeUser, authority_for: AuthorityFor, settings: object
) -> None:
    settings.CLINIC_SELF_APPROVAL_EXCEPTIONS = {"payroll.read"}  # type: ignore[attr-defined]
    with pytest.raises(ClinicError):
        services.grant_capability(
            authority_for(designated),
            grantee=make_user("clerk"),
            capability="payroll.read",
            reason="x",
            review_exception_note="no second person",
        )


def test_the_database_requires_a_distinct_reviewer_or_a_written_exception(
    designated: User, second_admin: User, make_user: MakeUser, frozen_clock: Clock
) -> None:
    keeper = make_user("keeper")
    with pytest.raises(IntegrityError), transaction.atomic():
        CapabilityGrant.objects.create(
            user=keeper,
            capability_id="stock.adjust",
            granted_by=designated,
            reviewed_by=designated,
            reviewed_at=frozen_clock.now(),
            reason="x",
            effective_from=frozen_clock.now(),
        )


def test_a_duplicate_active_grant_is_refused(
    designated: User, make_user: MakeUser, authority_for: AuthorityFor
) -> None:
    nurse = make_user("nurse")
    services.grant_capability(
        authority_for(designated), grantee=nurse, capability="stock.read", reason="x"
    )
    with pytest.raises(ClinicError):
        services.grant_capability(
            authority_for(designated), grantee=nurse, capability="stock.read", reason="again"
        )


def test_a_bundle_grants_each_name_separately_and_leaves_review_to_privileged_names(
    designated: User, make_user: MakeUser, authority_for: AuthorityFor, frozen_clock: Clock
) -> None:
    doctor = make_user("doctor")
    created = services.apply_bundle(
        authority_for(designated), grantee=doctor, bundle="doctor_reviewer", reason="reviewer"
    )
    names = {grant.capability_id for grant in created}
    assert {"catalogue.read", "audit.read", "report.finance"} <= names
    now = caps(doctor, frozen_clock.now())
    assert "catalogue.read" in now
    assert "audit.read" not in now  # privileged, not yet reviewed


def test_explain_access_names_maker_reviewer_reason_and_state(
    designated: User, second_admin: User, make_user: MakeUser,
    authority_for: AuthorityFor, frozen_clock: Clock,
) -> None:  # fmt: skip
    keeper = make_user("keeper")
    services.grant_capability(
        authority_for(designated), grantee=keeper, capability="stock.read", reason="counter work"
    )
    adjust = services.grant_capability(
        authority_for(designated), grantee=keeper, capability="stock.adjust", reason="corrections"
    )
    rows = {row["capability"]: row for row in services.explain_access(keeper)}
    assert rows["stock.read"]["state"] == "effective"
    assert rows["stock.read"]["made_by"] == "SYN Owner"
    assert rows["stock.adjust"]["state"] == "awaiting review"
    services.review_grant(authority_for(second_admin), adjust, approve=True)
    rows = {row["capability"]: row for row in services.explain_access(keeper)}
    assert rows["stock.adjust"]["state"] == "effective"
    assert rows["stock.adjust"]["reviewed_by"] == "SYN Admin2"


def test_events_record_actions_and_never_secrets(
    designated: User, make_user: MakeUser, authority_for: AuthorityFor, password: str
) -> None:
    nurse = make_user("nurse")
    services.grant_capability(
        authority_for(designated), grantee=nurse, capability="stock.read", reason="x"
    )
    text = " ".join(str(event.detail) for event in IdentityEvent.objects.all())
    assert password not in text
    assert IdentityEvent.objects.filter(action="grant.create", target_user=nurse).exists()
