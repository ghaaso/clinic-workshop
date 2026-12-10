"""The metric registry: which metrics exist, who may read each, how each is built.

A metric is a pure read: ``build`` receives the viewer, the parsed parameters, the metric and
the time the snapshot began, and returns a ``Report``. ``run`` and ``run_many`` open the one
database snapshot a report (or a dashboard of several) reads, check the viewer's capabilities
first and refuse with FORBIDDEN otherwise. There is no cache and no stored result.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from typing import Final

from clinic.identity.permissions import Authority
from clinic.reporting.envelope import Param, Params, Report, snapshot
from clinic.shared import clock
from clinic.shared.errors import ClinicError, ErrorCode

# Capabilities that bear on what a report shows the viewer; the envelope lists the ones held.
SCOPE_CAPABILITIES: Final = (
    "report.stock",
    "report.finance",
    "audit.read",
    "cash.full",
    "payroll.read",
    "data.export",
)

Build = Callable[[Authority, Params, "Metric", object], Report]


@dataclass(frozen=True, slots=True)
class Metric:
    key: str  # the address slug: /reports/<key>/
    title: str
    group: str  # review, stock, purchasing or money (the four overview categories)
    needs: tuple[tuple[str, ...], ...]  # any one alternative, each all-of
    version: str
    basis: str  # the contract's "exact basis"
    display_rule: str  # the contract's "important display rule"
    build: Build
    params: tuple[Param, ...] = ()
    historic: bool = True  # False: a current-state list that cannot be shown as of a past date
    flow: bool = False  # a period metric: its interval is [from, as_of + 1 day)
    transactions: bool = False  # whether the figures drill to a list of included documents
    exportable: bool = True


REGISTRY: dict[str, Metric] = {}


def register(metric: Metric) -> Metric:
    if metric.key in REGISTRY:
        raise ValueError(f"Metric {metric.key!r} is registered twice.")
    REGISTRY[metric.key] = metric
    return metric


def get(key: str) -> Metric | None:
    _load()
    return REGISTRY.get(key)


def _load() -> None:
    import clinic.reporting.metrics  # noqa: F401  (registers the metrics)


def may_read(authority: Authority, metric: Metric) -> bool:
    return authority.authenticated and any(authority.has(*names) for names in metric.needs)


def require(authority: Authority, metric: Metric) -> None:
    if not authority.authenticated:
        raise ClinicError(ErrorCode.AUTH_EXPIRED, "Sign in again to continue.")
    if not may_read(authority, metric):
        raise ClinicError(
            ErrorCode.FORBIDDEN,
            "You cannot perform or view this.",
            suggested_next_action="Ask the person who manages access.",
        )


def scope_of(authority: Authority) -> list[str]:
    return [name for name in SCOPE_CAPABILITIES if authority.has(name)]


def readable(authority: Authority, group: str | None = None) -> list[Metric]:
    _load()
    return [
        metric
        for metric in REGISTRY.values()
        if (group is None or metric.group == group) and may_read(authority, metric)
    ]


def run(authority: Authority, metric: Metric, params: Params) -> Report:
    """One report in its own snapshot."""
    require(authority, metric)
    return run_many(authority, [(metric, params)])[0]


# Which capabilities open each screen a report row or link points at (longest prefix wins). A
# link the viewer could not open is dropped from the report, so no page offers a click that ends
# in a refusal; an address not listed here is dropped too (deny by default). Links into History
# are already filtered by what History would show, and links to other reports are the viewer's own.
OPENS: Final = (
    ("/purchases/awaiting-verification/", (("receipt.verify",),)),
    ("/purchases/not-supplied/", (("order.line.update",),)),
    (
        "/purchases/",
        (
            ("purchase.request",),
            ("receipt.create",),
            ("receipt.post",),
            ("receipt.verify",),
            ("supplier.read",),
        ),
    ),
    ("/suppliers/", (("supplier.read",),)),
    ("/issue/pending/", (("issue.create",), ("reference.record",))),
    ("/stock/returns/", (("stock.read",),)),
    ("/stock/adjust/", (("stock.adjust",),)),
    ("/stock/reorder/", (("stock.read", "purchase.request"),)),
    ("/counts/periods/", (("reconciliation.review",),)),
    ("/counts/", (("count.capture",),)),
    ("/cases/", (("case.notify",), ("case.close",))),
    ("/money/expense/", (("expense.post",),)),
    ("/money/receipt/", (("money.receive",),)),
    ("/money/cash-close/", (("cash.close",),)),
    ("/money/", (("money.pay",), ("expense.post",), ("money.receive",), ("cash.close",))),
    ("/pay/", (("payroll.read",),)),
)


def openable(authority: Authority, url: str) -> bool:
    """Whether the viewer may open the screen at ``url`` (an internal address)."""
    path = url.split("?", 1)[0]
    if path.startswith("/reports/"):  # a report the viewer may not read answers FORBIDDEN (G09-04)
        target = get(path.removeprefix("/reports/").strip("/"))
        return target is not None and may_read(authority, target)
    if path.startswith("/overview/"):
        part = path.removeprefix("/overview/").strip("/")
        needs = {"money": ("report.finance",), "stock": ("report.stock",),
                 "purchasing": ("report.stock",)}.get(part)  # fmt: skip
        if needs is not None:
            return authority.has(*needs)
        return authority.has("report.stock") or authority.has("report.finance")
    if path.startswith("/history/export/"):
        return authority.has("data.export")
    if path.startswith("/history/"):  # document links come from visible_documents already
        return True
    for prefix, alternatives in sorted(OPENS, key=lambda entry: -len(entry[0])):
        if path.startswith(prefix):
            return any(authority.has(*names) for names in alternatives)
    return False


def _scrub_links(authority: Authority, report: Report) -> Report:
    report.rows = [
        row if not row.link or openable(authority, row.link) else replace(row, link="")
        for row in report.rows
    ]
    report.detail_links = [
        (label, url) for label, url in report.detail_links if openable(authority, url)
    ]
    report.figures = [
        figure if not figure.link or openable(authority, figure.link) else replace(figure, link="")
        for figure in report.figures
    ]
    return report


def run_many(authority: Authority, jobs: Iterable[tuple[Metric, Params]]) -> list[Report]:
    """Several reports from ONE snapshot (a dashboard): every query of every report sees the
    same committed state, and every report carries the same ``generated_at``."""
    jobs = list(jobs)
    for metric, _ in jobs:
        require(authority, metric)
    with snapshot():
        started = clock.now()
        return [
            _scrub_links(authority, metric.build(authority, params, metric, started))
            for metric, params in jobs
        ]
