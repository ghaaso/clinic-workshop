"""Fixtures for the S09 tests: viewers, signed-in clients and synthetic worlds."""

from clinic.finance.supplier_testing import supplier_world
from clinic.operations.testing import committed_db
from clinic.reconciliation.testing import count_world, period_world
from clinic.reporting.testing import client_for, stock_world, viewer

__all__ = [
    "client_for",
    "committed_db",
    "count_world",
    "period_world",
    "stock_world",
    "supplier_world",
    "viewer",
]
