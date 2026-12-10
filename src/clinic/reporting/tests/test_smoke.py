"""Every S09 address answers for a person who may open it (empty state), as a first smoke test."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest
from django.test import Client

from clinic.reporting import registry
from clinic.reporting.testing import day

pytestmark = pytest.mark.django_db

DOCTOR = ["report.stock", "report.finance", "audit.read", "data.export"]
PAGES = [
    "/overview/",
    "/overview/review/",
    "/overview/stock/",
    "/overview/purchasing/",
    "/overview/money/",
    "/history/export/",
]


def test_every_page_renders_in_the_empty_state(
    client_for: Callable[..., Client], frozen_clock: Any
) -> None:
    frozen_clock.current = day(11, 4)
    client = client_for(*DOCTOR)
    for address in PAGES:
        response = client.get(address)
        assert response.status_code == 200, (address, response.content[:500])
    registry.get("on-hand")
    for key in registry.REGISTRY:
        if key == "payroll":
            continue
        response = client.get(f"/reports/{key}/")
        assert response.status_code == 200, (key, response.content[:800])
        as_json = client.get(f"/reports/{key}/", {"format": "json"})
        assert as_json.status_code == 200, key
        assert as_json.json()["metric"] == key
