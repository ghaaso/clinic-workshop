"""The invoice posting trigger ties the reviewer to the poster (S06 gate, G06-07, G06-20): a
reviewed invoice's ``reviewed_by`` must be the posted document's ``posted_by``. The service always
records the poster, so only a raw write can differ; the service's own posting is accepted.
Everything is synthetic.
"""

from __future__ import annotations

import pytest
from django.db import IntegrityError

from clinic.finance import suppliers
from clinic.finance.models import Obligation, SupplierInvoice
from clinic.finance.supplier_testing import SupplierWorld
from clinic.finance.tests.test_supplier_invoices import draft, post

pytestmark = pytest.mark.django_db


def _first_price_invoice(world: SupplierWorld) -> SupplierInvoice:
    line = world.receive("10")
    return draft(world, 1_000, [(line, "10", 1_000, "")])


def test_the_database_refuses_a_reviewer_who_is_not_the_poster(
    supplier_world: SupplierWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = supplier_world
    invoice = _first_price_invoice(world)
    seen = suppliers.variance(invoice).token
    real_save = SupplierInvoice.save

    def save_other_reviewer(self: SupplierInvoice, *args: object, **kwargs: object) -> None:
        # A raw write: the reviewer recorded is a third person, not the one who posts.
        if self.reviewed_by_id is not None:
            self.reviewed_by = world.keeper
        real_save(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(SupplierInvoice, "save", save_other_reviewer)
    with pytest.raises(IntegrityError, match="reviews an invoice variance posts it"):
        post(world, invoice, by=world.reviewer, seen=seen)
    monkeypatch.undo()
    stored = SupplierInvoice.objects.get(pk=invoice.pk)
    assert stored.status == "draft" and stored.reviewed_by_id is None
    assert not Obligation.objects.exists()


def test_the_database_accepts_the_reviewer_who_posts(supplier_world: SupplierWorld) -> None:
    world = supplier_world
    invoice = _first_price_invoice(world)
    seen = suppliers.variance(invoice).token
    post(world, invoice, by=world.reviewer, seen=seen)
    stored = SupplierInvoice.objects.get(pk=invoice.pk)
    assert stored.status == "posted"
    assert stored.reviewed_by_id == world.reviewer.pk
    assert stored.posted_document is not None
    assert stored.posted_document.posted_by_id == world.reviewer.pk
