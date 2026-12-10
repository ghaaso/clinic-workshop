"""A screen that formats amounts names the same unit the amounts are formatted in (gate G-UI-01).

The document detail prints journal amounts through the finance ``money`` filter, which formats in
the configured currency with its exponent; the sentence above the table must name that currency and
never describe the figures as minor units.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable

import pytest
from django.conf import settings
from django.test import Client

from clinic.finance.ledger import Entry
from clinic.identity.testing import Clock
from clinic.operations.models import PostedDocument
from clinic.operations.testing import SYN_MONEY, build_world, lcu, make_poster, post_reference

pytestmark = pytest.mark.django_db


def test_the_document_detail_names_the_currency_its_amounts_are_shown_in(
    frozen_clock: Clock, person: Callable[[str, list[str]], Client]
) -> None:
    poster = make_poster("syn-amounts", frozen_clock.now())
    world = build_world(poster, frozen_clock.now())
    outcome = post_reference(
        world.ctx(),
        uuid.uuid4(),
        doc_type=SYN_MONEY,
        capability="invoice.post",
        entries=[Entry(world.purchases, debit=lcu(5)), Entry(world.payable, credit=lcu(5))],
    )
    document = PostedDocument.objects.get(pk=outcome.document_id)
    viewer = person("syn-amount-reader", ["audit.read", "report.finance"])
    html = viewer.get(f"/history/{document.pk}/").content.decode()
    code = settings.CLINIC_CURRENCY.code
    assert f"amounts in {code}" in html, "the sentence names the currency the filter formats in"
    assert "minor units" not in html and "exponent" not in html
    assert f"{code} 0.05" in html, "five minor units are shown with their decimal part"
