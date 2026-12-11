"""Request logging and response security headers (S11; operations-and-costs.md, "Security and
privacy design": logs hold request IDs, action codes, status and timing, not request bodies,
passwords, tokens, salary values or file contents; CSP and frame restrictions).

- :class:`RequestLogMiddleware` (outermost) gives every request an id (the proxy's
  ``X-Request-ID`` when it is well formed, otherwise a new one), echoes it in the response and
  writes ONE line when the response is ready: id, method, route pattern, action code (the view's
  dotted name), status, milliseconds, response size and the opaque account id. It never logs the
  query string, the path's parameter values (the route pattern stands for them), a header, a body
  or an exception message.
- :class:`ClinicFormatter` renders log records on one line and renders an exception as its type
  and the frames it passed through (file, line, function), never its message or its local
  values: an exception message can carry the very figure a screen was about to show.
- :class:`SecurityHeadersMiddleware` adds ``Content-Security-Policy`` and ``Permissions-Policy``
  to every response, redirects and error pages included (it sits outside Django's security
  middleware), unless a view has already set its own.

The policy suits the built screens: no script, no inline style and one same-origin stylesheet
(operations/tests/test_web_hardening.py scans every template for anything the policy would block).
"""

from __future__ import annotations

import logging
import re
import time
import traceback
import uuid
from collections.abc import Callable
from pathlib import PurePosixPath
from types import TracebackType
from typing import Final

from django.conf import settings
from django.http import HttpRequest, HttpResponse

LOGGER: Final = logging.getLogger("clinic.request")
_ID: Final = re.compile(r"[A-Za-z0-9_-]{8,64}")
_CONTROL: Final = re.compile(r"[\x00-\x1f\x7f]")

DEFAULT_CSP: Final = (
    "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; form-action 'self'; "
    "frame-ancestors 'none'; base-uri 'none'; object-src 'none'"
)
DEFAULT_PERMISSIONS_POLICY: Final = (
    "accelerometer=(), camera=(), geolocation=(), gyroscope=(), magnetometer=(), "
    "microphone=(), payment=(), usb=()"
)


def request_id_from(header: str | None) -> str:
    """The proxy's request id if it is 8 to 64 URL-safe characters, otherwise a fresh one."""
    if header and _ID.fullmatch(header):
        return header
    return uuid.uuid4().hex


def action_code(request: HttpRequest) -> str:
    """The view's dotted name without the package prefix, or ``-`` when no route matched."""
    match = getattr(request, "resolver_match", None)
    if match is None:
        return "-"
    function = getattr(match.func, "view_class", match.func)
    name = f"{getattr(function, '__module__', '?')}.{getattr(function, '__qualname__', '?')}"
    return name.removeprefix("clinic.")


def _account(request: HttpRequest) -> str:
    """The opaque account id from the session, without a database lookup of its own."""
    try:
        session = getattr(request, "session", None)
        value = session.get("_auth_user_id") if session is not None else None
    except Exception:  # logging must never fail a request
        return "-"
    return _CONTROL.sub("", str(value)) if value else "-"


class RequestLogMiddleware:
    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        request_id = request_id_from(request.META.get("HTTP_X_REQUEST_ID"))
        request.request_id = request_id  # type: ignore[attr-defined]
        started = time.monotonic()
        response = self.get_response(request)
        response["X-Request-ID"] = request_id
        if not request.path.startswith("/static/"):
            match = getattr(request, "resolver_match", None)
            route = getattr(match, "route", None) or "-"
            level = logging.ERROR if response.status_code >= 500 else logging.INFO
            LOGGER.log(
                level,
                "request_id=%s method=%s route=%s action=%s status=%d ms=%d bytes=%s account=%s",
                request_id,
                request.method,
                _CONTROL.sub("?", route),
                action_code(request),
                response.status_code,
                round((time.monotonic() - started) * 1000),
                response.get("Content-Length", "-"),
                _account(request),
            )
        return response


class ClinicFormatter(logging.Formatter):
    """``<UTC time> <LEVEL> <logger> <message>``; control characters in the message become spaces
    (no forged lines) and an exception is its type and frames only (no message, no locals)."""

    def formatTime(self, record: logging.LogRecord, datefmt: str | None = None) -> str:
        return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(record.created))

    def format(self, record: logging.LogRecord) -> str:
        try:
            return self._format(record)
        except (
            Exception
        ):  # a failing formatter must not make Python print the raw message and arguments
            return f"{self.formatTime(record)}Z ERROR {record.name} log line could not be formatted"

    def _format(self, record: logging.LogRecord) -> str:
        message = _CONTROL.sub(" ", record.getMessage())
        line = f"{self.formatTime(record)}Z {record.levelname} {record.name} {message}"
        if record.exc_info and record.exc_info[0] is not None:
            line += " " + self.formatException(record.exc_info)
        return line

    def formatException(
        self,
        ei: tuple[type[BaseException], BaseException, TracebackType | None]
        | tuple[None, None, None],
    ) -> str:
        kind, _error, tb = ei
        name = getattr(kind, "__qualname__", "Exception")
        frames = traceback.extract_tb(tb) if tb is not None else []
        where = " < ".join(
            f"{PurePosixPath(frame.filename.replace(chr(92), '/')).name}:"
            f"{frame.lineno} {frame.name}"
            for frame in reversed(frames[-6:])
        )
        return f"exception={name} at {where or '-'}"


class SecurityHeadersMiddleware:
    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        response = self.get_response(request)
        if "Content-Security-Policy" not in response:
            response["Content-Security-Policy"] = getattr(
                settings, "CLINIC_CONTENT_SECURITY_POLICY", DEFAULT_CSP
            )
        if "Permissions-Policy" not in response:
            response["Permissions-Policy"] = getattr(
                settings, "CLINIC_PERMISSIONS_POLICY", DEFAULT_PERMISSIONS_POLICY
            )
        # This layer sees every response, also those built outside the inner middleware (the
        # trailing-slash redirect, the HTTPS redirect, a refused host) that would lack them (GT-25).
        if "X-Frame-Options" not in response:
            response["X-Frame-Options"] = "DENY"
        # static files stay cacheable (the inner layer, clinic.ui.middleware, exempts them too)
        if "Cache-Control" not in response and not request.path.startswith("/static/"):
            response["Cache-Control"] = "no-store"
        return response
