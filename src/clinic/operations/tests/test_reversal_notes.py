"""Per-type notes on the reversal page (kernel follow-up, G08-24): ``REVERSAL_NOTES``.

A module registers a note for its document type; Document detail (UI-61) shows it beside the
reversal form only, so only a person who may see the document and holds the type's reverse
capability reads it, and the note decides with the viewer's Authority what it may say.
"""

from __future__ import annotations

import logging
import uuid

import pytest
from django.test import Client

from clinic.identity import services as identity
from clinic.identity.models import User
from clinic.identity.permissions import Authority
from clinic.identity.testing import Clock, enrol, sign_in_client
from clinic.operations import reversal
from clinic.operations.kernel import REVERSAL, document_type
from clinic.operations.models import PostedDocument
from clinic.operations.reversal import register_reversal_note, reversal_notes, reverse_document
from clinic.operations.testing import SYN_PAY, SYN_STOCK, Line, StockWorld, post_reference
from clinic.shared.errors import ClinicError, ErrorCode
from clinic.ui.tests.test_screens import audit

pytestmark = pytest.mark.django_db

NOTE = "Reversing this SYN posting frees its source for a new posting."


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
def asked(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """Registers notes for the SYN types on a clean registry; records who was asked about what."""
    calls: list[tuple[str, str]] = []
    monkeypatch.setattr(reversal, "REVERSAL_NOTES", {})

    def stock_note(authority: Authority, document: PostedDocument) -> str | None:
        calls.append((authority.user.username if authority.user else "", document.number))
        return NOTE

    def blank(authority: Authority, document: PostedDocument) -> str | None:
        return "   "

    def pay_note(authority: Authority, document: PostedDocument) -> str | None:
        # A note decides with the viewer what it may say; no amounts in either case.
        if authority.has("payroll.read"):
            return "Reversing this SYN pay posting raises what is due for its period."
        return None

    register_reversal_note(SYN_STOCK.code, stock_note)
    register_reversal_note(SYN_STOCK.code, stock_note)  # registered once
    register_reversal_note(SYN_STOCK.code, blank)
    register_reversal_note(SYN_PAY.code, pay_note)
    return calls


def test_the_note_is_shown_beside_the_reversal_form_to_whoever_may_reverse(
    world: StockWorld, password: str, frozen_clock: Clock, asked: list[tuple[str, str]]
) -> None:
    receipt = _post(world, Line(world.batch_a, world.pharmacy, "10"))
    client = _signed_in(world.poster, password, frozen_clock)
    page = client.get(f"/history/{receipt.pk}/").content.decode()
    assert page.count(NOTE) == 1, "one note, the blank one dropped, registered once"
    assert f"<strong>Notice:</strong> {NOTE}" in page
    assert tuple(audit(page).regions) == ("R1", "R2", "R3"), "the note stays in the form region"
    assert asked == [(world.poster.username, receipt.number)]
    # A refused POST draws the form again with its error, and the note with it.
    refused = client.post(f"/history/{receipt.pk}/", {"reason": "", "expected": "posted"})
    assert NOTE in refused.content.decode()
    # Once reversed there is no form, and the note is not asked for.
    asked.clear()
    reverse_document(world.ctx(), key=uuid.uuid4(), document_id=receipt.pk, reason="SYN")
    after = client.get(f"/history/{receipt.pk}/").content.decode()
    assert NOTE not in after and asked == []
    # A stale form posted after the reversal shows the conflict, not the note (review P3-4).
    form = {"reason": "x", "confirm": "on", "key": str(uuid.uuid4()), "expected": "posted"}
    stale = client.post(f"/history/{receipt.pk}/", form).content.decode()
    assert "it is now reversed" in stale and NOTE not in stale and asked == []


def test_a_viewer_without_the_reverse_capability_is_never_asked_about(
    world: StockWorld, password: str, frozen_clock: Clock, asked: list[tuple[str, str]]
) -> None:
    receipt = _post(world, Line(world.batch_a, world.pharmacy, "10"))
    auditor, _ = identity.console_bootstrap(
        "syn-auditor", "SYN Auditor", ["audit.read"], reason="synthetic", at=frozen_clock.now()
    )
    viewer = _signed_in(auditor, password, frozen_clock)
    page = viewer.get(f"/history/{receipt.pk}/").content.decode()
    assert NOTE not in page
    assert asked == []


def test_a_note_says_only_what_the_viewer_may_know(
    world: StockWorld, frozen_clock: Clock, asked: list[tuple[str, str]]
) -> None:
    pay = _post(world, Line(world.batch_a, world.pharmacy, "1"), doc_type=SYN_PAY)
    reader, _ = identity.console_bootstrap(
        "syn-pay-reader", "SYN Pay Reader", ["audit.read", "payroll.read"],
        reason="synthetic", at=frozen_clock.now(),
    )  # fmt: skip
    with_pay = Authority(reader, mfa_verified=True, at=frozen_clock.now())
    assert reversal_notes(with_pay, pay) == [
        "Reversing this SYN pay posting raises what is due for its period."
    ]
    without = world.ctx().authority
    assert not without.has("payroll.read")
    assert reversal_notes(without, pay) == []
    # A type nobody registered a note for has none.
    other = _post(world, Line(world.batch_a, world.pharmacy, "1"))
    other.doc_type = "syn.unnoted"  # in memory only: posted documents are immutable
    assert reversal_notes(with_pay, other) == []


def test_a_failing_note_leaves_the_page_the_form_and_a_refusal_in_place(
    world: StockWorld,
    password: str,
    frozen_clock: Clock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Root gate KF-01: a note that raises, or returns something other than text, is skipped
    and logged without its message; the document page, the reversal form and a refusal's reason
    are drawn as if it were not registered."""
    monkeypatch.setattr(reversal, "REVERSAL_NOTES", {})
    hidden = "SYN-FIGURE-HIDDEN"

    def raising(authority: Authority, document: PostedDocument) -> str | None:
        raise RuntimeError(hidden)

    def not_text(authority: Authority, document: PostedDocument) -> str | None:
        return 42  # type: ignore[return-value]

    def fine(authority: Authority, document: PostedDocument) -> str | None:
        return NOTE

    for note in (raising, not_text, fine):
        register_reversal_note(SYN_STOCK.code, note)
    refusal = "SYN refused: this posting is held for review."

    def refuse(ctx: object, document: PostedDocument) -> None:
        raise ClinicError(ErrorCode.INVALID_VALUE, refusal)

    monkeypatch.setattr(reversal, "REVERSAL_CHECKS", [refuse])
    receipt = _post(world, Line(world.batch_a, world.pharmacy, "10"))
    client = _signed_in(world.poster, password, frozen_clock)
    # The "clinic" logger does not propagate to the root logger (settings LOGGING), where caplog
    # listens, so its handler goes on the reversal logger itself.
    reversal_logger = logging.getLogger("clinic.operations.reversal")
    monkeypatch.setattr(reversal_logger, "handlers", [*reversal_logger.handlers, caplog.handler])
    with caplog.at_level(logging.ERROR, logger="clinic.operations.reversal"):
        page = client.get(f"/history/{receipt.pk}/")
        assert page.status_code == 200
        body = page.content.decode()
        assert body.count(NOTE) == 1 and 'name="reason"' in body
        form = {"reason": "SYN", "confirm": "on", "key": str(uuid.uuid4()), "expected": "posted"}
        refused = client.post(f"/history/{receipt.pk}/", form)
        assert refused.status_code in (200, 409)
        text = refused.content.decode()
        assert refusal in text and NOTE in text and 'name="reason"' in text
    assert not PostedDocument.objects.filter(reversal_of=receipt.pk).exists()
    logged = [r.getMessage() for r in caplog.records]
    assert any("raising" in m and "RuntimeError" in m for m in logged), logged
    assert any("not_text" in m and "int" in m for m in logged), logged
    assert not any(hidden in m for m in logged), "an error's message is never logged"
    assert not any(r.exc_info for r in caplog.records), "no traceback either"


def test_a_note_is_registered_only_for_a_reversible_type() -> None:
    """Root gate KF-06: a typo, or a type the generic reversal does not reverse, is refused at
    registration instead of a note that silently never shows."""

    def note(authority: Authority, document: PostedDocument) -> str | None:
        return NOTE

    with pytest.raises(ValueError, match="registered reversible document type"):
        register_reversal_note("syn.no_such_type", note)
    with pytest.raises(ValueError, match="registered reversible document type"):
        register_reversal_note(REVERSAL.code, note)  # reversals are not reversed
    assert "syn.no_such_type" not in reversal.REVERSAL_NOTES


def test_every_registered_note_is_for_a_reversible_type() -> None:
    """The registry as the apps left it after ready() (KF-06)."""
    for code in reversal.REVERSAL_NOTES:
        kind = document_type(code)
        assert kind is not None and kind.reverse_capability is not None, code
