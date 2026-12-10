"""The 3 November 2026 identity follow-up: ending cover without user.manage, and a refusal that
names every alternative tried (reported by the UI track and the root's reviewer)."""

from __future__ import annotations

from collections.abc import Callable
from datetime import timedelta

import pytest
from django.http import HttpRequest, HttpResponse
from django.test import Client, RequestFactory

from clinic.identity import permissions, services
from clinic.identity.models import Delegation, IdentityEvent, User
from clinic.identity.permissions import Authority, requires
from clinic.identity.testing import Clock, caps, enrol, sign_in_client

pytestmark = pytest.mark.django_db(databases=["default", "migrator"])

MakeUser = Callable[..., User]
AuthorityFor = Callable[..., Authority]


def _manager_client(user: User, password: str, clock: Clock) -> Client:
    user.set_password(password)
    user.must_change_password = False
    user.save()
    enrol(user, clock.now())
    return sign_in_client(user, password, clock)


def _lent_cover(
    designated: User, make_user: MakeUser, authority_for: AuthorityFor, clock: Clock
) -> tuple[User, User, Delegation]:
    lender, borrower = make_user("lender"), make_user("borrower")
    services.grant_capability(
        authority_for(designated), grantee=lender, capability="receipt.post", reason="x"
    )
    cover = services.create_delegation(
        authority_for(lender), delegator=lender, delegate=borrower, capability="receipt.post",
        starts_at=clock.now(), ends_at=clock.now() + timedelta(days=2), reason="away",
    )  # fmt: skip
    return lender, borrower, cover


def test_a_lender_without_user_manage_ends_their_cover_and_lands_on_their_cover_list(
    designated: User, make_user: MakeUser, authority_for: AuthorityFor, password: str,
    frozen_clock: Clock,
) -> None:  # fmt: skip
    lender, borrower, cover = _lent_cover(designated, make_user, authority_for, frozen_clock)
    assert "user.manage" not in caps(lender, frozen_clock.now())
    client = sign_in_client(lender, password)
    form = client.get(f"/people/covers/{cover.pk}/revoke/")
    assert form.status_code == 200
    page = form.content.decode()
    # Nothing on the form leads to a page the lender cannot open.
    assert "/people/" not in page.replace(f"/people/covers/{cover.pk}/revoke/", "")
    assert 'href="/covers/"' in page
    response = client.post(f"/people/covers/{cover.pk}/revoke/", {"reason": "back early"})
    assert response.status_code == 302
    assert response["Location"] == "/covers/"
    assert "receipt.post" not in caps(borrower, frozen_clock.now())
    assert not IdentityEvent.objects.filter(action="access.denied").exists()


def test_a_user_manager_still_lands_on_the_borrowers_access_page(
    designated: User, make_user: MakeUser, authority_for: AuthorityFor, password: str,
    frozen_clock: Clock,
) -> None:  # fmt: skip
    _lender, borrower, cover = _lent_cover(designated, make_user, authority_for, frozen_clock)
    client = _manager_client(designated, password, frozen_clock)
    page = client.get(f"/people/covers/{cover.pk}/revoke/").content.decode()
    assert f'href="/people/{borrower.pk}/access/"' in page
    response = client.post(f"/people/covers/{cover.pk}/revoke/", {"reason": "back"})
    assert response["Location"] == f"/people/{borrower.pk}/access/"


def test_the_people_table_labels_its_action_cell(
    designated: User, password: str, frozen_clock: Clock
) -> None:
    page = _manager_client(designated, password, frozen_clock).get("/people/").content.decode()
    assert 'data-label="Action"' in page
    assert "<td><a" not in page


def test_a_refusal_lists_every_alternative_tried(
    make_user: MakeUser, authority_for: AuthorityFor, monkeypatch: pytest.MonkeyPatch
) -> None:
    nurse = make_user("nurse")
    monkeypatch.setattr(
        permissions, "error_response", lambda request, error: HttpResponse(status=403)
    )

    @requires("stock.adjust", tried=[("stock.adjust",), ("catalogue.edit", "stock.read")])
    def view(request: HttpRequest) -> HttpResponse:
        return HttpResponse("ok")

    request = RequestFactory().get("/anything/")
    request.authority = authority_for(nurse)  # type: ignore[attr-defined]
    assert view(request).status_code == 403
    event = IdentityEvent.objects.get(action="access.denied", actor=nurse)
    assert event.detail["alternatives"] == [["stock.adjust"], ["catalogue.edit", "stock.read"]]
    assert event.capability == "stock.adjust"


def test_a_plain_requires_records_no_alternatives_list(
    make_user: MakeUser, authority_for: AuthorityFor, monkeypatch: pytest.MonkeyPatch
) -> None:
    nurse = make_user("nurse")
    monkeypatch.setattr(
        permissions, "error_response", lambda request, error: HttpResponse(status=403)
    )

    @requires("stock.adjust")
    def view(request: HttpRequest) -> HttpResponse:
        return HttpResponse("ok")

    request = RequestFactory().get("/anything/")
    request.authority = authority_for(nurse)  # type: ignore[attr-defined]
    assert view(request).status_code == 403
    assert "alternatives" not in IdentityEvent.objects.get(action="access.denied").detail


def test_an_unknown_name_in_tried_is_refused_when_the_route_is_defined() -> None:
    with pytest.raises(KeyError):
        requires("stock.read", tried=[("stock.read",), ("no.such.capability",)])
