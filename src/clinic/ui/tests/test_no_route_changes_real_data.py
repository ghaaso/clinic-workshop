"""D11-18: no web route changes the owner's real-data authorization.

The proof is the grant (the runtime role, which every request uses, may only read the table;
``operations/tests/test_real_data_switch.py``). This walk is the belt to it: a signed-in person
holding every capability, the system ones included, sends a GET and an empty POST to every
address the URL configuration has, with invented ids in place of the parameters, and afterwards
no authorization row exists and both scopes are still off.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Callable, Iterator

import pytest
from django.test import Client
from django.urls import URLPattern, URLResolver, get_resolver

from clinic.identity.capabilities import CAPABILITIES
from clinic.operations import realdata
from clinic.operations.models import AuditEvent, RealDataAuthorization

pytestmark = pytest.mark.django_db
Make = Callable[[str, list[str]], Client]
_PARAMETER = re.compile(r"<(?:(?P<kind>[a-z]+):)?(?P<name>\w+)>")
_VALUES = {"uuid": str(uuid.uuid4()), "int": "1", "slug": "review", "str": "x", "path": "x"}


def _routes(patterns: list[URLPattern | URLResolver], prefix: str = "") -> Iterator[str]:
    for entry in patterns:
        route = str(entry.pattern)
        if isinstance(entry, URLResolver):
            yield from _routes(list(entry.url_patterns), prefix + route)
        else:
            yield prefix + route


def _address(route: str) -> str:
    filled = _PARAMETER.sub(lambda m: _VALUES[m.group("kind") or "str"], route)
    return "/" + filled.lstrip("^").rstrip("$")


def _signed_out(response: object) -> bool:
    location = getattr(response, "headers", {}).get("Location", "")
    return str(location).startswith(("/login/", "/mfa/"))


def test_no_route_changes_the_real_data_authorization(person: Make) -> None:
    every = list(CAPABILITIES)
    count = 0

    def fresh() -> Client:
        nonlocal count
        count += 1
        client = person(f"syn-everything{count}", every)
        client.raise_request_exception = False
        return client

    client = fresh()
    addresses = sorted({_address(route) for route in _routes(list(get_resolver().url_patterns))})
    assert len(addresses) > 50, addresses
    for address in addresses:
        for method in ("get", "post"):
            response = getattr(client, method)(address, {})
            if _signed_out(response):  # the route signed the person out: carry on as another
                client = fresh()
    assert not RealDataAuthorization.objects.exists()
    assert not AuditEvent.objects.filter(action__startswith="operations.real_data.").exists()
    assert not realdata.allowed(realdata.OPENING_IMPORTS)
    assert not realdata.allowed(realdata.STAFF_RECORDS)
