"""Fixtures for the S03 purchasing tests."""

from clinic.operations.testing import committed_db
from clinic.purchasing.testing import (
    doctor,
    documents_root,
    pharmacy,
    receiver,
    requester,
    staff,
    supplier,
)

__all__ = [
    "committed_db",
    "doctor",
    "documents_root",
    "pharmacy",
    "receiver",
    "requester",
    "staff",
    "supplier",
]
