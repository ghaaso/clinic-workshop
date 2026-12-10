"""Fixtures for the S08 pay tests (synthetic people, staff records and cash accounts)."""

from clinic.finance.testing import cash_world
from clinic.imports.testing import import_world
from clinic.operations.testing import committed_db, world
from clinic.people.testing import pay_world

__all__ = ["cash_world", "committed_db", "import_world", "pay_world", "world"]
