"""Route guard for screens one of several capability sets opens.

``requires`` (clinic.identity.permissions) needs every named capability. A screen that more than
one role opens (Purchases is open to a requester, a receiver and a supplier reader) names
alternatives, each a set that must all be held. Every alternative is guarded by the existing
``requires``, so sign-in redirects, FORBIDDEN pages and the recorded refusal are unchanged.
"""

from __future__ import annotations

from collections.abc import Callable
from functools import wraps
from typing import Any

from django.http import HttpRequest, HttpResponse

from clinic.identity.permissions import requires

View = Callable[..., HttpResponse]


def requires_any(*alternatives: tuple[str, ...]) -> Callable[[View], View]:
    """Open the view to anyone holding every capability of at least one alternative."""
    if not alternatives or not all(alternatives):
        raise ValueError("Name at least one alternative, each with at least one capability.")

    def decorate(view: View) -> View:
        guarded = [(names, requires(*names)(view)) for names in alternatives]

        @wraps(view)
        def wrapped(request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
            authority = request.authority  # type: ignore[attr-defined]
            if authority.authenticated:
                for names, guarded_view in guarded:
                    if authority.has(*names):
                        return guarded_view(request, *args, **kwargs)
            # Not signed in, or holding none of the sets: the first guard sends the person to
            # sign in or answers FORBIDDEN and records the refusal.
            return guarded[0][1](request, *args, **kwargs)

        return wrapped

    return decorate
