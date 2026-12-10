"""Named checkpoints inside posting commands, for fault injection and race tests (T13).

The kernel and the ledgers call ``checkpoint("after_movements")`` and similar after each group
of writes. In production nothing is installed and a checkpoint does nothing. A test installs a
hook with ``inject`` to raise at a chosen checkpoint (proving the whole command rolls back) or
to pause there while a second database connection runs (proving a lock is held). The hook lives
in a context variable, so it applies only to the thread that installed it.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar

Hook = Callable[[str], None]

_hook: ContextVar[Hook | None] = ContextVar("clinic_fault_hook", default=None)


def checkpoint(name: str) -> None:
    hook = _hook.get()
    if hook is not None:
        hook(name)


@contextmanager
def inject(hook: Hook) -> Iterator[None]:
    token = _hook.set(hook)
    try:
        yield
    finally:
        _hook.reset(token)


class InjectedFault(Exception):
    """Raised by tests at a checkpoint; never raised by application code."""


def fail_at(name: str) -> Hook:
    """A hook that raises InjectedFault at checkpoint ``name``."""

    def hook(reached: str) -> None:
        if reached == name:
            raise InjectedFault(name)

    return hook
