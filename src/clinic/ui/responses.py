"""Error rendering: the contract's envelope for JSON, an accessible page for browsers.

A FORBIDDEN response says nothing about whether the thing exists or what it holds.
"""

from __future__ import annotations

import uuid

from django.http import HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import render

from clinic.shared.errors import ClinicError


def request_id(request: HttpRequest) -> str:
    existing = getattr(request, "_clinic_request_id", None)
    if existing is None:
        supplied = request.headers.get("X-Request-ID", "")
        existing = supplied if supplied.isascii() and 0 < len(supplied) <= 64 else uuid.uuid4().hex
        request._clinic_request_id = existing  # type: ignore[attr-defined]
    return str(existing)


def render_error(request: HttpRequest, error: ClinicError) -> HttpResponse:
    accept = request.headers.get("Accept", "")
    if request.path.startswith("/api/") or "application/json" in accept:
        return JsonResponse(
            error.to_envelope(request_id=request_id(request)), status=error.http_status
        )
    return render(
        request,
        "clinic/error.html",
        {"error": error, "request_id": request_id(request)},
        status=error.http_status,
    )
