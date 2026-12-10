"""Per-request identity: builds ``request.authority`` and enforces the session rules.

- a session ends when the account's session generation has moved (leaver, MFA reset, password
  reset or change) or the account is no longer active;
- a person with MFA must pass it before anything else; a person whose privileged access needs
  MFA must enrol; a person with a temporary password must choose their own first.
"""

from __future__ import annotations

from collections.abc import Callable

from django.conf import settings
from django.contrib.auth import logout
from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect

from clinic.identity import permissions
from clinic.identity.models import User
from clinic.identity.permissions import Authority, holds_privileged
from clinic.shared import clock


class SessionGuardMiddleware:
    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        user = request.user if request.user.is_authenticated else None
        authority = Authority(None)
        if user is not None:
            if not isinstance(user, User):  # pragma: no cover - AUTH_USER_MODEL is User
                raise TypeError("Unexpected user model")
            stored = request.session.get(permissions.SESSION_GENERATION_KEY)
            started = request.session.get(permissions.SESSION_STARTED_KEY)
            now = clock.now().timestamp()
            too_old = started is None or now - float(started) > (
                settings.CLINIC_SESSION_MAX_HOURS * 3600
            )
            if stored != user.session_generation or not user.is_active or too_old:
                logout(request)
                request.authority = authority  # type: ignore[attr-defined]
                return self.get_response(request)
            verified = request.session.get(permissions.SESSION_MFA_KEY) == user.session_generation
            authority = Authority(user, mfa_verified=bool(verified), at=clock.now())
            pending = self._pending_redirect(request, user, verified)
            if pending is not None:
                request.authority = authority  # type: ignore[attr-defined]
                if permissions.wants_json(request):
                    from clinic.shared.errors import ClinicError, ErrorCode
                    from clinic.ui.responses import render_error

                    return render_error(
                        request,
                        ClinicError(ErrorCode.AUTH_EXPIRED, "Finish signing in to continue."),
                    )
                return pending
        request.authority = authority  # type: ignore[attr-defined]
        return self.get_response(request)

    @staticmethod
    def _pending_redirect(request: HttpRequest, user: User, verified: bool) -> HttpResponse | None:
        path = request.path
        if path == "/logout/" or path.startswith("/static/"):
            return None
        if user.mfa_enrolled and not verified:
            return None if path in ("/login/mfa/", "/login/recovery/") else redirect("/login/mfa/")
        if user.must_change_password:
            return None if path == "/password/change/" else redirect("/password/change/")
        if not user.mfa_enrolled and holds_privileged(user):
            return None if path.startswith("/mfa/") else redirect("/mfa/setup/")
        return None
