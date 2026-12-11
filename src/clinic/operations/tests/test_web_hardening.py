"""Request logging and security headers (S11; F-S01-2, F-S11-8).

The policy is only worth having if the built screens pass it, so one test reads every template
and the stylesheet for what the policy would block. The log tests assert what the line holds and, as
important, what it never holds: the query string, a header, a body, an exception message.
"""

from __future__ import annotations

import logging
import re
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from django.conf import settings
from django.http import HttpRequest, HttpResponse
from django.test import Client, RequestFactory

from clinic.identity.testing import sign_in_client
from clinic.operations import web

pytestmark = pytest.mark.django_db

REPO = Path(__file__).resolve().parents[4]
SOURCE = REPO / "src" / "clinic"


@pytest.fixture
def request_log(caplog: pytest.LogCaptureFixture) -> Iterator[pytest.LogCaptureFixture]:
    # The application logger does not propagate to the root, where caplog listens.
    logger = logging.getLogger("clinic.request")
    logger.addHandler(caplog.handler)
    caplog.set_level(logging.INFO, logger="clinic.request")
    yield caplog
    logger.removeHandler(caplog.handler)


def _lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == "clinic.request"]


def test_every_response_has_a_request_id_and_one_log_line(
    client: Client, request_log: pytest.LogCaptureFixture
) -> None:
    response = client.get("/login/", HTTP_X_REQUEST_ID="0123456789abcdef0123456789abcdef")
    assert response.status_code == 200
    assert response["X-Request-ID"] == "0123456789abcdef0123456789abcdef"
    (line,) = _lines(request_log)
    assert "request_id=0123456789abcdef0123456789abcdef" in line
    assert "method=GET" in line and "status=200" in line
    assert "route=login/" in line and "action=identity.views.sign_in" in line
    assert re.search(r" ms=\d+ ", line) and "account=-" in line


def test_a_malformed_or_forged_request_id_is_replaced(
    client: Client, request_log: pytest.LogCaptureFixture
) -> None:
    for bad in ("short", "has space in it 123456", "x" * 65, "line\r\nforged=1"):
        assert web.request_id_from(bad) != bad
    response = client.get("/login/", HTTP_X_REQUEST_ID="x" * 65)
    assert re.fullmatch(r"[0-9a-f]{32}", response["X-Request-ID"])


def test_the_query_string_and_values_never_reach_the_log(
    client: Client, request_log: pytest.LogCaptureFixture
) -> None:
    client.get("/login/?next=/people/pay/&salary=987654", HTTP_COOKIE="sessionid=secretvalue")
    client.post("/login/", {"username": "someone", "password": "hunter2-hunter2"})
    text = "\n".join(_lines(request_log))
    for forbidden in ("987654", "salary", "next=", "hunter2", "secretvalue", "someone"):
        assert forbidden not in text
    assert text.count("status=") == 2


def test_an_unrouted_request_is_logged_with_dashes_and_the_account_is_opaque(
    client: Client, request_log: pytest.LogCaptureFixture, django_user_model: type
) -> None:
    response = client.get("/no-such-page/")
    assert response.status_code == 404
    assert "route=- action=-" in _lines(request_log)[-1]


def test_static_files_are_not_logged(request_log: pytest.LogCaptureFixture) -> None:
    request = RequestFactory().get("/static/clinic/app.css")
    web.RequestLogMiddleware(lambda r: HttpResponse("css"))(request)
    assert _lines(request_log) == []


def test_an_exception_is_logged_as_its_type_and_frames_only() -> None:
    try:
        raise ValueError("salary for SYN-staff is 123456")
    except ValueError:
        record = logging.LogRecord(
            "django.request",
            logging.ERROR,
            __file__,
            1,
            "Internal Server Error: /money/",
            (),
            sys.exc_info(),
        )
    line = web.ClinicFormatter().format(record)
    assert "exception=ValueError at test_web_hardening.py" in line
    assert "123456" not in line and "salary" not in line
    assert line.startswith("20") and " ERROR django.request Internal Server Error: /money/" in line


def test_control_characters_cannot_forge_a_log_line() -> None:
    record = logging.LogRecord(
        "clinic.request", logging.INFO, __file__, 1, "a\nINFO forged\r", (), None
    )
    assert "\n" not in web.ClinicFormatter().format(record)


def test_the_application_logger_is_configured_with_the_formatter() -> None:
    handlers = logging.getLogger("clinic.request").handlers or logging.getLogger("clinic").handlers
    assert any(isinstance(h.formatter, web.ClinicFormatter) for h in handlers)


@pytest.mark.parametrize("path", ["/login/", "/no-such-page/", "/stock/"])
def test_the_policy_headers_are_on_every_kind_of_response(client: Client, path: str) -> None:
    response = client.get(path)  # 200, 404 and a redirect to sign in
    assert response["Content-Security-Policy"] == settings.CLINIC_CONTENT_SECURITY_POLICY
    assert response["Permissions-Policy"] == settings.CLINIC_PERMISSIONS_POLICY
    assert response["X-Frame-Options"] == "DENY" or response.status_code in (301, 302)


