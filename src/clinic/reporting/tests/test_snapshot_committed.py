"""Gate finding G09-12: the reports under the snapshot as it runs in production.

Every other reporting test runs inside pytest's wrapping transaction, where ``snapshot()`` joins
that transaction instead of opening a REPEATABLE READ, READ ONLY one. This module commits its data
(``committed_db``, which removes it afterwards) so the real snapshot is exercised.
"""

from __future__ import annotations

from datetime import date
from typing import Any

import pytest

from clinic.operations.testing import random_tag
from clinic.reporting.testing import day

# --- G09-12: every metric and an export under the real READ ONLY snapshot -----------------------


def test_every_metric_and_an_export_run_in_a_real_read_only_snapshot(
    committed_db: None, frozen_clock: Any, paracetamol: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Outside pytest's wrapping transaction ``snapshot()`` owns the transaction, so it is
    REPEATABLE READ and READ ONLY: a write or a row lock in any build path would fail here."""
    from django.db import connection

    from clinic.finance.supplier_testing import build_supplier_world
    from clinic.finance.testing import make_person
    from clinic.identity.permissions import Authority
    from clinic.reporting import envelope as env
    from clinic.reporting import exports, registry
    from clinic.reporting.envelope import Params

    frozen_clock.current = day(11, 3)
    world = build_supplier_world(frozen_clock.now(), paracetamol)
    world.fund(2_000)
    world.receive("10")
    frozen_clock.current = day(11, 10)
    person = make_person(
        f"syn-snapshot-{random_tag(6)}",
        ["report.stock", "report.finance", "payroll.read", "cash.full", "audit.read",
         "data.export"],
        day(11, 3),
    )  # fmt: skip
    authority = Authority(person, mfa_verified=True, at=frozen_clock.now())
    assert not connection.in_atomic_block
    registry.get("on-hand")
    jobs = []
    for metric in registry.REGISTRY.values():
        start = date(2026, 11, 1) if metric.flow else None
        for view in ("summary", "transactions") if metric.transactions else ("summary",):
            jobs.append((metric, Params(as_of=date(2026, 11, 10), start=start, view=view)))
    seen: list[str] = []
    original = env.snapshot

    def watched() -> Any:
        manager = original()

        class Probe:
            def __enter__(self) -> None:
                manager.__enter__()
                with connection.cursor() as cursor:
                    cursor.execute("SHOW transaction_read_only")
                    read_only = str(cursor.fetchone()[0])
                seen.append(f"{env.isolation_level()}, read only {read_only}")

            def __exit__(self, *exc: Any) -> Any:
                return manager.__exit__(*exc)

        return Probe()

    monkeypatch.setattr(registry, "snapshot", watched)
    reports = registry.run_many(authority, jobs)
    assert len(reports) == len(jobs) and seen == ["repeatable read, read only on"]
    response = exports.export_csv(
        authority,
        registry.REGISTRY["cash-flow"],
        Params(as_of=date(2026, 11, 10), start=date(2026, 11, 1), page_size=exports.ROW_CAP + 1),
        "syn-request",
    )
    assert response.status_code == 200
