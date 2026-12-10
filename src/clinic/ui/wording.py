"""Sentences the screens share, so a refusal reads the same wherever it appears."""

from __future__ import annotations


def no_access(what: str, capability: str) -> str:
    """The reason an action is unavailable to someone whose grants do not include it: the plain
    meaning first, the capability only as a trailing reference for the maintainer
    (``Your access does not include receiving deliveries (receipt.create).``)."""
    return f"Your access does not include {what} ({capability})."