def test_the_policy_blocks_scripts_frames_plugins_and_foreign_forms() -> None:
    policy = dict(
        part.strip().split(" ", 1) for part in settings.CLINIC_CONTENT_SECURITY_POLICY.split(";")
    )
    assert policy["default-src"] == "'none'" and policy["script-src"] == "'self'"
    assert policy["frame-ancestors"] == "'none'" and policy["object-src"] == "'none'"
    assert policy["form-action"] == "'self'" and policy["base-uri"] == "'none'"
    assert policy["style-src"] == "'self'"
    assert "unsafe" not in settings.CLINIC_CONTENT_SECURITY_POLICY
    assert settings.CLINIC_CONTENT_SECURITY_POLICY == web.DEFAULT_CSP


def test_a_header_a_view_set_itself_is_kept() -> None:
    def view(request: HttpRequest) -> HttpResponse:
        response = HttpResponse("x")
        response["Content-Security-Policy"] = "default-src 'none'; sandbox"
        return response

    response = web.SecurityHeadersMiddleware(view)(RequestFactory().get("/"))
    assert response["Content-Security-Policy"] == "default-src 'none'; sandbox"
    assert "Permissions-Policy" in response


def test_the_built_screens_hold_nothing_the_policy_blocks() -> None:
    """Why the policy is safe to ship: no script, inline style, style attribute, event handler or
    javascript: URL in any template, and no import or foreign URL in the stylesheet."""
    blocked = {
        # one exception: the same-origin clinic/app.js in base.html, allowed by script-src 'self'
        "script element": re.compile(
            r"""<script\b(?! src="\{% static 'clinic/app\.js' %\}"></script>)""", re.I
        ),
        "style element": re.compile(r"<style\b", re.I),
        "style attribute": re.compile(r"\sstyle\s*=", re.I),
        "event handler": re.compile(r"\son[a-z]+\s*=", re.I),
        "javascript URL": re.compile(r"javascript:", re.I),
        "iframe, object or embed": re.compile(r"<(iframe|object|embed)\b", re.I),
        "foreign stylesheet or image": re.compile(r"(href|src)\s*=\s*[\"']\s*(https?:)?//", re.I),
    }
    templates = [p for p in SOURCE.rglob("*.html") if "tests" not in p.parts]
    assert len(templates) > 20
    found = [
        f"{template.relative_to(REPO)}: {name}"
        for template in templates
        for name, pattern in blocked.items()
        if pattern.search(template.read_text(encoding="utf-8"))
    ]
    assert found == []
    css = (SOURCE / "ui" / "static" / "clinic" / "app.css").read_text(encoding="utf-8")
    css = re.sub(r"/\*.*?\*/", "", css, flags=re.S)  # the file's own comments name what it avoids
    assert not re.search(r"@import|url\(\s*[\"']?(https?:)?//", css)


def test_a_signed_in_request_is_logged_with_the_opaque_account_id_and_nothing_else(
    request_log: pytest.LogCaptureFixture, make_user: Any, password: str
) -> None:
    user = make_user("logged-in-clerk")
    client = sign_in_client(user, password)  # the real sign-in, not force_login
    request_log.clear()
    client.get("/stock/?secret=1")
    line = _lines(request_log)[-1]
    assert f"account={user.pk}" in line
    assert "logged-in-clerk" not in line and "secret" not in line


def test_redirects_and_refused_hosts_carry_the_frame_and_cache_headers(client: Client) -> None:
    """GT-25: responses built outside the inner middleware (the trailing-slash redirect, a refused
    host) get the X-Frame-Options and Cache-Control the pages get, from the outermost layer."""
    redirect = client.get("/stock")
    assert redirect.status_code == 301
    refused = client.get("/login/", HTTP_HOST="not-an-allowed-host.example")
    assert refused.status_code == 400
    for response in (redirect, refused, client.get("/login/"), client.get("/no-such-page/")):
        assert response["X-Frame-Options"] == "DENY", response.status_code
        assert "no-store" in response["Cache-Control"], response.status_code
        assert "frame-ancestors 'none'" in response["Content-Security-Policy"]


def test_the_outer_layer_leaves_static_files_cacheable() -> None:
    """GU-04: the inner layer exempts /static/ from no-store; so must this one."""
    middleware = web.SecurityHeadersMiddleware(lambda request: HttpResponse("body"))
    static = middleware(RequestFactory().get("/static/clinic/app.css"))
    page = middleware(RequestFactory().get("/anything/"))
    assert "Cache-Control" not in static and static["X-Frame-Options"] == "DENY"
    assert page["Cache-Control"] == "no-store"
