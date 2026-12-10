"""History (UI-60), Document detail (UI-61) and Operation status (UI-62): budget, flow, scope.

The structural audit reuses the S01 screen checks (four regions at most, exactly the declared
ones, labelled fields, landmarks); it is not a usability or screen-reader test.
"""

from __future__ import annotations

import uuid

import pytest
from django.test import Client

from clinic.finance.ledger import Entry
from clinic.identity import services as identity
from clinic.identity.models import IdentityEvent, User
from clinic.identity.testing import Clock, enrol, sign_in_client
from clinic.operations.models import PostedDocument
from clinic.operations.reversal import reverse_document
from clinic.operations.testing import (
    SYN_MONEY,
    SYN_PAY,
    Line,
    StockWorld,
    context_for,
    lcu,
    post_reference,
)
from clinic.ui.screens import BY_KEY
from clinic.ui.tests.test_screens import audit, check_page

pytestmark = pytest.mark.django_db


def _signed_in(user: User, password: str, clock: Clock) -> Client:
    user.set_password(password)
    user.must_change_password = False
    user.save()
    enrol(user, clock.now())
    return sign_in_client(user, password, clock)


def _post(world: StockWorld, *lines: Line, **kwargs: object) -> PostedDocument:
    outcome = post_reference(world.ctx(), uuid.uuid4(), lines=list(lines), **kwargs)  # type: ignore[arg-type]
    return PostedDocument.objects.get(pk=outcome.document_id)


@pytest.fixture
def client(world: StockWorld, password: str, frozen_clock: Clock) -> Client:
    return _signed_in(world.poster, password, frozen_clock)


def test_the_three_screens_stay_within_their_declared_regions(
    world: StockWorld, client: Client
) -> None:
    receipt = _post(world, Line(world.batch_a, world.pharmacy, "10", "receipt", "0.10"))
    _post(world, Line(world.batch_a, world.pharmacy, "-2", "issue"))
    pages = {
        "history": "/history/",
        "document_detail": f"/history/{receipt.pk}/",
        "operation_status": f"/operations/{uuid.uuid4()}/",
    }
    for key, path in pages.items():
        response = client.get(path)
        assert response.status_code == 200, (key, response.status_code)
        check_page(response.content.decode(), BY_KEY[key].regions)
    history = client.get("/history/").content.decode()
    assert receipt.number in history and "SYN stock posting" in history


def test_reversing_from_the_detail_opens_the_operation_status_then_the_reversal(
    world: StockWorld, client: Client
) -> None:
    receipt = _post(world, Line(world.batch_a, world.pharmacy, "10"))
    page = client.get(f"/history/{receipt.pk}/").content.decode()
    assert "Later postings rely" not in page
    key = uuid.uuid4()
    form = {"reason": "SYN entered twice", "confirm": "on", "key": str(key), "expected": "posted"}
    response = client.post(f"/history/{receipt.pk}/", form)
    assert response.status_code == 302 and response["Location"] == f"/operations/{key}/"
    status = client.get(f"/operations/{key}/")
    reversal = PostedDocument.objects.get(reversal_of=receipt)
    assert status["Location"] == f"/history/{reversal.pk}/"
    as_json = client.get(f"/operations/{key}/", HTTP_ACCEPT="application/json").json()
    assert as_json == {
        "key": str(key),
        "state": "posted",
        "document_id": str(reversal.pk),
        "document_number": "REV-000001",
    }
    detail = client.get(f"/history/{receipt.pk}/").content.decode()
    assert "Reversed by" in detail and tuple(audit(detail).regions) == ("R1", "R3", "R4")
    # P-12: statuses are in glossary case, and a reversal is "Posted (reversal)".
    assert '<span class="status status-info">Reversed</span>' in detail
    on_reversal = client.get(f"/history/{reversal.pk}/").content.decode()
    assert '<span class="status status-posted">Posted (reversal)</span>' in on_reversal
    listing = client.get("/history/").content.decode()
    assert ">Reversed</span>" in listing and ">Posted (reversal)</span>" in listing
    assert "minor units" not in detail, "the currency sentence names the code only"
    # The same form sent again (same key) replays: still one reversal.
    again = client.post(f"/history/{receipt.pk}/", {**form, "expected": "reversed"})
    assert again.status_code == 302
    assert PostedDocument.objects.filter(reversal_of=receipt).count() == 1


def test_a_stale_form_and_a_missing_confirmation_post_nothing(
    world: StockWorld, client: Client
) -> None:
    receipt = _post(world, Line(world.batch_a, world.pharmacy, "10"))
    issue = _post(world, Line(world.batch_a, world.pharmacy, "-1", "issue"))
    unconfirmed = client.post(
        f"/history/{issue.pk}/",
        {"reason": "x", "key": str(uuid.uuid4()), "expected": "posted"},
    )
    assert unconfirmed.status_code == 200 and "error-summary" in unconfirmed.content.decode()
    blocked = client.post(
        f"/history/{receipt.pk}/",
        {"reason": "x", "confirm": "on", "key": str(uuid.uuid4()), "expected": "posted"},
    )
    assert "Later postings rely on this document" in blocked.content.decode()
    client.post(
        f"/history/{issue.pk}/",
        {"reason": "x", "confirm": "on", "key": str(uuid.uuid4()), "expected": "posted"},
    )
    stale = client.post(
        f"/history/{issue.pk}/",
        {"reason": "x", "confirm": "on", "key": str(uuid.uuid4()), "expected": "posted"},
    )
    assert "it is now reversed" in stale.content.decode()
    assert PostedDocument.objects.filter(purpose="reverse").count() == 1


