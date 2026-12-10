"""The single source of "now" for application code, so tests can set the time.

Stored timestamps are always timezone-aware UTC. Code that decides eligibility, expiry or
sessions calls ``now()`` (or accepts an ``at`` argument defaulting to it) rather than reading
the system clock directly.
"""

from __future__ import annotations

from datetime import date, datetime

from django.utils import timezone


def now() -> datetime:
    return timezone.now()


def local_date() -> date:
    """Today's date in the clinic's configured zone (business dates are local, stamps UTC)."""
    return timezone.localdate(now())
