"""Query follow-up of S11 N1: the money and overview pages ask the database a fixed number of
questions, whatever the number of documents, cash accounts, closes, suppliers, categories or staff
records (T17). Every page, JSON report and export of the volume measurement (``volume_testing``)
is requested as each persona at two sizes of the same synthetic world and must issue the same
number of queries at both."""

from __future__ import annotations

from typing import Any

import pytest
from django.db import connection

from clinic.finance.testing import make_person
from clinic.identity.testing import enrol, sign_in_client
from clinic.operations.testing import random_tag
from clinic.purchasing.models import ReturnPolicyVersion
from clinic.reporting.volume_testing import (
    PERSONAS,
    START,
    Moment,
    add_bulk,
    add_unit,
    build_volume_world,
    busiest_account,
    last_posting_day,
    page_list,
)
from clinic.shared import clock

pytestmark = pytest.mark.django_db


def _counts(clients: dict[str, Any], busiest: str) -> dict[tuple[str, str, str, str], Any]:
    from clinic.reporting.volume_testing import _request

    found: dict[tuple[str, str, str, str], Any] = {}
    seen = [0]

    def count(execute: Any, sql: Any, params: Any, many: Any, context: Any) -> Any:
        seen[0] += 1
        return execute(sql, params, many, context)

    day = last_posting_day()
    for persona, client in clients.items():
        for method, path, data in page_list(persona, busiest, day):
            seen[0] = 0
            with connection.execute_wrapper(count):
                response = _request(client, method, path, data)
            # the one-day exports name a different day at each size
            named = {k: ("<day>" if v == day else v) for k, v in data.items()}
            found[(persona, method, path, str(sorted(named.items())))] = (
                response.status_code,
                seen[0],
            )
    return found


def _measure(moment: Moment) -> dict[tuple[str, str, str, str], Any]:
    """Every page's status and query count, as each persona, signed in now (the idle limit
    would have ended a session opened before the world grew by days)."""
    moment.advance(days=1)
    clients = {}
    for persona, capabilities in PERSONAS.items():
        user = make_person(f"syn-count-{persona}-{random_tag(6)}", capabilities, moment.now())
        secret = "SYN-" + random_tag(16)
        user.set_password(secret)
        user.must_change_password = False
        user.save()
        enrol(user, moment.now())
        clients[persona] = sign_in_client(user, secret, moment)  # type: ignore[arg-type]
    busiest = busiest_account()
    _counts(clients, busiest)  # warm the per-process caches (content types, the registry)
    return _counts(clients, busiest)


def test_every_money_page_asks_the_same_number_of_queries_at_two_sizes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    moment = Moment(START)
    monkeypatch.setattr(clock, "now", moment.now)
    world = build_volume_world(moment)
    add_unit(world)
    add_unit(world)
    add_bulk(world, 20)
    small = _measure(moment)
    policies_small = ReturnPolicyVersion.objects.count()
    # more of everything: documents, cash accounts, categories, suppliers, return-policy
    # versions, staff records, closes (reviewed, corrected, replaced), salary funding,
    # reversals; an even number of units, so both sizes end on the same kind of day (an odd unit
    # leaves the till's close reviewed, an even one leaves it awaiting review, and an empty list
    # is one question fewer)
    add_unit(world)
    add_unit(world)
    add_bulk(world, 60)
    large = _measure(moment)
    # more return-policy versions too (return deadlines on /overview/ read them)
    assert ReturnPolicyVersion.objects.count() > policies_small > 0
    assert {status for status, _ in small.values()} <= {200, 403}, small
    assert sum(status == 200 for status, _ in small.values()) > 100
    grew = {page: (small[page], large[page]) for page in small if small[page] != large[page]}
    assert grew == {}, "; ".join(f"{k}: {v}" for k, v in grew.items())