def test_documents_outside_the_viewers_scope_are_neither_listed_nor_opened(
    world: StockWorld, password: str, frozen_clock: Clock
) -> None:
    stock_doc = _post(world, Line(world.batch_a, world.pharmacy, "1"))
    money_doc = _post(
        world,
        doc_type=SYN_MONEY,
        capability="invoice.post",
        entries=[Entry(world.purchases, debit=lcu(5)), Entry(world.payable, credit=lcu(5))],
    )
    pay_doc = _post(world, Line(world.batch_a, world.pharmacy, "1"), doc_type=SYN_PAY)
    auditor, _ = identity.console_bootstrap(
        "syn-auditor", "SYN Auditor", ["audit.read"], reason="synthetic", at=frozen_clock.now()
    )
    viewer = _signed_in(auditor, password, frozen_clock)
    listed = viewer.get("/history/").content.decode()
    assert stock_doc.number in listed
    assert money_doc.number not in listed and pay_doc.number not in listed
    assert viewer.get(f"/history/{money_doc.pk}/").status_code == 403
    assert viewer.get(f"/history/{pay_doc.pk}/").status_code == 403
    assert viewer.get(f"/history/{uuid.uuid4()}/").status_code == 403
    # Without the reverse capability the detail shows no reverse form, and a POST is refused.
    detail = viewer.get(f"/history/{stock_doc.pk}/").content.decode()
    assert tuple(audit(detail).regions) == ("R1", "R3")
    refused = viewer.post(
        f"/history/{stock_doc.pk}/",
        {"reason": "x", "confirm": "on", "key": str(uuid.uuid4()), "expected": "posted"},
    )
    assert refused.status_code == 403
    assert not PostedDocument.objects.filter(purpose="reverse").exists()
    # Root gate G02-15: an incomplete POST to a reversed document is refused too, no form drawn.
    reverse_document(world.ctx(), key=uuid.uuid4(), document_id=stock_doc.pk, reason="SYN")
    incomplete = viewer.post(f"/history/{stock_doc.pk}/", {"reason": ""})
    assert incomplete.status_code == 403
    assert 'name="reason"' not in incomplete.content.decode()


def test_dependents_the_viewer_may_not_see_are_counted_not_named(
    world: StockWorld, client: Client
) -> None:
    receipt = _post(world, Line(world.batch_a, world.pharmacy, "10"))
    seen = _post(world, Line(world.batch_a, world.pharmacy, "-1", "issue"))
    unseen = _post(world, Line(world.batch_a, world.pharmacy, "-1", "issue"), doc_type=SYN_PAY)
    detail = client.get(f"/history/{receipt.pk}/").content.decode()
    assert seen.number in detail
    assert unseen.number not in detail and str(unseen.pk) not in detail
    assert "1 later posting you cannot view" in detail


def test_operation_status_is_private_to_the_sender_and_needs_a_session(
    world: StockWorld, client: Client, password: str, frozen_clock: Clock
) -> None:
    key = uuid.uuid4()
    post_reference(world.ctx(), key, lines=[Line(world.batch_a, world.pharmacy, "1")])
    assert client.get(f"/operations/{key}/").status_code == 302
    other, _ = identity.console_bootstrap(
        "syn-other", "SYN Other", ["audit.read"], reason="synthetic", at=frozen_clock.now()
    )
    stranger = _signed_in(other, password, frozen_clock)
    answer = stranger.get(f"/operations/{key}/", HTTP_ACCEPT="application/json").json()
    assert answer == {"key": str(key), "state": "not_found"}
    assert Client().get(f"/operations/{key}/").status_code == 302
    assert client.get("/operations/not-a-key/").status_code == 403


def test_a_sender_who_cannot_open_history_gets_the_receipt_on_the_status_page(
    world: StockWorld, password: str, frozen_clock: Clock
) -> None:
    """Root gate G02-10: posting needs no audit.read, so no redirect to a refused page."""
    poster, _ = identity.console_bootstrap(
        "syn-receiver", "SYN Receiver", ["receipt.post"], reason="synthetic", at=frozen_clock.now()
    )
    key = uuid.uuid4()
    outcome = post_reference(
        context_for(poster), key, lines=[Line(world.batch_a, world.pharmacy, "1")]
    )
    number = PostedDocument.objects.get(pk=outcome.document_id).number
    sender = _signed_in(poster, password, frozen_clock)
    page = sender.get(f"/operations/{key}/")
    assert page.status_code == 200
    html = page.content.decode()
    assert number in html and "SYN stock posting" in html
    check_page(html, BY_KEY["operation_status"].regions)
    assert not IdentityEvent.objects.filter(action="access.denied").exists()
