#!/usr/bin/env python3
"""Drill (g): security probe of the clinic application under the production settings.

A PROBE, not an exploit. It sends a bounded number of ordinary, non-destructive requests to
the staging rig VM (never to anything else) and reports what the application and its reverse
proxy actually do, next to what docs/technical-plan/operations-and-costs.md ("Security and
privacy design") says they should do. There is no payload fuzzing, no authentication bypass
attempt and no brute force beyond the bounded sign-in lockout check (at most 12 wrong
passwords for one synthetic throwaway account).

Standard library only (Python 3.13). Run it through deploy/drills/g_security_probe.sh, which
turns the events this program prints into the markdown results file. Output protocol, one
event per line on stdout, fields separated by the ASCII unit separator (0x1f):

    H<US>heading        PASS<US>text      FAIL<US>text      INFO<US>text
    BLOCK<US>label<US>base64(text)        RAW<US>base64(markdown)

Progress goes to stderr. With --dry-run nothing is sent: the planned requests and VM commands
are printed (prefixed PLAN) so the script can be syntax-checked and reviewed without a VM.

Severity convention for "lacks": P1 and P2 are reported as FAIL, P3 as INFO. FAIL therefore
means "a gap against the plan or against the application's own settings", not a script error.
"""

from __future__ import annotations

import argparse
import base64
import difflib
import hashlib
import hmac
import http.client
import json
import os
import re
import secrets
import select
import shlex
import shutil
import socket
import ssl
import statistics
import struct
import subprocess
import sys
import tempfile
import time
import traceback
import uuid
import warnings
from dataclasses import dataclass, field
from urllib.parse import urlencode, urlsplit

warnings.filterwarnings(
    "ignore", category=DeprecationWarning
)  # TLS 1.0/1.1 context settings are deprecated but intended

US = "\x1f"
REDIRECTS = (301, 302, 303, 307, 308)
UA = "clinic-security-probe/1 (synthetic staging rig; contact: rig owner)"
SIGN_IN_REFUSED_FRAGMENT = (
    "not right"  # services.SIGN_IN_REFUSED: "The username or password is not right, ..."
)
LEAK_MARKERS = (
    "Traceback (most recent call last)",
    "Exception Value",
    "Using the URLconf",
    "You're seeing this error because you have DEBUG",
    "settings.py",
    "site-packages",
    "psycopg",
    "SECRET_KEY",
    "DJANGO_SETTINGS_MODULE",
    "/srv/",
    "/opt/",
    "/home/",
)
HTTP_METHODS = {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "TRACE"}

# --- the code that runs on the VM inside `clinic-manage shell -c` --------------------------------
# Each snippet defines main() and calls it; it prints marker-prefixed JSON lines only. Nothing
# secret is printed (no SECRET_KEY, no database password, no password hashes).

ENUM_SRC = r"""
def main():
    import json, re, uuid
    import django
    from django.urls import get_resolver
    from django.urls.resolvers import URLResolver, RoutePattern
    known = {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "TRACE"}

    def allowed(cb):
        cls = getattr(cb, "view_class", None)
        if cls is not None:
            return sorted(m.upper() for m in cls.http_method_names if m != "options" and hasattr(cls, m))
        found = None
        seen = set()
        stack = [cb]
        while stack:
            f = stack.pop()
            if f is None or id(f) in seen:
                continue
            seen.add(id(f))
            for cell in (getattr(f, "__closure__", None) or ()):
                try:
                    v = cell.cell_contents
                except ValueError:
                    continue
                if isinstance(v, (list, tuple, set, frozenset)) and v and all(
                    isinstance(x, str) and x in known for x in v
                ):
                    found = set(v) if found is None else found & set(v)
                elif callable(v) and not isinstance(v, type):
                    stack.append(v)
            w = getattr(f, "__wrapped__", None)
            if w is not None:
                stack.append(w)
        return sorted(found) if found is not None else None

    def conv(m):
        kind = m.group(1) or "str"
        if kind == "uuid":
            return str(uuid.uuid4())
        if kind == "int":
            return "1"
        return "x"

    out = []

    def walk(patterns, prefix):
        for p in patterns:
            route = prefix + str(p.pattern)
            if isinstance(p, URLResolver):
                walk(p.url_patterns, route)
                continue
            cb = p.callback
            is_route = isinstance(p.pattern, RoutePattern)
            sample = None
            if is_route:
                sample = "/" + re.sub(r"<(?:(\w+):)?(\w+)>", conv, route)
            else:
                plain = route.lstrip("^").rstrip("$")
                if not re.search(r"[()\[\]\\*+?{}|]", plain):
                    sample = "/" + plain
            name = getattr(cb, "__qualname__", None) or getattr(cb, "__name__", repr(cb))
            out.append({
                "pattern": route, "name": p.name or "", "callback": cb.__module__ + "." + name,
                "methods": allowed(cb), "csrf_exempt": bool(getattr(cb, "csrf_exempt", False)),
                "route_syntax": is_route, "sample": sample,
            })

    walk(get_resolver().url_patterns, "")
    print("@@VERSION@@" + json.dumps({"django": django.get_version()}))
    for o in out:
        print("@@ROUTE@@" + json.dumps(o))

main()
"""

FACTS_SRC = r"""
def main():
    import json
    from pathlib import Path
    from django.conf import settings as s
    keys = [
        "DEBUG", "ALLOWED_HOSTS", "SECURE_SSL_REDIRECT", "SECURE_PROXY_SSL_HEADER", "SECURE_HSTS_SECONDS",
        "SECURE_HSTS_INCLUDE_SUBDOMAINS", "SECURE_HSTS_PRELOAD", "SECURE_CONTENT_TYPE_NOSNIFF",
        "SECURE_REFERRER_POLICY", "SECURE_CROSS_ORIGIN_OPENER_POLICY", "X_FRAME_OPTIONS",
        "SESSION_COOKIE_SECURE", "SESSION_COOKIE_HTTPONLY", "SESSION_COOKIE_SAMESITE", "SESSION_COOKIE_AGE",
        "SESSION_COOKIE_NAME", "SESSION_SAVE_EVERY_REQUEST", "SESSION_ENGINE", "CSRF_COOKIE_SECURE",
        "CSRF_COOKIE_HTTPONLY", "CSRF_COOKIE_SAMESITE", "CSRF_COOKIE_NAME", "CSRF_TRUSTED_ORIGINS",
        "CLINIC_MAX_FAILED_SIGN_INS", "CLINIC_LOCKOUT_MINUTES", "CLINIC_SESSION_MAX_HOURS",
        "DATA_UPLOAD_MAX_MEMORY_SIZE", "TIME_ZONE", "STATIC_URL", "STATIC_ROOT", "MIDDLEWARE",
        "SILENCED_SYSTEM_CHECKS", "SETTINGS_MODULE",
    ]
    d = {}
    for k in keys:
        try:
            d[k] = getattr(s, k)
        except Exception as e:
            d[k] = "<unreadable %s>" % type(e).__name__
    d["PASSWORD_HASHER_0"] = s.PASSWORD_HASHERS[0]
    d["PASSWORD_HASHERS"] = list(s.PASSWORD_HASHERS)
    files = []
    try:
        root = Path(s.STATIC_ROOT)
        files = sorted(str(p.relative_to(root)).replace("\\", "/") for p in root.rglob("*") if p.is_file())
    except Exception as e:
        d["static_error"] = type(e).__name__
    d["static_file_count"] = len(files)
    d["static_files"] = [f for f in files if f.endswith((".css", ".js"))][:6] or files[:6]
    try:
        from django.test import RequestFactory
        from django.views.defaults import server_error
        r = server_error(RequestFactory().get("/"))
        d["server_error_view"] = {"status": r.status_code, "body": r.content.decode("utf-8", "replace")[:400]}
    except Exception as e:
        d["server_error_view"] = {"error": type(e).__name__ + ": " + str(e)[:200]}
    print("@@FACTS@@" + json.dumps(d, default=str))

main()
"""

STATE_SRC = r"""
def main():
    import json
    from clinic.identity.models import IdentityEvent, SignInThrottle, User, normalize_username
    u = User.objects.get(username_key=normalize_username("__USER__"))
    events = list(IdentityEvent.objects.filter(target_user=u).order_by("-at").values_list("action", "outcome")[:60])
    throttles = [
        {"kind": t.kind, "failures": t.failures, "blocked_until": str(t.blocked_until), "struck": t.struck}
        for t in SignInThrottle.objects.filter(target_user=u)
    ]
    print("@@STATE@@" + json.dumps({
        "throttles": throttles,
        "failed_sign_ins": u.failed_sign_ins, "failed_second_steps": u.failed_second_steps,
        "locked_until": str(u.locked_until), "is_active": u.is_active,
        "must_change_password": u.must_change_password, "hash_algorithm": u.password.split("$")[0],
        "recent_events_newest_first": events,
    }, default=str))

main()
"""

# Patterns known when this probe was written (urls.py of every module), used only if the VM
# enumeration cannot run. converters are filled the same way as on the VM.
BUILTIN_PATTERNS = [
    "",
    "login/",
    "login/mfa/",
    "login/recovery/",
    "logout/",
    "mfa/setup/",
    "password/change/",
    "people/",
    "people/new/",
    "people/<uuid:person_id>/access/",
    "people/<uuid:person_id>/cover/",
    "people/<uuid:person_id>/<slug:action>/",
    "people/grants/<uuid:grant_id>/<slug:action>/",
    "people/covers/<uuid:cover_id>/<slug:action>/",
    "stock/",
    "stock/batches/export.csv",
    "stock/items/new/",
    "stock/items/new/units/",
    "stock/items/<uuid:item_id>/",
    "stock/items/<uuid:item_id>/edit/identity/",
    "stock/items/<uuid:item_id>/edit/units/",
    "stock/items/<uuid:item_id>/details/",
    "stock/items/<uuid:item_id>/packs/new/",
    "stock/items/<uuid:item_id>/batches/new/",
    "settings/",
    "settings/clinic/",
    "history/",
    "history/<uuid:document_id>/",
    "operations/<str:key>/",
    "stock/reorder/",
    "purchases/",
    "purchases/request/",
    "purchases/requests/<uuid:order_id>/",
    "purchases/requests/<uuid:order_id>/<slug:step>/",
    "purchases/receive/",
    "purchases/receive/<uuid:check_id>/2/",
    "purchases/receive/<uuid:check_id>/2/<uuid:line_id>/",
    "purchases/receive/<uuid:check_id>/3/<uuid:line_id>/",
    "purchases/receive/<uuid:check_id>/4/",
    "purchases/awaiting-verification/",
    "purchases/awaiting-verification/<uuid:check_id>/",
    "purchases/attachments/<uuid:attachment_id>/",
    "purchases/not-supplied/",
    "purchases/not-supplied/<uuid:line_id>/",
    "suppliers/new/",
    "suppliers/<uuid:supplier_id>/",
    "suppliers/<uuid:supplier_id>/schedule/",
    "money/",
    "money/expense/",
    "money/receipt/",
    "money/transfer/",
    "money/cash-close/",
    "money/reconciliation/",
    "covers/",
]


# --- reporting -----------------------------------------------------------------------------------


def prog(msg: str) -> None:
    print(f"[probe] {msg}", file=sys.stderr, flush=True)


class Reporter:
    def __init__(self, dry: bool) -> None:
        self.dry = dry
        self.lacks: list[dict[str, str]] = []
        self.not_run: list[str] = []

    def _emit(self, kind: str, *fields: str) -> None:
        clean = [re.sub(r"[\x1f\t\r\n]+", " ", str(f)) for f in fields]
        print(kind + US + US.join(clean), flush=True)

    def h(self, text: str) -> None:
        prog(f"== {text}")
        if self.dry:
            print(f"== {text}", flush=True)
        else:
            self._emit("H", text)

    def ok(self, msg: str) -> None:
        if not self.dry:
            self._emit("PASS", msg)

    def bad(self, msg: str) -> None:
        if not self.dry:
            self._emit("FAIL", msg)

    def note(self, msg: str) -> None:
        if not self.dry:
            self._emit("INFO", msg)

    def check(self, cond: bool, good: str, bad: str) -> bool:
        (self.ok if cond else self.bad)(good if cond else bad)
        return cond

    def block(self, label: str, text: str) -> None:
        text = re.sub(
            r"\b(csrftoken|sessionid)=[^;\s]+", r"\1=<redacted>", text
        )  # GS-23: no token value in evidence
        if not self.dry:
            self._emit(
                "BLOCK", label, base64.b64encode(text.encode("utf-8", "replace")).decode("ascii")
            )

    def raw(self, markdown: str) -> None:
        if not self.dry:
            self._emit("RAW", base64.b64encode(markdown.encode("utf-8", "replace")).decode("ascii"))

    def skipped(self, what: str) -> None:
        self.not_run.append(what)
        self.note(f"NOT RUN: {what}")

    def lack(
        self,
        control: str,
        expected: str,
        observed: str,
        severity: str,
        *,
        source: str = "",
        where: str = "",
    ) -> None:
        """Register a gap. P1/P2 are FAIL lines; P3 is an INFO line. One table row per control; a
        second sighting of the same control only adds where it was seen (or a different observation)."""
        for r in self.lacks:
            if r["control"] == control:
                if where and where not in r["where"].split("; "):
                    r["where"] = (r["where"] + "; " + where) if r["where"] else where
                elif not where and observed not in r["observed"]:
                    r["observed"] += f"; also: {observed}"
                return
        self.lacks.append(
            {
                "control": control,
                "expected": expected,
                "observed": observed,
                "severity": severity,
                "source": source,
                "where": where,
            }
        )
        line = f"LACKS ({severity}) {control}: expected {expected}; observed {observed}" + (
            f" [seen on {where}]" if where else ""
        )
        (self.bad if severity in ("P1", "P2") else self.note)(line)


# --- HTTP client ---------------------------------------------------------------------------------


@dataclass
class Cfg:
    scheme: str
    host: str
    port: int
    host_header: str
    sni: str | None
    timeout: float
    delay: float
    dry: bool
    ctx: ssl.SSLContext | None

    @property
    def origin(self) -> str:
        return f"{self.scheme}://{self.host_header}"


class Resp:
    def __init__(
        self,
        status: int = 0,
        reason: str = "",
        headers: list[tuple[str, str]] | None = None,
        body: bytes = b"",
        elapsed: float = 0.0,
        error: str | None = None,
        url: str = "",
    ) -> None:
        self.status = status
        self.reason = reason
        self.headers = headers or []
        self.body = body
        self.elapsed = elapsed
        self.error = error
        self.url = url
        self.chain: list[Resp] = [self]
        self.cookies: list[dict[str, object]] = []

    def header(self, name: str) -> str | None:
        n = name.lower()
        for k, v in self.headers:
            if k.lower() == n:
                return v
        return None

    def header_all(self, name: str) -> list[str]:
        n = name.lower()
        return [v for k, v in self.headers if k.lower() == n]

    @property
    def text(self) -> str:
        return self.body.decode("utf-8", "replace")

    @property
    def location_path(self) -> str:
        loc = self.header("Location")
        return urlsplit(loc).path if loc else ""

    def short(self) -> str:
        if self.error:
            return f"ERR({self.error[:60]})"
        loc = self.header("Location")
        return f"{self.status}" + (f" -> {loc}" if loc else "")


class _TlsConn(http.client.HTTPSConnection):
    sni: str | None = None

    def connect(self) -> None:
        http.client.HTTPConnection.connect(self)
        self.sock = self._context.wrap_socket(self.sock, server_hostname=self.sni or self.host)  # type: ignore[attr-defined]


def parse_set_cookie(raw: str) -> dict[str, object]:
    parts = [p.strip() for p in raw.split(";")]
    name, _, value = parts[0].partition("=")
    attrs: dict[str, str] = {}
    flags: set[str] = set()
    for p in parts[1:]:
        k, _, v = p.partition("=")
        k = k.strip().lower()
        if k in ("secure", "httponly"):
            flags.add(k)
        else:
            attrs[k] = v.strip()
    return {
        "name": name.strip(),
        "value": value,
        "secure": "secure" in flags,
        "httponly": "httponly" in flags,
        "samesite": attrs.get("samesite"),
        "path": attrs.get("path"),
        "domain": attrs.get("domain"),
        "max_age": attrs.get("max-age"),
        "expires": attrs.get("expires"),
        "raw": raw,
    }


def csrf_token(html: str) -> str | None:
    m = re.search(
        r'name=["\']csrfmiddlewaretoken["\'][^>]*?value=["\']([^"\']+)["\']', html
    ) or re.search(r'value=["\']([^"\']+)["\'][^>]*?name=["\']csrfmiddlewaretoken["\']', html)
    return m.group(1) if m else None


def is_login_page(r: Resp) -> bool:
    t = r.text
    return r.status == 200 and 'name="username"' in t and 'name="password"' in t


def scan_markers(r: Resp) -> list[str]:
    t = r.text
    return [m for m in LEAK_MARKERS if m in t]


class Client:
    """One cookie jar, one connection per request (Connection: close). Never follows a redirect
    off the host being probed."""

    consecutive_errors = 0  # class-wide: abort the run when the VM stops answering

    def __init__(self, cfg: Cfg, label: str = "client") -> None:
        self.cfg = cfg
        self.label = label
        self.jar: dict[str, str] = {}
        self.seen_cookies: dict[str, dict[str, object]] = {}
        self.count = 0

    # ---- plumbing
    def _conn(self) -> http.client.HTTPConnection:
        c = self.cfg
        if c.scheme == "https":
            conn = _TlsConn(c.host, c.port, timeout=c.timeout, context=c.ctx)
            conn.sni = c.sni
            return conn
        return http.client.HTTPConnection(c.host, c.port, timeout=c.timeout)

    def _headers(
        self, headers: dict[str, str] | None, cookies: bool, extra: dict[str, str] | None
    ) -> dict[str, str]:
        h = {
            "Host": self.cfg.host_header,
            "User-Agent": UA,
            "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.5",
            "Accept-Encoding": "identity",
            "Connection": "close",
        }
        h.update(headers or {})
        jar = dict(self.jar) if cookies else {}
        jar.update(extra or {})
        if jar and "Cookie" not in h:
            h["Cookie"] = "; ".join(f"{k}={v}" for k, v in jar.items())
        return h

    def _absorb(self, resp: Resp) -> None:
        for raw in resp.header_all("Set-Cookie"):
            c = parse_set_cookie(raw)
            resp.cookies.append(c)
            self.seen_cookies[str(c["name"])] = c
            gone = c["value"] == "" or (
                c["max_age"] is not None
                and str(c["max_age"]).lstrip("-").isdigit()
                and int(str(c["max_age"])) <= 0
            )
            if gone:
                self.jar.pop(str(c["name"]), None)
            else:
                self.jar[str(c["name"])] = str(c["value"])

    def same_host_path(self, location: str | None) -> str | None:
        if not location:
            return None
        u = urlsplit(location)
        if (
            u.netloc
            and u.netloc != self.cfg.host_header
            and u.netloc != f"{self.cfg.host}:{self.cfg.port}"
            and u.netloc != self.cfg.host
        ):
            return None
        return (u.path or "/") + (f"?{u.query}" if u.query else "")

    def _once(
        self,
        method: str,
        path: str,
        headers: dict[str, str] | None,
        body: bytes | None,
        cookies: bool,
        extra: dict[str, str] | None,
        note: str,
    ) -> Resp:
        url = f"{self.cfg.scheme}://{self.cfg.host_header}{path}"
        if self.cfg.dry:
            has_c = (
                "session cookies"
                if cookies
                else ("cookies: " + ",".join(extra) if extra else "no cookies")
            )
            print(
                f"PLAN\t[{self.label}] {method} {url} ({has_c}, body={len(body) if body else 0}B){' # ' + note if note else ''}",
                flush=True,
            )
            fake = Resp(
                200,
                "OK",
                [("Content-Type", "text/html")],
                b'<input type="hidden" name="csrfmiddlewaretoken" value="DRYRUN">',
                0.0,
                None,
                url,
            )
            return fake
        h = self._headers(headers, cookies, extra)
        if body is not None and "Content-Length" not in h:
            h["Content-Length"] = str(len(body))
        attempts = 3 if method in ("GET", "HEAD", "OPTIONS") else 1
        last_err = ""
        for attempt in range(attempts):
            conn = self._conn()
            t0 = time.perf_counter()
            try:
                conn.request(method, path, body=body, headers=h)
                r = conn.getresponse()
                data = r.read(2_000_000)
                resp = Resp(
                    r.status, r.reason, r.getheaders(), data, time.perf_counter() - t0, None, url
                )
                Client.consecutive_errors = 0
                self.count += 1
                self._absorb(resp)
                time.sleep(self.cfg.delay)
                return resp
            except (OSError, http.client.HTTPException, ssl.SSLError) as e:  # transient or refused
                last_err = f"{type(e).__name__}: {e}"
                time.sleep(0.5 * (attempt + 1))
            finally:
                try:
                    conn.close()
                except Exception:
                    pass
        Client.consecutive_errors += 1
        if Client.consecutive_errors >= 10:
            raise Unreachable(
                f"{Client.consecutive_errors} consecutive network errors; last: {last_err}"
            )
        return Resp(0, "", [], b"", 0.0, last_err, url)

    # ---- public
    def request(
        self,
        method: str,
        path: str,
        *,
        headers: dict[str, str] | None = None,
        body: bytes | None = None,
        cookies: bool = True,
        extra_cookies: dict[str, str] | None = None,
        follow: int = 0,
        note: str = "",
    ) -> Resp:
        chain: list[Resp] = []
        hdrs = dict(headers or {})
        for hop in range(follow + 1):
            r = self._once(
                method, path, hdrs, body, cookies, extra_cookies if hop == 0 else None, note
            )
            chain.append(r)
            if hop < follow and r.status in REDIRECTS and not self.cfg.dry:
                nxt = self.same_host_path(r.header("Location"))
                if nxt is None:
                    break
                method, path, body = "GET", nxt, None
                hdrs = {
                    k: v
                    for k, v in hdrs.items()
                    if k.lower() not in ("content-type", "content-length", "origin")
                }
                continue
            break
        last = chain[-1]
        last.chain = chain
        return last

    def get(self, path: str, **kw: object) -> Resp:
        return self.request("GET", path, **kw)  # type: ignore[arg-type]

    def post_form(
        self,
        path: str,
        data: dict[str, str],
        *,
        token: str | None = None,
        token_in_body: bool = True,
        origin: str | None = "same",
        headers: dict[str, str] | None = None,
        cookies: bool = True,
        extra_cookies: dict[str, str] | None = None,
        follow: int = 0,
        note: str = "",
    ) -> Resp:
        d = dict(data)
        if token is not None and token_in_body:
            d["csrfmiddlewaretoken"] = token
        h = {"Content-Type": "application/x-www-form-urlencoded"}
        if origin:
            o = self.cfg.origin if origin == "same" else origin
            h["Origin"] = o
            h["Referer"] = o + path
        if token is not None and not token_in_body:
            h["X-CSRFToken"] = token
        h.update(headers or {})
        return self.request(
            "POST",
            path,
            headers=h,
            body=urlencode(d).encode(),
            cookies=cookies,
            extra_cookies=extra_cookies,
            follow=follow,
            note=note,
        )

    def raw_upload(
        self, path: str, size: int, note: str = ""
    ) -> tuple[int | None, dict[str, str], bytes, str]:
        """POST `size` zero bytes (unauthenticated, no cookies). Stops sending as soon as the server answers
        or closes. Returns (status or None, headers, body head, how it ended)."""
        if self.cfg.dry:
            print(
                f"PLAN\t[{self.label}] POST {self.cfg.origin}{path} ({size} bytes of zeros, no cookies){' # ' + note if note else ''}",
                flush=True,
            )
            return 0, {}, b"", "dry-run"
        conn = self._conn()
        ended = "sent whole body"
        try:
            conn.putrequest("POST", path, skip_host=True, skip_accept_encoding=True)
            for k, v in (
                ("Host", self.cfg.host_header),
                ("User-Agent", UA),
                ("Accept", "*/*"),
                ("Connection", "close"),
                ("Content-Type", "application/octet-stream"),
                ("Content-Length", str(size)),
                ("Origin", self.cfg.origin),
            ):
                conn.putheader(k, v)
            conn.endheaders()
            sock = conn.sock
            chunk = b"\0" * 65536
            sent = 0
            try:
                while sent < size:
                    ready, _, _ = select.select([sock], [], [], 0)
                    if ready or (hasattr(sock, "pending") and sock.pending()):
                        ended = f"server answered or closed after {sent} bytes"
                        break
                    n = min(len(chunk), size - sent)
                    sock.sendall(chunk[:n])
                    sent += n
            except (OSError, ssl.SSLError) as e:
                ended = f"send aborted after {sent} bytes ({type(e).__name__})"
            try:
                r = conn.getresponse()
                return r.status, dict(r.getheaders()), r.read(4000), ended
            except (OSError, http.client.HTTPException, ssl.SSLError) as e:
                return None, {}, b"", f"{ended}; no response readable ({type(e).__name__}: {e})"
        except (OSError, http.client.HTTPException, ssl.SSLError) as e:
            return None, {}, b"", f"could not send ({type(e).__name__}: {e})"
        finally:
            try:
                conn.close()
            except Exception:
                pass


class Unreachable(Exception):
    pass


# --- VM access (through deploy/lib/common.sh helpers) -------------------------------------------


class Vm:
    def __init__(
        self, common_sh: str | None, dry: bool, user: str, bash: str | None = None
    ) -> None:
        self.common_sh = common_sh
        self.dry = dry
        self.user = user
        # the shell wrapper passes the bash that is running it; PATH lookup could find the WSL launcher
        self.bash = bash or shutil.which("bash")

    @property
    def available(self) -> bool:
        return bool(self.common_sh and self.bash) or self.dry

    def run(self, remote: str, timeout: int = 180, label: str = "") -> tuple[int, str]:
        if self.dry:
            print(f"PLAN\t[vm] ssh rig@VM: {label or remote[:120]}", flush=True)
            return 0, ""
        if not (self.common_sh and self.bash):
            return 127, "no --common-sh or no bash on PATH: VM access unavailable"
        argv = [self.bash, "-c", 'source "$1"; shift; vm_ssh "$@"', "_", self.common_sh, remote]
        try:
            p = subprocess.run(
                argv,
                capture_output=True,
                timeout=timeout,
                text=True,
                encoding="utf-8",
                errors="replace",
                stdin=subprocess.DEVNULL,
            )
        except subprocess.TimeoutExpired:
            return 124, f"timed out after {timeout}s"
        return p.returncode, (p.stdout or "") + (("\n" + p.stderr) if p.stderr else "")

    def manage(self, args: str, timeout: int = 180, label: str = "") -> tuple[int, str]:
        return self.run(
            f"sudo -n clinic-manage {args}",
            timeout,
            label or f"clinic-manage {args.split(' --reason')[0][:80]}",
        )

    def shell_py(self, src: str, label: str, timeout: int = 180) -> tuple[int, str]:
        b64 = base64.b64encode(src.encode()).decode()
        return self.run(
            f'sudo -n clinic-manage shell -c "$(echo {b64} | base64 -d)"', timeout, label
        )


def marked(out: str, marker: str) -> list[dict]:
    rows = []
    for line in out.splitlines():
        if line.startswith(marker):
            try:
                rows.append(json.loads(line[len(marker) :]))
            except ValueError:
                pass
    return rows


# --- logins / TOTP ------------------------------------------------------------------------------


@dataclass
class Persona:
    username: str
    password: str
    totp_secret: str | None
    capabilities: list[str] = field(default_factory=list)

    @property
    def short(self) -> str:
        return self.username[:12]


def load_personas(path: str | None) -> list[Persona]:
    if not path or not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    if isinstance(data, dict):
        for key in ("logins", "users", "accounts", "personas"):
            if isinstance(data.get(key), (list, dict)):
                data = data[key]
                break
    if isinstance(data, dict):
        data = [
            dict(v, username=v.get("username", k))
            if isinstance(v, dict)
            else {"username": k, "password": v}
            for k, v in data.items()
        ]
    out: list[Persona] = []
    for row in data or []:
        if not isinstance(row, dict):
            continue
        user = row.get("username") or row.get("user") or row.get("login")
        pw = row.get("password") or row.get("pw")
        if not user or not pw:
            continue
        caps = row.get("capabilities") or row.get("caps") or row.get("grants") or []
        if isinstance(caps, str):
            caps = [c for c in re.split(r"[,\s]+", caps) if c]
        out.append(
            Persona(
                str(user),
                str(pw),
                row.get("totp_secret") or row.get("totp") or row.get("mfa_secret") or None,
                [str(c) for c in caps],
            )
        )
    return out


PRIVILEGED_HINT = (
    "user.manage",
    "grant.restricted",
    "payroll",
    "money.",
    "cash.",
    "system.",
    "invoice.",
    "credit.",
    "expense.",
    "data.export",
    "audit.",
    "purchase.approve",
)


def pick_clerk(personas: list[Persona], wanted: str | None) -> Persona | None:
    pool = [p for p in personas if p.username != "syn-probe-throwaway"]
    if wanted:
        for p in pool:
            if p.username.lower() == wanted.lower():
                return p
        return None

    def score(p: Persona) -> tuple[int, int, int, int]:
        priv = sum(
            1 for c in p.capabilities if any(c.startswith(h) or h in c for h in PRIVILEGED_HINT)
        )
        named = 0 if re.search(r"clerk|counter|front", p.username, re.I) else 1
        return (1 if p.totp_secret else 0, priv, named, len(p.capabilities))

    return sorted(pool, key=score)[0] if pool else None


def totp_code_for(secret: str, step: int) -> str:
    key = base64.b32decode(
        secret.replace(" ", "").upper() + "=" * (-len(secret.replace(" ", "")) % 8), casefold=True
    )
    digest = hmac.new(key, struct.pack(">Q", step), hashlib.sha1).digest()
    off = digest[-1] & 0x0F
    return str((struct.unpack(">I", digest[off : off + 4])[0] & 0x7FFFFFFF) % 10**6).zfill(6)


class TotpClock:
    """Hands out a code for the current 30-second step, never reusing a step per secret (the
    application accepts each step once)."""

    def __init__(self) -> None:
        self.used: dict[str, int] = {}

    def code(self, secret: str, dry: bool) -> str:
        if dry:
            return "000000"
        step = int(time.time()) // 30
        if self.used.get(secret, -1) >= step:
            wait = (step + 1) * 30 - time.time() + 1.0
            prog(f"waiting {wait:.0f}s for the next TOTP step (each step is accepted once)")
            time.sleep(max(wait, 0))
            step = int(time.time()) // 30
        self.used[secret] = step
        return totp_code_for(secret, step)


@dataclass
class Session:
    client: Client
    persona: Persona
    ok: bool = False
    detail: str = ""
    mfa_used: bool = False
    must_change_password: bool = False
    needs_mfa_enrolment: bool = False
    first_location: str = ""
    session_after_password: str | None = None
    session_final: str | None = None


def sign_in(
    cfg: Cfg,
    rep: Reporter,
    persona: Persona,
    clock: TotpClock,
    *,
    label: str,
    next_url: str | None = None,
    preset_session: str | None = None,
) -> Session:
    c = Client(cfg, label)
    s = Session(c, persona)
    if preset_session:
        c.jar["sessionid"] = preset_session
    r = c.get("/login/")
    token = csrf_token(r.text) or c.jar.get("csrftoken")
    if not token:
        s.detail = f"no CSRF token on /login/ (status {r.short()})"
        return s
    data = {"username": persona.username, "password": persona.password}
    if next_url:
        data["next"] = next_url
    r1 = c.post_form("/login/", data, token=token, note=f"sign in as {persona.username}")
    s.first_location = r1.header("Location") or ""
    if r1.status != 302 and not cfg.dry:
        s.detail = f"sign-in POST returned {r1.short()} (expected a redirect)"
        return s
    s.session_after_password = c.jar.get("sessionid")
    path = c.same_host_path(s.first_location) or "/stock/"
    if cfg.dry:
        path = "/stock/"
    for _ in range(5):
        g = c.get(path, note="land after sign-in")
        if g.status in REDIRECTS:
            nxt = g.location_path
            if nxt.startswith("/login/mfa"):
                if not persona.totp_secret:
                    s.detail = "account is MFA-enrolled but the logins file has no totp_secret"
                    return s
                m = c.get("/login/mfa/")
                tok = csrf_token(m.text) or c.jar.get("csrftoken")
                for attempt in range(2):
                    code = clock.code(persona.totp_secret, cfg.dry)
                    p = c.post_form(
                        "/login/mfa/", {"code": code}, token=tok, note="second step (TOTP)"
                    )
                    if p.status == 302 and not p.location_path.startswith("/login/mfa"):
                        break
                    if attempt == 0 and not cfg.dry:
                        prog("TOTP code refused; retrying once on the next step")
                        time.sleep(31)
                        m = c.get("/login/mfa/")
                        tok = csrf_token(m.text) or c.jar.get("csrftoken")
                else:
                    s.detail = "TOTP code refused twice (clock skew between PC and VM, or the secret differs)"
                    return s
                s.mfa_used = True
                path = c.same_host_path(p.header("Location")) or "/stock/"
                continue
            if nxt.startswith("/password/change"):
                s.must_change_password = True
                break
            if nxt.startswith("/mfa/setup"):
                s.needs_mfa_enrolment = True
                break
            if nxt.startswith("/login/"):
                s.detail = "redirected back to /login/ (credentials refused)"
                return s
            path = c.same_host_path(g.header("Location")) or "/stock/"
            continue
        break
    chk = c.get("/covers/", note="confirm the session works")
    s.session_final = c.jar.get("sessionid")
    s.ok = chk.status == 200 or cfg.dry
    if not s.ok:
        s.detail = f"signed in but /covers/ returned {chk.short()}" + (
            " (must change password first)"
            if s.must_change_password
            else " (privileged account must enrol MFA first)"
            if s.needs_mfa_enrolment
            else ""
        )
    return s


# --- context -------------------------------------------------------------------------------------


@dataclass
class Ctx:
    cfg: Cfg
    rep: Reporter
    vm: Vm
    args: argparse.Namespace
    routes: list[dict] = field(default_factory=list)
    facts: dict = field(default_factory=dict)
    personas: list[Persona] = field(default_factory=list)
    clerk: Persona | None = None
    session: Session | None = None
    totp: TotpClock = field(default_factory=TotpClock)
    throwaway_password: str | None = None
    anon_get_first: dict[str, Resp] = field(default_factory=dict)

    def want(self, n: int) -> bool:
        return n in self.args.section_set


def fill_pattern(pat: str) -> str:
    def conv(m: re.Match[str]) -> str:
        kind = m.group(1) or "str"
        return str(uuid.uuid4()) if kind == "uuid" else "1" if kind == "int" else "x"

    return "/" + re.sub(r"<(?:(\w+):)?(\w+)>", conv, pat)


# --- section 1: route enumeration ----------------------------------------------------------------


def section_routes(ctx: Ctx) -> None:
    rep = ctx.rep
    rep.h("1. Route enumeration")
    source = "built-in list (VM enumeration unavailable)"
    routes: list[dict] = []
    if ctx.args.routes_file and os.path.exists(ctx.args.routes_file):
        text = open(ctx.args.routes_file, encoding="utf-8").read()
        routes = marked(text, "@@ROUTE@@")
        source = f"file {ctx.args.routes_file}"
    elif ctx.vm.available and not ctx.args.no_vm:
        rc, out = ctx.vm.shell_py(
            ENUM_SRC, "enumerate every URL pattern via django.urls.get_resolver()"
        )
        routes = marked(out, "@@ROUTE@@")
        ver = marked(out, "@@VERSION@@")
        if routes:
            source = "django.urls.get_resolver() on the VM (production settings)" + (
                f", Django {ver[0]['django']}" if ver else ""
            )
        else:
            rep.note(
                f"route enumeration on the VM returned nothing (rc={rc}): {out.strip()[-300:]}"
            )
    if ctx.cfg.dry and not routes:
        source = "built-in list (dry run; the VM would be asked via `clinic-manage shell -c`)"
    if not routes:
        routes = [
            {
                "pattern": p,
                "name": "",
                "callback": "?",
                "methods": None,
                "csrf_exempt": False,
                "route_syntax": True,
                "sample": fill_pattern(p),
            }
            for p in BUILTIN_PATTERNS
        ]
    routes.sort(key=lambda r: r["pattern"])
    ctx.routes = routes
    lines = [f"{'pattern':<62} {'methods':<10} {'csrf_exempt':<11} sample path"]
    for r in routes:
        lines.append(
            f"{('/' + r['pattern']):<62} {','.join(r['methods']) if r['methods'] else '?':<10} "
            f"{r['csrf_exempt']!s:<11} {r['sample'] or '(regex pattern, not requested)'}"
        )
    rep.note(f"{len(routes)} URL patterns; source: {source}")
    rep.block(
        f"Resolved URL patterns (converters filled with dummy values: uuid=random, slug/str='x', int=1; source: {source})",
        "\n".join(lines),
    )
    exempt = [r["pattern"] for r in routes if r["csrf_exempt"]]
    rep.check(
        not exempt,
        "no route is marked csrf_exempt in the resolver",
        f"csrf_exempt routes: {exempt}",
    )
    if any(r["pattern"].startswith("prototype") for r in routes):
        rep.bad(
            "prototype screens are mounted in this process (CLINIC_PROTOTYPE_SCREENS must be dev-only): "
            + ", ".join("/" + r["pattern"] for r in routes if r["pattern"].startswith("prototype"))
        )
    else:
        rep.ok("no /prototype/ routes are mounted (dev-only screens absent)")
    if any(r["pattern"].lower().startswith(("admin", "api")) for r in routes):
        rep.note(
            "routes under admin/ or api/ exist: "
            + ", ".join(
                "/" + r["pattern"]
                for r in routes
                if r["pattern"].lower().startswith(("admin", "api"))
            )
        )
    else:
        rep.ok("no admin/ or api/ routes in the resolver (generic Django admin not installed)")


# --- section 2: anonymous access -----------------------------------------------------------------


def classify_anon(
    path: str, chain_first: Resp, final: Resp, cfg: Cfg, client: Client
) -> tuple[str, bool]:
    """(label, flagged)"""
    f = chain_first
    if f.error:
        return f"network error: {f.error[:50]}", True
    marks = scan_markers(final) or scan_markers(f)
    if marks:
        return f"LEAK markers {marks}", True
    if f.status in REDIRECTS:
        loc = f.header("Location") or ""
        if client.same_host_path(loc) is None:
            return f"redirect OFF-HOST to {loc}", True
        if final.status in REDIRECTS and final.location_path.startswith("/login/"):
            return "redirect -> sign-in", False
        if final.status == 200 and is_login_page(final):
            return "redirect -> sign-in page", False
        if f.location_path.startswith("/login/") and path.startswith("/login/"):
            return "redirect -> sign-in", False
        if path == "/" and f.location_path in ("/stock/", "/start/"):
            # /start/ (identity follow-up) sends a signed-in person to the first screen of their own bar and an anonymous one
            # to sign-in; it is a route of its own in this sweep
            return f"redirect -> {f.location_path} (itself covered in this sweep)", False
        return f"redirect to {loc}, ends {final.short()}", True
    if f.status in (401, 403, 404, 405):
        return f"refused {f.status}", False
    if f.status == 200:
        if is_login_page(f):
            return (
                ("sign-in page", False)
                if path == "/login/"
                else ("sign-in page on a non-login route", True)
            )
        if path.startswith("/static/"):
            return "static", False
        return f"LEAK: 200 with {len(f.body)} bytes ({f.header('Content-Type')})", True
    if f.status >= 500:
        return f"server error {f.status}", True
    return f"unexpected {f.status}", True


def section_anonymous(ctx: Ctx) -> None:
    rep, cfg = ctx.rep, ctx.cfg
    rep.h("2. Anonymous access to every route")
    pre = Client(cfg, "anon-token")
    r0 = pre.get(
        "/login/",
        note="obtain an anonymous CSRF cookie/token for the 'valid CSRF, no session' POSTs",
    )
    token = csrf_token(r0.text) or pre.jar.get("csrftoken") or "DRYRUN"
    csrf_cookie = pre.jar.get("csrftoken", "DRYRUN")
    rows = []
    leaks: list[str] = []
    for r in ctx.routes:
        path = r["sample"]
        if not path:
            continue
        c1 = Client(cfg, "anon-get")
        g = c1.get(
            path,
            cookies=False,
            follow=3,
            note="anonymous GET (no cookies), follows same-host redirects only",
        )
        first = g.chain[0]
        ctx.anon_get_first[path] = first
        v_get, f_get = classify_anon(path, first, g, cfg, c1)
        j = Client(cfg, "anon-json").get(
            path,
            cookies=False,
            headers={"Accept": "application/json"},
            note="anonymous GET asking for JSON",
        )
        ct = j.header("Content-Type") or ""
        if j.status == 200 and not is_login_page(j) and path != "/":
            v_json, f_json = f"LEAK: 200 {ct}", True
        elif scan_markers(j):
            v_json, f_json = f"LEAK markers {scan_markers(j)}", True
        else:
            v_json, f_json = j.short(), j.status >= 500 or j.status == 0
        pa = Client(cfg, "anon-post-nocookie").post_form(
            path, {}, cookies=False, note="anonymous POST, no cookies, no CSRF token, empty body"
        )
        v_pa, f_pa = classify_anon(path, pa, pa, cfg, c1)
        if pa.status not in (403, 404, 405) and not f_pa:
            v_pa, f_pa = f"not 403: {pa.short()}", True
        cb = Client(cfg, "anon-post-csrf")
        pb = cb.post_form(
            path,
            {},
            token=token,
            extra_cookies={"csrftoken": csrf_cookie},
            cookies=False,
            note="anonymous POST with a valid CSRF cookie+token pair but NO session, empty body",
        )
        v_pb, f_pb = classify_anon(path, pb, pb, cfg, c1)
        flagged = f_get or f_json or f_pa or f_pb
        if flagged:
            leaks.append(
                f"{path}: GET[{v_get}] JSON[{v_json}] POST-no-cookie[{v_pa}] POST-csrf-no-session[{v_pb}]"
            )
        rows.append(
            f"{('/' + r['pattern'] if r['pattern'] else '/'):<52} GET {first.short()[:44]:<44} | JSON {j.short()[:30]:<30} | "
            f"POST(no cookie) {pa.short()[:30]:<30} | POST(csrf, no session) {pb.short()[:36]}{'   <== FLAG' if flagged else ''}"
        )
    rep.block(
        "Anonymous results per route (first hop of each response; redirects were only followed within the host, up to 3 hops, to see where they end)",
        "\n".join(rows) or "(no routes)",
    )
    rep.check(
        not leaks,
        f"all {len(rows)} routes refuse or redirect anonymous GET and POST; only /login/ renders content",
        "routes that answer anonymous requests unexpectedly: "
        + " || ".join(leaks[:12])
        + (f" (+{len(leaks) - 12} more)" if len(leaks) > 12 else ""),
    )
    root = ctx.anon_get_first.get("/")
    if root is not None and not cfg.dry:
        rep.note(f"GET / anonymously: {root.short()}")
    # sign-in family reachable anonymously?
    login = ctx.anon_get_first.get("/login/")
    rep.check(
        bool(login and login.status == 200 and is_login_page(login)) or cfg.dry,
        "GET /login/ anonymously renders the sign-in page",
        f"GET /login/ anonymously did not render the sign-in form: {login.short() if login else 'not requested'}",
    )
    for p in ("/login/mfa/", "/login/recovery/"):
        f = ctx.anon_get_first.get(p)
        if f is not None and not cfg.dry:
            rep.check(
                f.status in REDIRECTS and f.location_path.startswith("/login/"),
                f"GET {p} anonymously redirects to sign-in",
                f"GET {p} anonymously: {f.short()}",
            )
    # 404 page for an anonymous unknown path
    c = Client(cfg, "anon-404")
    n = c.get(
        "/no-such-page-" + secrets.token_hex(4) + "/", cookies=False, note="anonymous unknown path"
    )
    rep.note(f"anonymous unknown path: {n.short()} ({len(n.body)} bytes)")


# --- section 3 + 4: headers and cookies ----------------------------------------------------------


def check_headers(ctx: Ctx, label: str, r: Resp, *, authed: bool) -> None:
    rep = ctx.rep
    if r.error and not ctx.cfg.dry:
        rep.note(f"headers on {label}: request failed: {r.error}")
        return
    h = r.header

    def lk(control: str, expected: str, observed: str, severity: str, *, source: str = "") -> None:
        rep.lack(
            control,
            expected,
            observed.replace(f" on {label}", ""),
            severity,
            source=source,
            where=label,
        )

    sts = h("Strict-Transport-Security")
    if sts is None:
        lk(
            "Strict-Transport-Security",
            "max-age >= 31536000 (production_common.py SECURE_HSTS_SECONDS)",
            f"absent on {label}",
            "P1",
            source="src/clinic/settings/production_common.py:32",
        )
    else:
        m = re.search(r"max-age=(\d+)", sts)
        if m and int(m.group(1)) >= 31_536_000:
            rep.ok(f"HSTS on {label}: {sts}")
        else:
            lk("Strict-Transport-Security", "max-age >= 31536000", f"{sts!r} on {label}", "P2")
        if "includesubdomains" not in sts.lower():
            rep.note(
                f"HSTS on {label} has no includeSubDomains and no preload (deliberately silenced security.W005/W021 until the domain is chosen: production_common.py:37)"
            )
    if (h("X-Content-Type-Options") or "").lower() == "nosniff":
        rep.ok(f"X-Content-Type-Options: nosniff on {label}")
    else:
        lk(
            "X-Content-Type-Options",
            "nosniff",
            f"{h('X-Content-Type-Options')!r} on {label}",
            "P2",
            source="src/clinic/settings/base.py:125",
        )
    xfo = h("X-Frame-Options")
    if xfo and xfo.upper() in ("DENY", "SAMEORIGIN"):
        rep.ok(f"X-Frame-Options: {xfo} on {label}")
    else:
        lk(
            "X-Frame-Options / frame-ancestors",
            "DENY (base.py X_FRAME_OPTIONS)",
            f"{xfo!r} on {label}",
            "P2",
            source="src/clinic/settings/base.py:124",
        )
    rp = h("Referrer-Policy")
    if rp:
        rep.ok(f"Referrer-Policy: {rp} on {label}")
    else:
        lk(
            "Referrer-Policy",
            "same-origin (base.py SECURE_REFERRER_POLICY)",
            f"absent on {label}",
            "P3",
            source="src/clinic/settings/base.py:126",
        )
    csp = h("Content-Security-Policy")
    if csp:
        rep.ok(f"Content-Security-Policy on {label}: {csp[:160]}")
    else:
        lk(
            "Content-Security-Policy",
            "CSP/frame restrictions (operations-and-costs.md:49)",
            f"no Content-Security-Policy header on {label}",
            "P2",
            source="no CSP middleware or setting in src/clinic/settings/*.py",
        )
    if h("Permissions-Policy"):
        rep.ok(f"Permissions-Policy on {label}: {h('Permissions-Policy')}")
    else:
        lk(
            "Permissions-Policy",
            "restrictive policy (hardening; not specified in the plan)",
            f"absent on {label}",
            "P3",
        )
    coop = h("Cross-Origin-Opener-Policy")
    if coop:
        rep.ok(f"Cross-Origin-Opener-Policy: {coop} on {label}")
    else:
        lk(
            "Cross-Origin-Opener-Policy",
            "same-origin (Django 5.2 SecurityMiddleware default)",
            f"absent on {label}",
            "P3",
        )
    cc = h("Cache-Control") or ""
    if "no-store" in cc.lower():
        rep.ok(f"Cache-Control on {label}: {cc}")
    else:
        lk(
            "Cache-Control: no-store" + (" on authenticated pages" if authed else ""),
            "no-store (NoStoreMiddleware, ui/middleware.py)",
            f"{cc!r} on {label}",
            "P1" if authed else "P2",
            source="src/clinic/ui/middleware.py:21",
        )
    if authed:
        vary = h("Vary") or ""
        rep.check(
            "cookie" in vary.lower(),
            f"Vary includes Cookie on {label} ({vary})",
            f"Vary lacks Cookie on {label} ({vary!r})",
        )
        if not h("Pragma"):
            lk(
                "Pragma: no-cache",
                "legacy HTTP/1.0 cache guard (optional; Cache-Control: no-store already present)",
                f"no Pragma header on {label}",
                "P3",
            )
    srv = h("Server") or ""
    pw = h("X-Powered-By")
    if re.search(r"/\d", srv) or "gunicorn" in srv.lower():
        lk(
            "Server banner",
            "no version in the Server header (server_tokens off)",
            f"Server: {srv} on {label}",
            "P3",
        )
    elif srv:
        rep.ok(f"Server header on {label} reveals no version: {srv}")
    else:
        rep.ok(f"no Server header on {label}")
    if pw:
        lk("X-Powered-By", "absent", f"X-Powered-By: {pw}", "P3")
    for extra in ("Via", "X-Runtime", "X-Request-ID"):
        if h(extra):
            rep.note(f"{extra}: {h(extra)} on {label}")


def fmt_headers(r: Resp) -> str:
    return f"HTTP {r.status} {r.reason}\n" + "\n".join(f"{k}: {v}" for k, v in r.headers)


def check_cookie(
    rep: Reporter,
    name: str,
    c: dict[str, object] | None,
    *,
    expect_httponly: bool,
    expect_age: str | None,
) -> None:
    if c is None:
        rep.bad(f"cookie {name} was not set when expected")
        return
    desc = f"{name}: Secure={c['secure']} HttpOnly={c['httponly']} SameSite={c['samesite']} Path={c['path']} Domain={c['domain'] or '(host-only)'} Max-Age={c['max_age']} Expires={c['expires']}"
    problems = []
    if not c["secure"]:
        problems.append("not Secure")
    if expect_httponly and not c["httponly"]:
        problems.append("not HttpOnly")
    if not c["samesite"]:
        problems.append("no SameSite")
    elif str(c["samesite"]).lower() not in ("lax", "strict"):
        problems.append(f"SameSite={c['samesite']}")
    if c["path"] != "/":
        problems.append(f"Path={c['path']}")
    if c["domain"]:
        problems.append(f"Domain attribute set ({c['domain']}) widens the cookie to subdomains")
    if problems:
        sev = (
            "P1"
            if "not Secure" in problems or (expect_httponly and "not HttpOnly" in problems)
            else "P3"
        )
        rep.lack(
            f"Cookie {name} flags",
            "Secure; SameSite=Lax/Strict; Path=/; no Domain"
            + ("; HttpOnly" if expect_httponly else ""),
            "; ".join(problems) + f" ({desc})",
            sev,
        )
    else:
        rep.ok(desc)
    if not expect_httponly and not c["httponly"]:
        rep.lack(
            f"Cookie {name} HttpOnly",
            "optional hardening (the token is also in every form; Django default is not HttpOnly)",
            f"{name} readable by page scripts (HttpOnly absent)",
            "P3",
            source="CSRF_COOKIE_HTTPONLY not set in src/clinic/settings/*.py",
        )
    if name == "sessionid" and not str(c["name"]).startswith("__Host-"):
        rep.lack(
            "Session cookie prefix",
            "optional hardening: __Host- prefix (needs Secure, Path=/, no Domain)",
            f"cookie is named {c['name']}",
            "P3",
        )
    if expect_age is not None and str(c["max_age"]) != expect_age:
        rep.note(f"{name} Max-Age is {c['max_age']} (settings say {expect_age} seconds)")


def section_headers_cookies_anon(ctx: Ctx) -> None:
    rep, cfg = ctx.rep, ctx.cfg
    rep.h("3. Response headers on /login/ (anonymous) and 4. cookie flags before sign-in")
    c = Client(cfg, "headers-login")
    r = c.get("/login/", note="headers and cookies of the sign-in page")
    rep.block("GET /login/ (anonymous) response headers", fmt_headers(r))
    check_headers(ctx, "/login/", r, authed=False)
    csrf = c.seen_cookies.get("csrftoken")
    check_cookie(rep, "csrftoken", csrf, expect_httponly=True, expect_age="31449600")
    rep.check(
        "sessionid" not in c.seen_cookies and "sessionid" not in c.jar,
        "no sessionid cookie is issued before sign-in (only csrftoken)",
        f"a sessionid cookie was issued to an anonymous visitor: {c.seen_cookies.get('sessionid')}",
    )
    rep.note("cookies set by anonymous GET /login/: " + (", ".join(c.seen_cookies) or "none"))
    # a redirect, a 404 and a CSRF 403
    n = Client(cfg, "headers-404").get(
        "/no-such-page-" + secrets.token_hex(3) + "/", note="headers on a 404"
    )
    rep.block("anonymous 404 response headers", fmt_headers(n))
    for name, want in (("Strict-Transport-Security", None), ("X-Content-Type-Options", "nosniff")):
        got = n.header(name)
        rep.check(
            got is not None and (want is None or got.lower() == want),
            f"{name} also present on the 404 ({got})",
            f"{name} missing on the 404 response",
        )
    sl = Client(cfg, "headers-slash").get("/stock", note="APPEND_SLASH redirect")
    rep.note(
        f"GET /stock (no slash) anonymously: {sl.short()}; Cache-Control={sl.header('Cache-Control')!r} (CommonMiddleware redirects are produced outside NoStoreMiddleware)"
    )
    f403 = Client(cfg, "headers-csrf").post_form(
        "/login/", {"username": "x", "password": "x"}, cookies=False, note="CSRF 403 page headers"
    )
    rep.note(
        f"anonymous POST /login/ without token: {f403.short()}; X-Frame-Options={f403.header('X-Frame-Options')!r}; Cache-Control={f403.header('Cache-Control')!r}"
    )
    rep.check(
        f403.status == 403 or cfg.dry,
        "anonymous POST /login/ without a CSRF token is refused with 403",
        f"anonymous POST /login/ without a token returned {f403.short()}",
    )


# --- sign in the clerk ---------------------------------------------------------------------------


def section_signin(ctx: Ctx) -> None:
    rep, cfg = ctx.rep, ctx.cfg
    rep.h("Sign-in of the sampled clerk persona")
    if not ctx.personas and not cfg.dry:
        rep.skipped(
            "authenticated sections: no synthetic logins file was found (the world seeder writes $RIG_HOME/secrets/<vm>.logins.json)"
        )
        return
    if cfg.dry and not ctx.personas:
        ctx.personas = [Persona("dry-run-clerk", "x", None, ["catalogue.read"])]
    ctx.clerk = pick_clerk(ctx.personas, ctx.args.persona)
    if ctx.clerk is None:
        rep.skipped(f"authenticated sections: persona {ctx.args.persona!r} not in the logins file")
        return
    p = ctx.clerk
    rep.note(
        f"persona used: {p.username} (capabilities: {', '.join(p.capabilities) or 'not listed'}; MFA: {'yes' if p.totp_secret else 'no'}); {len(ctx.personas)} personas in the logins file"
    )
    if (
        p.totp_secret
        and ctx.args.totp_script
        and os.path.exists(ctx.args.totp_script)
        and not cfg.dry
    ):
        try:
            out = subprocess.run(
                [sys.executable, "-I", ctx.args.totp_script, p.totp_secret],
                capture_output=True,
                text=True,
                timeout=20,
            ).stdout.strip()
            step = int(time.time()) // 30
            mine = {totp_code_for(p.totp_secret, step + d) for d in (-1, 0, 1)}
            rep.note(
                f"deploy/world/totp.py output {'agrees with' if out in mine else 'DIFFERS from'} the in-process RFC 6238 code for {p.username}"
            )
        except Exception as e:  # informational only
            rep.note(f"totp.py cross-check skipped: {type(e).__name__}")
    s = sign_in(cfg, rep, p, ctx.totp, label="clerk")
    ctx.session = s
    if s.ok:
        rep.ok(
            f"signed in over HTTPS as {p.username} (CSRF-protected form{', second step with TOTP' if s.mfa_used else ''})"
        )
    else:
        rep.bad(f"could not sign in as {p.username}: {s.detail}")


def ensure_session(ctx: Ctx) -> Client | None:
    s = ctx.session
    if s is None:
        return None
    if ctx.cfg.dry:
        return s.client
    chk = s.client.get("/covers/")
    if chk.status != 200:
        prog("session was lost; signing in again")
        s2 = sign_in(ctx.cfg, ctx.rep, s.persona, ctx.totp, label="clerk-again")
        if not s2.ok:
            return None
        ctx.session = s2
    return ctx.session.client  # type: ignore[union-attr]


def section_headers_cookies_authed(ctx: Ctx) -> None:
    rep = ctx.rep
    rep.h("3/4 (signed in). Headers and cookies on authenticated pages")
    c = ensure_session(ctx)
    if c is None:
        rep.skipped("signed-in headers and cookies (no session)")
        return
    for path in ("/covers/", "/stock/"):
        r = c.get(path, note="signed-in page headers")
        if path == "/covers/":
            rep.block(
                f"GET {path} (signed in as {ctx.clerk.username if ctx.clerk else '?'}) response headers",
                fmt_headers(r),
            )
        if r.status == 200 or ctx.cfg.dry:
            check_headers(ctx, f"{path} (signed in)", r, authed=True)
        else:
            rep.note(
                f"GET {path} signed in as {ctx.clerk.username if ctx.clerk else '?'} returned {r.short()} (not checked for headers)"
            )
    sess = c.seen_cookies.get("sessionid")
    check_cookie(rep, "sessionid", sess, expect_httponly=True, expect_age="3600")
    check_cookie(
        rep,
        "csrftoken",
        c.seen_cookies.get("csrftoken"),
        expect_httponly=True,
        expect_age="31449600",
    )
    if sess and sess.get("max_age") and str(sess["max_age"]).isdigit():
        mins = int(str(sess["max_age"])) / 60
        if mins > 30:
            rep.lack(
                "Idle session timeout",
                "30 minutes of inactivity (operations-and-costs.md:50 proposal)",
                f"session cookie Max-Age {mins:.0f} minutes (SESSION_COOKIE_AGE, sliding because SESSION_SAVE_EVERY_REQUEST)",
                "P3",
                source="src/clinic/settings/base.py:75; docs/application/identity-and-capabilities.md says one hour, the technical plan says 30 minutes",
            )
        else:
            rep.ok(f"session cookie Max-Age {mins:.0f} minutes")


# --- section 5: CSRF -----------------------------------------------------------------------------


def section_csrf(ctx: Ctx) -> None:
    rep, cfg = ctx.rep, ctx.cfg
    rep.h("5. CSRF on every route, signed in")
    c = ensure_session(ctx)
    if c is None:
        rep.skipped("CSRF checks (no signed-in session)")
        return
    wrong = secrets.token_urlsafe(48)[:64]
    rows, accepted, errors = [], [], []
    sent = []
    for r in ctx.routes:
        path = r["sample"]
        if not path:
            continue
        ensure = c.get("/covers/").status == 200 if not cfg.dry else True
        if not ensure:
            c = ensure_session(ctx)  # type: ignore[assignment]
            if c is None:
                errors.append(f"{path}: session lost")
                break
        a = c.post_form(
            path, {}, token=None, note="CSRF probe: signed in, Origin ok, NO token, empty body"
        )
        b = c.post_form(
            path, {}, token=wrong, note="CSRF probe: signed in, WRONG token (body), empty body"
        )
        b2 = c.post_form(
            path,
            {},
            token=wrong,
            token_in_body=False,
            note="CSRF probe: signed in, WRONG token (X-CSRFToken header), empty body",
        )
        sent.append(path)
        bad = [x for x in (a, b, b2) if x.status != 403]
        if bad and not cfg.dry:
            accepted.append(
                f"{path} no-token={a.short()} wrong-body={b.short()} wrong-header={b2.short()}"
            )
        rows.append(
            f"{path:<80} no-token {a.status}  wrong-token(body) {b.status}  wrong-token(header) {b2.status}{'   <== NOT 403' if bad and not cfg.dry else ''}"
        )
    rep.block(
        f"POST (empty body) sent to these {len(sent)} routes signed in as {ctx.clerk.username if ctx.clerk else '?'} -- every request is a CSRF probe with an empty body, none carries a valid token",
        "\n".join(rows),
    )
    rep.check(
        not accepted,
        f"all {len(sent)} routes answered 403 to a POST with no CSRF token and to a POST with a wrong token (body and header forms)",
        "routes that did not return 403 to a token-less/wrong-token POST: "
        + " || ".join(accepted[:8]),
    )
    # Origin check: a cross-site Origin with an otherwise valid token pair
    tok = c.jar.get("csrftoken") or "DRYRUN"
    for path in ("/password/change/", "/people/new/"):
        x = c.post_form(
            path,
            {},
            token=tok,
            origin="https://evil.example",
            note="CSRF probe: valid token but a foreign Origin",
        )
        rep.check(
            x.status == 403 or cfg.dry,
            f"POST {path} with a valid token but Origin https://evil.example is refused (403)",
            f"POST {path} with a foreign Origin returned {x.short()}",
        )
    if errors:
        rep.note("CSRF probe interrupted: " + "; ".join(errors))
    c = ensure_session(ctx)
    rep.check(
        c is not None,
        "the session survived the token-less POSTs (a POST to /logout/ without a token did not sign out)",
        "the signed-in session was lost during the CSRF probes (some POST was accepted?)",
    )


# --- section 6: sign-in rate limiting ------------------------------------------------------------


def norm_body(text: str, *names: str) -> str:
    t = re.sub(r'(name=["\']csrfmiddlewaretoken["\'][^>]*?value=["\'])[^"\']+', r"\1X", text)
    t = re.sub(r'(value=["\'])[^"\']+(["\'][^>]*?name=["\']csrfmiddlewaretoken)', r"\1X\2", t)
    for n in names:
        t = t.replace(n, "<USER>")
    return re.sub(r"\s+", " ", t).strip()


def section_ratelimit(ctx: Ctx) -> None:
    rep, cfg, vm = ctx.rep, ctx.cfg, ctx.vm
    rep.h(
        "6. Sign-in rate limiting and throttling (one synthetic throwaway account, at most 12 wrong passwords)"
    )
    user = ctx.args.throwaway_user
    if not vm.available or ctx.args.no_vm:
        rep.skipped(
            "rate-limit check needs VM console access to create/unlock the throwaway account (--common-sh)"
        )
        return
    rc, out = vm.manage(
        f"bootstrap_access {shlex.quote(user)} 'SYN Probe' catalogue.read --reason 'security probe'",
        label=f"create/reuse throwaway account {user} (catalogue.read only)",
    )
    if rc != 0:
        rep.skipped(f"could not create the throwaway account (rc={rc}): {out.strip()[-200:]}")
        return
    rc, out = vm.manage(
        f"reset_password {shlex.quote(user)} --reason 'security probe: known temporary password'",
        label="reset the throwaway password to learn a one-time temporary password (clears any lockout)",
    )
    m = re.search(r"Temporary password \(shown once\): (\S+)", out)
    if cfg.dry:
        good_pw = "DRYRUN-TEMP"
    elif m:
        good_pw = m.group(1)
    else:
        rep.skipped(f"could not obtain a temporary password for {user}: {out.strip()[-200:]}")
        return
    wrong_pw = "Wr0ng-" + secrets.token_hex(6)
    cleaned = False
    try:
        c = Client(cfg, "ratelimit")
        c.get("/login/")

        def attempt(username: str, password: str, note: str) -> Resp:
            # the csrftoken cookie value is itself an acceptable token and survives rotation at sign-in
            time.sleep(
                ctx.args.pace
            )  # paced under the proxy's per-address limit; the burst test is separate
            return c.post_form(
                "/login/",
                {"username": username, "password": password},
                token=c.jar.get("csrftoken") or "DRYRUN",
                note=note,
            )

        def signed_in(resp: Resp) -> bool:
            return resp.status == 302 and not resp.location_path.startswith("/login/")

        def logout_if_needed(resp: Resp) -> None:
            if signed_in(resp):
                c.post_form(
                    "/logout/",
                    {},
                    token=c.jar.get("csrftoken") or "DRYRUN",
                    note="end the control session",
                )
                c.jar.pop(
                    "sessionid", None
                )  # never let a leftover session turn the next attempts into redirects
            # a complete sign-in makes this browser a known device of the account (clinic_device); the attacker
            # model of the checks below is a source that is NOT one, so the cookie is dropped after each success
            c.jar.pop("clinic_device", None)

        # A known device of the account (identity D01-23): a complete sign-in, that is after choosing a permanent password,
        # in a browser that keeps its cookies. The owner's own browser; used at the end to show that the paused source
        # does not shut the owner out.
        device = Client(cfg, "known-device")
        have_device = False
        if not cfg.dry:
            device.get("/login/")
            new_pw = "Probe-" + secrets.token_urlsafe(18)
            d1 = device.post_form(
                "/login/",
                {"username": user, "password": good_pw},
                token=device.jar.get("csrftoken") or "DRYRUN",
                note="known device: sign in with the temporary password",
            )
            device.get("/password/change/")
            d2 = device.post_form(
                "/password/change/",
                {"old_password": good_pw, "new_password": new_pw, "confirm": new_pw},
                token=device.jar.get("csrftoken") or "DRYRUN",
                note="known device: choose a permanent password (completes the sign-in)",
            )
            have_device = d2.status == 302 and "clinic_device" in device.jar
            rep.check(
                have_device,
                f"a complete sign-in leaves a clinic_device cookie in the owner's browser (temporary-password sign-in {d1.short()}, password change {d2.short()})",
                f"no clinic_device cookie after choosing a permanent password ({d1.short()}, {d2.short()}); the known-device check below is skipped",
            )
            if have_device:
                good_pw = new_pw
                device.post_form(
                    "/logout/",
                    {},
                    token=device.jar.get("csrftoken") or "DRYRUN",
                    note="end the known-device session (the cookie stays in the browser)",
                )
                device.jar.pop("sessionid", None)

        # control: the temporary password works
        ctl = attempt(user, good_pw, "control: the correct temporary password signs in")
        rep.check(
            signed_in(ctl) or cfg.dry,
            f"control: the throwaway account signs in with its temporary password ({ctl.short()})",
            f"control sign-in failed ({ctl.short()}); the lockout check is not meaningful and was stopped",
        )
        if not (signed_in(ctl) or cfg.dry):
            return
        logout_if_needed(ctl)
        # unknown-user baseline (3 attempts, different names)
        base_rows: list[Resp] = []
        base_norm: set[str] = set()
        for _ in range(3):
            uname = "syn-probe-nobody-" + secrets.token_hex(3)
            b = attempt(uname, wrong_pw, "unknown username, wrong password (enumeration baseline)")
            base_rows.append(b)
            base_norm.add(norm_body(b.text, uname))
        timeline = ["attempt  account                      status  bytes  ms      note"]
        for i, b in enumerate(base_rows, 1):
            timeline.append(
                f"U{i:<7} unknown username            {b.status:<7} {len(b.body):<6} {b.elapsed * 1000:<7.0f} baseline"
            )
        # run A: 4 wrong, then the correct one (must NOT be locked; resets the counter)
        known_rows: list[Resp] = []
        known_norm: set[str] = set()
        n = 0
        for _ in range(4):
            n += 1
            k = attempt(user, wrong_pw, f"wrong password {n} of 12 for the throwaway account")
            known_rows.append(k)
            known_norm.add(norm_body(k.text, user))
            timeline.append(
                f"W{n:<7} {user:<28} {k.status:<7} {len(k.body):<6} {k.elapsed * 1000:<7.0f} wrong password"
            )
        ok4 = attempt(user, good_pw, "correct password after 4 failures: must still work")
        timeline.append(
            f"C-4     {user:<28} {ok4.status:<7} {len(ok4.body):<6} {ok4.elapsed * 1000:<7.0f} correct password after 4 wrong ({'signed in' if signed_in(ok4) else 'refused'})"
        )
        rep.check(
            signed_in(ok4) or cfg.dry,
            "4 wrong passwords do not lock the account (the correct password then works and resets the count)",
            f"the account was already locked or the count misbehaved after 4 wrong passwords ({ok4.short()})",
        )
        logout_if_needed(ok4)
        # run B: 8 more wrong (12 in total), then the correct one
        for _ in range(8):
            n += 1
            k = attempt(user, wrong_pw, f"wrong password {n} of 12 for the throwaway account")
            known_rows.append(k)
            known_norm.add(norm_body(k.text, user))
            timeline.append(
                f"W{n:<7} {user:<28} {k.status:<7} {len(k.body):<6} {k.elapsed * 1000:<7.0f} wrong password"
            )
        locked_ok = attempt(
            user, good_pw, "correct password after 8 further failures: expected refused (locked)"
        )
        timeline.append(
            f"C-12    {user:<28} {locked_ok.status:<7} {len(locked_ok.body):<6} {locked_ok.elapsed * 1000:<7.0f} CORRECT password while locked"
        )
        locked_again = attempt(
            user, good_pw, "correct password again, still inside the lockout window"
        )
        timeline.append(
            f"C-12b   {user:<28} {locked_again.status:<7} {len(locked_again.body):<6} {locked_again.elapsed * 1000:<7.0f} CORRECT password while locked (again)"
        )
        # spray from the same address with unknown names, after the lockout: no address-level throttle?
        after_rows = []
        for _ in range(3):
            uname = "syn-probe-nobody-" + secrets.token_hex(3)
            a = attempt(
                uname,
                wrong_pw,
                "unknown username after the lockout (is the client address throttled?)",
            )
            after_rows.append(a)
            timeline.append(
                f"U-after {'unknown username':<28} {a.status:<7} {len(a.body):<6} {a.elapsed * 1000:<7.0f} same client address, after {n} failures"
            )
        rep.block("Sign-in timeline (status, response size, milliseconds)", "\n".join(timeline))
        if cfg.dry:
            return
        # evaluate
        if signed_in(locked_ok):
            rep.lack(
                "Account lockout",
                f"lock after {ctx.facts.get('CLINIC_MAX_FAILED_SIGN_INS', 5)} failures for {ctx.facts.get('CLINIC_LOCKOUT_MINUTES', 15)} minutes",
                "the correct password still signed in after 12 wrong ones",
                "P1",
                source="src/clinic/identity/services.py:108",
            )
        else:
            rep.ok(
                f"sign-in pause appears: after 12 wrong passwords from one source the correct password is refused ({locked_ok.short()}); after only 4 it still worked, so the pause came on between failure 5 and 12 (a source is paused at the fifth: identity throttle, D01-23)"
            )
        statuses = {
            x.status for x in known_rows + base_rows + [locked_ok, locked_again] + after_rows
        }
        rep.check(
            len(statuses) == 1,
            f"one status for every failed attempt, known user, unknown user and locked-with-correct-password: {sorted(statuses)}",
            f"failed attempts differ in status: {sorted(statuses)}",
        )
        everything = (
            base_norm
            | known_norm
            | {norm_body(locked_ok.text, user), norm_body(locked_again.text, user)}
        )
        sizes = sorted(
            {
                len(norm_body(x.text, user))
                for x in base_rows + known_rows + [locked_ok, locked_again]
            }
        )
        if len(everything) == 1:
            rep.ok(
                "response body is identical (after removing the CSRF token and the echoed username) for unknown user, known user wrong password, and correct password while locked"
            )
        else:
            variants = sorted(everything)
            diff = "\n".join(
                list(
                    difflib.unified_diff(
                        variants[0].split(">"), variants[1].split(">"), lineterm="", n=0
                    )
                )[:12]
            )
            rep.lack(
                "Uniform sign-in failure response",
                "same body for unknown user, wrong password and locked account",
                f"{len(variants)} distinct bodies (sizes {sizes}); first difference: {diff[:300]}",
                "P2",
                source="src/clinic/identity/services.py:146-161",
            )
        text_has = SIGN_IN_REFUSED_FRAGMENT in locked_ok.text
        rep.check(
            text_has,
            'the paused-source response is the generic refusal ("...not right, or sign-in is paused after repeated failures...") and never says the password was right',
            "the paused-source response does not carry the generic refusal text",
        )
        tu = statistics.median(x.elapsed for x in base_rows) * 1000
        tk = statistics.median(x.elapsed for x in known_rows) * 1000
        rep.note(
            f"median response time: unknown user {tu:.0f} ms, known user wrong password {tk:.0f} ms, correct-while-locked {locked_ok.elapsed * 1000:.0f} ms"
        )
        if tk > 0 and abs(tk - tu) > max(25.0, 0.3 * min(tk, tu)):
            rep.lack(
                "Username enumeration by timing",
                "indistinguishable timing (documented known limit, identity-and-capabilities.md)",
                f"unknown {tu:.0f} ms vs known {tk:.0f} ms median over few samples",
                "P3",
            )
        # address-level limit (S11: nginx limit_req on sign-in POSTs): a rapid burst from one address, with unknown names
        # so that no account is touched; the paced attempts above never reach the limit
        burst_client = Client(cfg, "ratelimit-burst")
        burst_client.get("/login/")
        burst = []
        for _ in range(
            40
        ):  # the proxy allows 30 a minute with a burst of 30: the 32nd is the first refused
            burst.append(
                burst_client.post_form(
                    "/login/",
                    {"username": "syn-probe-nobody-" + secrets.token_hex(3), "password": wrong_pw},
                    token=burst_client.jar.get("csrftoken") or "DRYRUN",
                    note="rapid burst, unknown name (address-level limit)",
                )
            )
        rep.block(
            "Rapid burst of 40 sign-in POSTs from one address (status codes)",
            " ".join(str(x.status) for x in burst),
        )
        throttled = [x for x in burst if x.status in (429, 503)]
        rep.check(
            bool(throttled),
            f"per-address sign-in rate limit: the proxy answers {sorted({x.status for x in throttled})} after the burst ({len(throttled)} of 40 refused)",
            "no 429 in a rapid burst of 40 sign-in POSTs from one address: no per-address rate limit",
        )
        if have_device:
            # the burst above drained the proxy's bucket for this address (429 is the proxy, not the application): wait for a slot
            for _ in range(6):
                time.sleep(5)
                device.get("/login/")
                known = device.post_form(
                    "/login/",
                    {"username": user, "password": good_pw},
                    token=device.jar.get("csrftoken") or "DRYRUN",
                    note="the owner's known device, correct password, while their account is paused for an unknown source",
                )
                if known.status != 429:
                    break
            timeline_known = f"{known.status} {known.location_path or ''}".strip()
            if signed_in(known):
                rep.ok(
                    f"lockout as denial of service is closed: after 12 wrong passwords from an unknown source paused it, the account's own known device still signs in with the correct password ({timeline_known})"
                )
                device.post_form(
                    "/logout/",
                    {},
                    token=device.jar.get("csrftoken") or "DRYRUN",
                    note="end the known-device session",
                )
            else:
                rep.lack(
                    "Lockout as denial of service",
                    "an anonymous person must not be able to shut a staff account out of their own browser",
                    f"the known device was refused while an unknown source was paused ({known.short()})",
                    "P2",
                    source="src/clinic/identity/throttle.py",
                )
        else:
            rep.note(
                "known-device check not run (no clinic_device cookie could be obtained); lockout-as-denial-of-service not judged"
            )
        # server-side view of the account
        rc, out = vm.shell_py(
            STATE_SRC.replace("__USER__", user), "read the throwaway account's lockout state"
        )
        st = marked(out, "@@STATE@@")
        if st:
            s0 = st[0]
            rep.note(
                f"VM view of {user}: failed_sign_ins={s0['failed_sign_ins']}, locked_until={s0['locked_until']}, password hash algorithm={s0['hash_algorithm']}, "
                f"throttle rows={[(t['kind'], t['failures'], t['blocked_until'] != 'None') for t in s0.get('throttles', [])]}, "
                f"signin.throttled events in the last 60: {sum(1 for a, o in s0['recent_events_newest_first'] if a == 'signin.throttled')}"
            )
            paused = [
                t
                for t in s0.get("throttles", [])
                if t["kind"] == "pair" and t["blocked_until"] != "None"
            ]
            rep.check(
                bool(paused),
                f"the server recorded a pause for the source: {len(paused)} pair counter(s) with blocked_until set",
                "the server shows no paused pair counter for the account",
            )
            rep.check(
                str(s0["locked_until"]) == "None" and s0["failed_sign_ins"] == 0,
                "wrong passwords no longer lock the account itself (locked_until empty, failed_sign_ins 0): the pause belongs to the source",
                f"the account carries a lock (failed_sign_ins={s0['failed_sign_ins']}, locked_until={s0['locked_until']})",
            )
            rep.check(
                str(s0.get("hash_algorithm")) == "scrypt",
                "the stored password hash is scrypt",
                f"stored hash algorithm is {s0.get('hash_algorithm')}, not scrypt",
            )
        else:
            rep.note(f"could not read the account state from the VM: {out.strip()[-200:]}")
    finally:
        # the unknown-name attempts and the burst count against the probing machine's address (20 failures pause it for every
        # source that is not a known device): read the address as the proxy saw it and clear it, or the next drill is paused
        rc_addr, out_addr = vm.run(
            "sudo -n bash -c \"grep ' POST /login/ ' /var/log/nginx/clinic-access.log | grep -v '^127[.]0[.]0[.]1 ' | tail -1 | cut -d' ' -f1\"",
            label="read the probing address from the proxy's log",
        )
        address = out_addr.strip().splitlines()[-1].strip() if out_addr.strip() else ""
        if rc_addr == 0 and re.fullmatch(r"[0-9a-fA-F:.]+", address):
            vm.manage(
                f"unlock_address {shlex.quote(address)} --reason 'security probe cleanup'",
                label="clear the probing address's sign-in pause",
            )
        rc, out = vm.manage(
            f"unlock_account {shlex.quote(user)} --reason 'security probe cleanup'",
            label="unlock the throwaway account",
        )
        cleaned = rc == 0
        rep.check(
            cleaned or cfg.dry,
            f"throwaway account {user} unlocked after the check ({out.strip()[-80:]})",
            f"could not unlock {user}: {out.strip()[-160:]}; run clinic-manage unlock_account {user} --reason 'security probe cleanup'",
        )


# --- section 7: misc -----------------------------------------------------------------------------


def tls_details(ctx: Ctx) -> None:
    rep, cfg = ctx.rep, ctx.cfg
    if cfg.scheme != "https":
        rep.skipped("TLS details (base URL is not https)")
        return
    if cfg.dry:
        print(
            f"PLAN\t[tls] handshake with {cfg.host}:{cfg.port} (unverified), then verified against its own certificate; TLS1.0/1.1/1.2/1.3 acceptance tests",
            flush=True,
        )
        return
    der = None
    try:
        raw = socket.create_connection((cfg.host, cfg.port), timeout=cfg.timeout)
        with ctx_unverified().wrap_socket(raw, server_hostname=cfg.sni or cfg.host) as s:
            der = s.getpeercert(binary_form=True)
            version, cipher = s.version(), s.cipher()
    except OSError as e:
        rep.bad(f"TLS handshake failed: {e}")
        return
    rep.note(f"negotiated: {version}, cipher {cipher[0]} ({cipher[2]} bits)")
    rep.check(
        version in ("TLSv1.3", "TLSv1.2"),
        f"negotiated protocol is {version}",
        f"negotiated protocol is {version}",
    )
    # ALPN offer (information only)
    try:
        c2 = ctx_unverified()
        c2.set_alpn_protocols(["h2", "http/1.1"])
        with c2.wrap_socket(
            socket.create_connection((cfg.host, cfg.port), timeout=cfg.timeout),
            server_hostname=cfg.sni or cfg.host,
        ) as s2:
            rep.note(f"ALPN selected by the server: {s2.selected_alpn_protocol()}")
    except OSError:
        pass
    # certificate details: verify the server against its own certificate to get a parsed dict
    pem = ssl.DER_cert_to_PEM_cert(der)
    info: dict = {}
    with tempfile.TemporaryDirectory() as td:
        path = os.path.join(td, "server.pem")
        with open(path, "w") as fh:
            fh.write(pem)
        try:
            v = ssl.create_default_context(cafile=path)
            v.check_hostname = False
            v.verify_flags &= ~ssl.VERIFY_X509_STRICT
            with v.wrap_socket(
                socket.create_connection((cfg.host, cfg.port), timeout=cfg.timeout),
                server_hostname=cfg.sni or cfg.host,
            ) as s3:
                info = s3.getpeercert() or {}
        except (OSError, ssl.SSLError):
            try:
                info = ssl._ssl._test_decode_cert(path)  # type: ignore[attr-defined]
            except Exception:
                info = {}

    def flat(rdn: object) -> str:
        return ", ".join("=".join(kv) for part in (rdn or ()) for kv in part)  # type: ignore[union-attr]

    subj, issuer = flat(info.get("subject")), flat(info.get("issuer"))
    san = ", ".join(f"{k}:{v}" for k, v in info.get("subjectAltName", ()))
    na, nb = info.get("notAfter"), info.get("notBefore")
    days = None
    if na:
        days = (ssl.cert_time_to_seconds(na) - time.time()) / 86400
    self_signed = bool(info) and subj == issuer
    rep.block(
        "TLS certificate",
        f"subject: {subj or '(unparsed)'}\nissuer: {issuer or '(unparsed)'}\nSAN: {san or '(none)'}\nnotBefore: {nb}\nnotAfter: {na}"
        f"\nserial: {info.get('serialNumber')}\nsha256 fingerprint: {hashlib.sha256(der).hexdigest()}\nself-signed (subject == issuer): {self_signed}",
    )
    if days is not None:
        rep.check(
            days > 0,
            f"certificate is within its validity period ({days:.0f} days left)",
            f"certificate expired {-days:.0f} days ago",
        )
    host_ok = cfg.host in san or (cfg.sni and cfg.sni in san)
    rep.check(
        host_ok,
        f"the SAN list covers the name/address used ({cfg.sni or cfg.host})",
        f"the SAN list ({san or 'empty'}) does not cover {cfg.sni or cfg.host}",
    )
    rep.note(
        f"self-signed certificate: {self_signed} (expected on the rig; production needs a publicly trusted certificate, Q-13)"
    )
    try:
        d = ssl.create_default_context()
        with d.wrap_socket(
            socket.create_connection((cfg.host, cfg.port), timeout=cfg.timeout),
            server_hostname=cfg.sni or cfg.host,
        ):
            rep.note("the certificate verified against the system store (not self-signed)")
    except ssl.SSLCertVerificationError as e:
        rep.note(
            f"verification against the system trust store fails as expected for a rig certificate: {e.verify_message}"
        )
    except OSError:
        pass
    # protocol floor / ceiling
    for name, lo, hi in (
        ("TLS 1.0", ssl.TLSVersion.TLSv1, ssl.TLSVersion.TLSv1),
        ("TLS 1.1", ssl.TLSVersion.TLSv1_1, ssl.TLSVersion.TLSv1_1),
        ("TLS 1.2", ssl.TLSVersion.TLSv1_2, ssl.TLSVersion.TLSv1_2),
        ("TLS 1.3", ssl.TLSVersion.TLSv1_3, ssl.TLSVersion.TLSv1_3),
    ):
        try:
            cx = ctx_unverified()
            try:
                cx.set_ciphers("ALL:@SECLEVEL=0")
            except ssl.SSLError:
                pass
            cx.minimum_version, cx.maximum_version = lo, hi
            with cx.wrap_socket(
                socket.create_connection((cfg.host, cfg.port), timeout=cfg.timeout),
                server_hostname=cfg.sni or cfg.host,
            ) as sx:
                res = f"accepted ({sx.cipher()[0]})"
                accepted = True
        except (ssl.SSLError, OSError, ValueError) as e:
            server_side = (
                "ALERT" in str(e).upper()
                or "PROTOCOL_VERSION" in str(e).upper()
                or "HANDSHAKE_FAILURE" in str(e).upper()
            )
            res = f"refused ({'server alert' if server_side else 'not negotiable from this client'}: {str(e)[:60]})"
            accepted = False
        if name in ("TLS 1.0", "TLS 1.1"):
            if accepted:
                rep.lack("Legacy TLS", "TLS 1.2 or newer only", f"{name} is accepted", "P2")
            else:
                rep.ok(f"{name}: {res}")
        else:
            rep.note(f"{name}: {res}")


def ctx_unverified() -> ssl.SSLContext:
    cx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    cx.check_hostname = False
    cx.verify_mode = ssl.CERT_NONE
    return cx


def section_misc(ctx: Ctx) -> None:
    rep, cfg = ctx.rep, ctx.cfg
    rep.h("7. Miscellaneous checks")
    # --- TLS
    tls_details(ctx)
    # --- port 80 and a few other ports
    for port in (80,):
        if cfg.dry:
            print(f"PLAN\t[tcp] connect {cfg.host}:{port} (expected to fail)", flush=True)
            continue
        try:
            s = socket.create_connection((cfg.host, port), timeout=4)
            s.settimeout(4)
            s.sendall(
                f"GET / HTTP/1.1\r\nHost: {cfg.host_header}\r\nConnection: close\r\n\r\n".encode()
            )
            head = s.recv(600).decode("latin-1", "replace").split("\r\n")[0]
            s.close()
            rep.bad(f"port {port} accepts connections ({head}); it was meant to be firewalled shut")
        except TimeoutError:
            rep.ok(
                f"port {port}: connection times out (filtered); there is no HTTP -> HTTPS redirect listener, plain HTTP cannot be used"
            )
        except OSError as e:
            rep.ok(
                f"port {port}: connection fails ({type(e).__name__}); plain HTTP is not offered, so there is no http->https redirect to observe"
            )
    other = {}
    for port in (22, 5432, 6379, 8000, 8001, 8080, 9000):
        if cfg.dry:
            print(f"PLAN\t[tcp] connect {cfg.host}:{port}", flush=True)
            continue
        try:
            socket.create_connection((cfg.host, port), timeout=2).close()
            other[port] = "open"
        except OSError:
            other[port] = "closed/filtered"
    if other:
        exposed = [p for p, v in other.items() if v == "open" and p != 22]
        rep.check(
            not exposed,
            f"no unexpected port answers from the PC (22 is the rig's management channel, 443 the service); checked: {other}",
            f"unexpected open ports on the VM: {exposed} (database or application ports must not be reachable): {other}",
        )
        if other.get(22) == "open":
            rep.note(
                "port 22 (SSH) answers on the LAN-side address: expected for the rig; production plan restricts SSH to a source network/VPN (operations-and-costs.md:54)"
            )
    # --- Host header handling
    c = Client(cfg, "host")
    for path in ("/login/", "/stock/"):
        r = c.request(
            "GET", path, headers={"Host": "evil.example"}, cookies=False, note="Host: evil.example"
        )
        ok = r.status in (400, 421, 404, 444) or (r.status == 0 and r.error)
        rep.check(
            ok or cfg.dry,
            f"GET {path} with Host: evil.example is rejected ({r.short()})",
            f"GET {path} with Host: evil.example was served: {r.short()}",
        )
        if r.header("Location") and "evil.example" in (r.header("Location") or ""):
            rep.bad(
                f"the response to Host: evil.example reflects the foreign host in Location: {r.header('Location')}"
            )
        if "evil.example" in r.text:
            rep.bad(f"the response body reflects the foreign Host header ({path})")
    r = c.get(
        "/login/",
        headers={"X-Forwarded-Host": "evil.example"},
        cookies=False,
        note="X-Forwarded-Host spoof",
    )
    rep.check(
        ("evil.example" not in r.text and "evil.example" not in str(r.headers)) or cfg.dry,
        "X-Forwarded-Host: evil.example is not reflected",
        "X-Forwarded-Host leaks into the response",
    )
    r = c.get(
        "/login/",
        headers={"X-Forwarded-Proto": "http"},
        cookies=False,
        note="X-Forwarded-Proto spoof (nginx must overwrite it)",
    )
    rep.check(
        r.status == 200 or cfg.dry,
        "a client-supplied X-Forwarded-Proto: http is overwritten by nginx (the page is still served over https, no redirect loop)",
        f"X-Forwarded-Proto: http from the client changed the response ({r.short()}): the proxy passes the client's header through while SECURE_PROXY_SSL_HEADER trusts it",
    )
    r = c.get(
        "/login/", headers={"Origin": "https://evil.example"}, cookies=False, note="CORS check"
    )
    rep.check(
        not r.header("Access-Control-Allow-Origin") or cfg.dry,
        "no Access-Control-Allow-Origin is sent for a foreign Origin",
        f"Access-Control-Allow-Origin: {r.header('Access-Control-Allow-Origin')} for a foreign origin",
    )
    for m in ("TRACE", "OPTIONS"):
        r = c.request(m, "/login/", cookies=False, note=f"{m} method")
        if m == "TRACE":
            rep.check(
                r.status != 200 or cfg.dry,
                f"TRACE is not answered with 200 ({r.short()})",
                "TRACE /login/ returned 200",
            )
        else:
            rep.note(f"OPTIONS /login/: {r.short()}, Allow: {r.header('Allow')}")
    # --- DEBUG off, no stack traces
    probes = [
        ("unknown path", "/no-such-page-" + secrets.token_hex(3) + "/", {}),
        ("percent-encoded invalid UTF-8 in the path", "/stock/%ff/", {}),
        ("NUL byte in a query string", "/login/?next=%00", {}),
        ("not-a-uuid in a uuid route", "/people/not-a-uuid/access/", {}),
    ]
    bad_seen = []
    for label, path, hdr in probes:
        r = c.get(path, cookies=False, headers=hdr, note=f"error-page probe: {label}")
        mk = scan_markers(r)
        line = f"{label}: {r.short()}"
        if mk or r.status >= 500:
            bad_seen.append(f"{line} markers={mk}")
        rep.note(line + f" ({len(r.body)} bytes)")
    cs = ctx.session.client if ctx.session and not cfg.dry else None
    if cs is not None:
        r = cs.get(
            "/stock/items/" + str(uuid.uuid4()) + "/", note="signed-in 404/403 for a random item id"
        )
        rep.note(f"signed-in GET of a random item id: {r.short()}")
        if scan_markers(r) or r.status >= 500:
            bad_seen.append(f"signed-in random item id: {r.short()} markers={scan_markers(r)}")
    mp = Client(cfg, "bad-multipart")
    t0 = mp.get("/login/")
    tk = csrf_token(t0.text) or mp.jar.get("csrftoken") or "DRYRUN"
    r = mp.request(
        "POST",
        "/login/",
        headers={
            "Content-Type": "multipart/form-data; boundary=probe",
            "Origin": cfg.origin,
            "Referer": cfg.origin + "/login/",
            "X-CSRFToken": tk,
        },
        body=b'--probe\r\nContent-Disposition: form-data; name="username"\r\n\r\nx\r\n',
        note="malformed multipart body (truncated), valid CSRF header",
    )
    rep.note(f"malformed multipart POST to /login/: {r.short()} ({len(r.body)} bytes)")
    if scan_markers(r) or r.status >= 500:
        bad_seen.append(f"malformed multipart: {r.short()} markers={scan_markers(r)}")
    rep.check(
        not bad_seen or cfg.dry,
        "no stack trace, settings or path disclosure and no 5xx in the 404/400 pages probed (DEBUG is off)",
        "error pages disclose internals or return 5xx: " + " || ".join(bad_seen),
    )
    facts = ctx.facts
    if facts:
        rep.check(
            facts.get("DEBUG") is False,
            "settings on the VM: DEBUG = False",
            f"settings on the VM: DEBUG = {facts.get('DEBUG')}",
        )
        sev = facts.get("server_error_view") or {}
        body = str(sev.get("body", ""))
        rep.check(
            sev.get("status") == 500 and not any(m in body for m in LEAK_MARKERS),
            f"the application's 500 handler renders a bare page with no internals (rendered offline on the VM: status {sev.get('status')}, {len(body)} bytes: {body[:90]!r})",
            f"the 500 handler output needs a look: {sev}",
        )
        rep.note(
            "a real 500 cannot be triggered without a defect; the 500 body was rendered by calling django.views.defaults.server_error on the VM instead"
        )
    else:
        rep.note(
            "no settings snapshot from the VM, so DEBUG is inferred only from the absence of debug pages above"
        )
    # --- static files and sensitive paths
    sf = (facts.get("static_files") or []) if facts else []
    if sf:
        sp = "/" + str(facts.get("STATIC_URL", "static/")).strip("/") + "/" + sf[0]
        r = c.get(sp, cookies=False, note="known static file")
        rep.check(
            r.status == 200 or cfg.dry,
            f"static file {sp} is served ({r.status}, {len(r.body)} bytes, {r.header('Content-Type')}, Cache-Control {r.header('Cache-Control')})",
            f"the collected static file {sp} is not served: {r.short()}",
        )
        if r.status == 200 and (r.header("X-Content-Type-Options") or "").lower() != "nosniff":
            rep.lack(
                "nosniff on static files",
                "nosniff everywhere (SECURE_CONTENT_TYPE_NOSNIFF only covers Django responses)",
                f"{sp} is served without X-Content-Type-Options",
                "P3",
            )
    elif facts:
        rep.bad(
            f"the VM has no collected static files ({facts.get('static_file_count', 0)} under {facts.get('STATIC_ROOT')}); the UI would render unstyled (collectstatic not run?)"
        )
    else:
        rep.note("no static file known (no VM facts); skipped the served-file check")
    r = c.get("/static/", cookies=False, note="static directory listing")
    rep.check(
        (r.status in (301, 302, 403, 404) and "Index of" not in r.text) or cfg.dry,
        f"/static/ shows no directory listing ({r.short()})",
        f"/static/ may list files: {r.short()}",
    )
    if sf:
        d = (
            "/"
            + str(facts.get("STATIC_URL", "static/")).strip("/")
            + "/"
            + sf[0].rsplit("/", 1)[0]
            + "/"
            if "/" in sf[0]
            else None
        )
        if d:
            r = c.get(d, cookies=False, note="static sub-directory listing")
            rep.check(
                "Index of" not in r.text or cfg.dry,
                f"{d} shows no directory listing ({r.short()})",
                f"{d} lists files",
            )
    for p in (
        "/robots.txt",
        "/favicon.ico",
        "/.env",
        "/.git/HEAD",
        "/admin/",
        "/api/",
        "/healthz",
        "/health/",
        "/media/",
    ):
        r = c.get(p, cookies=False, note="common-exposure check (single GET)")
        served = r.status == 200 and not is_login_page(r)
        if p in ("/.env", "/.git/HEAD") and served:
            rep.bad(f"{p} is served ({len(r.body)} bytes)")
        elif served:
            rep.note(f"{p} answers 200 ({len(r.body)} bytes, {r.header('Content-Type')})")
        else:
            rep.ok(f"{p}: {r.short()}")
    # --- request size limit
    a = Client(cfg, "upload")
    for size, label in (
        (11 * 1024 * 1024, "11 MiB (over the 10 MiB limit)"),
        (9 * 1024 * 1024, "9 MiB (under the limit; control)"),
    ):
        status, hdrs, head, ended = a.raw_upload("/login/", size, note=label)
        if cfg.dry:
            continue
        banner = head.decode("latin-1", "replace")
        if size > 10 * 1024 * 1024:
            if status == 413:
                rep.ok(
                    f"POST of {label} to /login/ (unauthenticated) is rejected with 413 by the proxy ({ended}); Server: {hdrs.get('Server') or hdrs.get('server')}"
                )
                if re.search(r"nginx/\d", banner):
                    rep.lack(
                        "Server banner",
                        "no version in error pages",
                        "the 413 page names the nginx version",
                        "P3",
                    )
            elif status is None:
                rep.note(
                    f"POST of {label}: the connection was cut with no readable response ({ended}); consistent with early rejection but the status was not captured"
                )
            else:
                rep.bad(
                    f"POST of {label} was not rejected with 413: {status} ({ended}); body limit missing at the proxy"
                )
        else:
            via = ""
            if status is None and shutil.which("curl"):
                # The raw client can lose the response when the server answers early and resets the
                # connection while the body is still being sent; ask curl, which reads it properly.
                with tempfile.NamedTemporaryFile(delete=False) as body:
                    body.write(b"a" * size)
                try:
                    out = subprocess.run(
                        [
                            "curl",
                            "-ks",
                            "--max-time",
                            "60",
                            "-o",
                            os.devnull,
                            "-w",
                            "%{http_code}",
                            "-H",
                            f"Host: {ctx.cfg.host_header}",
                            "-H",
                            "Content-Type: application/x-www-form-urlencoded",
                            "--data-binary",
                            f"@{body.name}",
                            f"{ctx.cfg.scheme}://{ctx.cfg.host}:{ctx.cfg.port}/login/",
                        ],
                        capture_output=True,
                        text=True,
                        check=False,
                    ).stdout.strip()
                    status = int(out) if out.isdigit() and int(out) else None
                    via = " [raw client got no readable response; confirmed with curl]"
                finally:
                    os.unlink(body.name)
            rep.check(
                status in (403, 400),
                f"control: POST of {label} passes the proxy and reaches the application, which refuses it ({status}, the CSRF check){via}",
                f"control POST of {label} returned {status} ({ended})",
            )
    # --- fixation, logout, open redirect
    section_session_lifecycle(ctx)


def section_session_lifecycle(ctx: Ctx) -> None:
    rep, cfg = ctx.rep, ctx.cfg
    if ctx.clerk is None:
        rep.skipped("session fixation, logout and open-redirect checks (no signed-in persona)")
        return
    attacker = secrets.token_hex(16)
    s = sign_in(
        cfg,
        rep,
        ctx.clerk,
        ctx.totp,
        label="lifecycle",
        next_url="//evil.example/phish",
        preset_session=attacker,
    )
    if not s.ok:
        rep.bad(f"lifecycle checks: could not sign in again ({s.detail})")
        return
    # open redirect via next=
    loc = s.first_location
    rep.check(
        ("evil.example" not in loc) or cfg.dry,
        f"sign-in with next=//evil.example/phish ignores the foreign target (redirected to {loc!r})",
        f"open redirect: sign-in with next=//evil.example/phish redirected to {loc!r}",
    )
    # fixation
    final = s.session_final
    rep.check(
        (bool(final) and final != attacker) or cfg.dry,
        "session fixation: the session id after sign-in differs from the id the client presented before it",
        f"session fixation: the presented sessionid {attacker[:6]}... survived sign-in",
    )
    if s.mfa_used and s.session_after_password and s.session_final:
        rep.check(
            s.session_after_password != s.session_final or cfg.dry,
            "the session id also changes at the second (MFA) step",
            "the session id did not change at the MFA step",
        )
    probe = Client(cfg, "fixation-replay")
    probe.jar["sessionid"] = attacker
    g = probe.get("/covers/", note="replay the pre-sign-in (attacker-chosen) session id")
    rep.check(
        g.status in REDIRECTS or g.status in (401, 403) or cfg.dry,
        f"the attacker-chosen session id is not authenticated after the victim signs in ({g.short()})",
        f"the pre-sign-in session id grants access: {g.short()}",
    )
    # logout invalidates the session server-side
    c = s.client
    old = c.jar.get("sessionid")
    page = c.get("/covers/")
    tok = csrf_token(page.text) or c.jar.get("csrftoken") or "DRYRUN"
    lo = c.post_form("/logout/", {}, token=tok, note="sign out")
    rep.check(
        lo.status in REDIRECTS or cfg.dry,
        f"POST /logout/ signs out ({lo.short()})",
        f"POST /logout/ returned {lo.short()}",
    )
    replay = Client(cfg, "logout-replay")
    if old:
        replay.jar["sessionid"] = old
    g2 = replay.get("/covers/", note="replay the session cookie captured before logout")
    rep.check(
        g2.status in REDIRECTS or g2.status in (401, 403) or cfg.dry,
        f"after logout the old session cookie is rejected ({g2.short()})",
        f"the old session cookie still works after logout: {g2.short()} (the session row was not invalidated)",
    )
    gl = Client(cfg, "logout-get")
    gl.jar.update(c.jar)
    # GET /logout/ must not sign out (405)
    g3 = Client(cfg, "logout-get").get("/logout/", cookies=False, note="GET /logout/ (anonymous)")
    rep.note(f"GET /logout/: {g3.short()} (sign-out is POST-only: require_POST)")


# --- persona matrix ------------------------------------------------------------------------------


def section_matrix(ctx: Ctx) -> None:
    rep, cfg = ctx.rep, ctx.cfg
    rep.h("Authorization sample: GET every route as each synthetic persona (no redirects followed)")
    if ctx.args.no_matrix:
        rep.skipped("persona matrix (--no-matrix)")
        return
    people = [p for p in ctx.personas if p.username != "syn-probe-throwaway"][
        : ctx.args.max_personas
    ]
    if not people:
        rep.skipped("persona matrix (no personas)")
        return
    results: dict[str, dict[str, str]] = {}
    notes = []
    sessions: dict[str, Session] = {}
    for p in people:
        if ctx.clerk and p.username == ctx.clerk.username and ctx.session and ctx.session.ok:
            sessions[p.username] = ctx.session
            continue
        s = sign_in(cfg, rep, p, ctx.totp, label=f"persona-{p.short}")
        sessions[p.username] = s
        if not s.ok:
            notes.append(f"{p.username}: {s.detail}")
    live = [p for p in people if sessions.get(p.username) and sessions[p.username].ok]
    server_errors = []
    for r in ctx.routes:
        path = r["sample"]
        if not path or r["pattern"].startswith("logout"):
            continue
        row = {}
        for p in live:
            g = sessions[p.username].client.get(path, note=f"authorization sample as {p.username}")
            row[p.username] = str(g.status) if not g.error else "ERR"
            if g.status >= 500 or scan_markers(g):
                server_errors.append(f"{p.username} GET {path}: {g.short()} {scan_markers(g)}")
        results[path] = row
    header = f"{'route':<62}" + "".join(f"{p.short:<14}" for p in live)
    lines = [header] + [
        f"{path:<62}" + "".join(f"{row.get(p.username, '-'):<14}" for p in live)
        for path, row in results.items()
    ]
    rep.block(
        "Status of GET <route> per persona (capabilities: "
        + "; ".join(f"{p.short}={','.join(p.capabilities) or '?'}" for p in live)
        + ")",
        "\n".join(lines),
    )
    if notes:
        rep.note("personas that could not sign in: " + " | ".join(notes))
    rep.check(
        not server_errors,
        f"no 5xx and no internals in {sum(len(r) for r in results.values())} signed-in GETs across {len(live)} personas",
        "5xx or leaks for signed-in GETs: " + " || ".join(server_errors[:6]),
    )
    # a rule that is stated in the code: /people/ needs user.manage
    breaches = []
    for p in live:
        if p.capabilities and "user.manage" not in p.capabilities:
            for path in ("/people/", "/people/new/"):
                if results.get(path, {}).get(p.username) == "200":
                    breaches.append(f"{p.username} reached {path}")
    rep.check(
        not breaches,
        "personas without user.manage get no 200 from /people/ or /people/new/",
        "authorization breach: " + "; ".join(breaches),
    )
    for p in live:
        if p.capabilities and "user.manage" in p.capabilities:
            rep.note(
                f"{p.username} holds user.manage: /people/ -> {results.get('/people/', {}).get(p.username)}"
            )


# --- final tables --------------------------------------------------------------------------------


def final_tables(ctx: Ctx) -> None:
    rep = ctx.rep
    rep.h("Run notes")
    f = ctx.facts
    if f:
        keep = {
            k: f[k]
            for k in (
                "DEBUG",
                "ALLOWED_HOSTS",
                "SECURE_SSL_REDIRECT",
                "SECURE_HSTS_SECONDS",
                "SESSION_COOKIE_AGE",
                "PASSWORD_HASHER_0",
                "CLINIC_MAX_FAILED_SIGN_INS",
                "CLINIC_LOCKOUT_MINUTES",
                "SILENCED_SYSTEM_CHECKS",
                "SETTINGS_MODULE",
            )
            if k in f
        }
        rep.block(
            "Selected settings read from the VM (no secrets)",
            json.dumps(keep, indent=2, default=str),
        )
    md = [
        "## What the application lacks",
        "",
        "Observed by this probe on the staging rig, against `docs/technical-plan/operations-and-costs.md` (\"Security and privacy design\") and the application's own settings. Severity is the probe author's judgement (P1 = exploitable or data-exposing now, P2 = real gap against the plan, P3 = hardening/hygiene).",
        "",
    ]
    if ctx.rep.lacks:
        md += [
            "| Control | Expected | Observed | Severity | Where |",
            "| --- | --- | --- | --- | --- |",
        ]
        order = {"P1": 0, "P2": 1, "P3": 2}
        for r in sorted(ctx.rep.lacks, key=lambda r: (order.get(r["severity"], 9), r["control"])):
            esc = lambda s: s.replace("|", "\\|")  # noqa: E731
            seen = f" (seen on: {r['where']})" if r.get("where") else ""
            md.append(
                f"| {esc(r['control'])} | {esc(r['expected'])} | {esc(r['observed'] + seen)} | {r['severity']} | {esc(r['source'] or '-')} |"
            )
    else:
        md.append("The probe registered no gaps.")
    md += [
        "",
        "Controls the plan lists that this probe did not exercise (they need privileged flows, uploads or host access): re-authentication for payroll export, grants and destructive corrections; upload allow-list and quarantine; log redaction; SSH hardening and source restriction; PostgreSQL not published; secret file ownership; backups. "
        "Known limits already recorded in `docs/application/identity-and-capabilities.md` and not re-tested: the TOTP secret is stored in clear in the database; first-use trust of an authenticator.",
        "",
    ]
    rep.raw("\n".join(md))


# --- main ----------------------------------------------------------------------------------------


def make_cfg(args: argparse.Namespace) -> Cfg:
    u = urlsplit(args.base_url)
    scheme = u.scheme or "https"
    host = u.hostname or ""
    port = u.port or (443 if scheme == "https" else 80)
    default_port = 443 if scheme == "https" else 80
    host_header = args.host_header or (host if port == default_port else f"{host}:{port}")
    return Cfg(
        scheme,
        host,
        port,
        host_header,
        args.host_header.split(":")[0] if args.host_header else None,
        args.timeout,
        args.delay,
        args.dry_run,
        ctx_unverified() if scheme == "https" else None,
    )


def main() -> int:
    try:
        # newline="\n": on Windows the default would end every event line with CRLF
        sys.stdout.reconfigure(encoding="utf-8", errors="replace", newline="\n")  # type: ignore[attr-defined]
    except Exception:
        pass
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--base-url", required=True, help="https://<vm address>")
    ap.add_argument(
        "--host-header",
        help="Host header (and SNI) to use instead of the address, if ALLOWED_HOSTS names a DNS name",
    )
    ap.add_argument("--logins", help="synthetic logins JSON written by the world seeder")
    ap.add_argument("--persona", help="username of the persona to use as the sampled clerk")
    ap.add_argument(
        "--totp-script",
        help="deploy/world/totp.py (used for a cross-check only; the TOTP is computed in-process)",
    )
    ap.add_argument("--common-sh", help="deploy/lib/common.sh (enables VM console access)")
    ap.add_argument(
        "--bash", help="path of the bash that sources common.sh (default: first bash on PATH)"
    )
    ap.add_argument("--routes-file", help="file holding @@ROUTE@@ lines (instead of asking the VM)")
    ap.add_argument(
        "--no-vm",
        action="store_true",
        help="do not use the VM console (no route enumeration, no throwaway account)",
    )
    ap.add_argument(
        "--dry-run", action="store_true", default=os.environ.get("RIG_PROBE_DRY") == "1"
    )
    ap.add_argument("--skip-ratelimit", action="store_true")
    ap.add_argument("--no-matrix", action="store_true")
    ap.add_argument("--max-personas", type=int, default=6)
    ap.add_argument(
        "--sections",
        default="1,2,3,5,6,7,8",
        help="comma list: 1 routes, 2 anonymous, 3 headers/cookies, 5 csrf, 6 rate limit, 7 misc, 8 persona matrix",
    )
    ap.add_argument("--throwaway-user", default="syn-probe-throwaway")
    ap.add_argument(
        "--pace",
        type=float,
        default=3.2,
        help="seconds between sign-in attempts in the lockout check, so the proxy limit (20 a minute) does not mask the application's own behaviour",
    )
    ap.add_argument("--delay", type=float, default=0.05)
    ap.add_argument("--timeout", type=float, default=20.0)
    args = ap.parse_args()
    args.section_set = {int(x) for x in args.sections.split(",") if x.strip().isdigit()}
    if args.skip_ratelimit:
        args.section_set.discard(6)

    cfg = make_cfg(args)
    rep = Reporter(args.dry_run)
    vm = Vm(args.common_sh, args.dry_run, args.throwaway_user, args.bash)
    ctx = Ctx(cfg, rep, vm, args)
    ctx.personas = load_personas(args.logins)
    if args.dry_run:
        print(
            f"PLAN\tbase {cfg.scheme}://{cfg.host}:{cfg.port}  Host header {cfg.host_header}  personas in logins file: {len(ctx.personas)}",
            flush=True,
        )

    steps = []
    if ctx.want(1):
        steps.append(("route enumeration", section_routes))
    steps.append(("VM facts", section_facts))
    if ctx.want(2):
        steps.append(("anonymous access", section_anonymous))
    if ctx.want(3):
        steps.append(("headers/cookies anonymous", section_headers_cookies_anon))
    if ctx.want(3) or ctx.want(5) or ctx.want(7) or ctx.want(8):
        steps.append(("sign-in", section_signin))
    if ctx.want(3):
        steps.append(("headers/cookies signed in", section_headers_cookies_authed))
    if ctx.want(5):
        steps.append(("csrf", section_csrf))
    if ctx.want(7):
        steps.append(("misc", section_misc))
    if ctx.want(8):
        steps.append(("persona matrix", section_matrix))
    if ctx.want(6):
        steps.append(("rate limit", section_ratelimit))
    rc = 0
    try:
        # reachability first: nothing else makes sense if the VM does not answer
        if not args.dry_run:
            probe = Client(cfg, "reach").get("/login/")
            if probe.error:
                rep.bad(
                    f"the application is not reachable at {cfg.scheme}://{cfg.host}:{cfg.port}: {probe.error}"
                )
                rep.block(
                    "Not run", "The probe could not reach the application, so no check was made."
                )
                final_tables(ctx)
                return 0
        for name, fn in steps:
            try:
                fn(ctx)
            except Unreachable as e:
                rep.bad(f"section '{name}' aborted: {e}")
                break
            except Exception as e:  # keep going: one broken check must not hide the others
                tb = traceback.format_exc(limit=6)
                rep.note(f"ERROR in section '{name}': {type(e).__name__}: {e}")
                rep.block(f"traceback of the error in section '{name}'", tb)
                prog(f"section {name} failed: {e}")
        final_tables(ctx)
    except Exception as e:  # pragma: no cover
        rep.note(f"ERROR: {type(e).__name__}: {e}")
        rc = 3
    return rc


def section_facts(ctx: Ctx) -> None:
    rep = ctx.rep
    if ctx.args.no_vm or not ctx.vm.available:
        rep.note(
            "no VM console access: settings snapshot, static files and `check --deploy` skipped"
        )
        return
    rep.h("VM facts (read-only console commands)")
    rc, out = ctx.vm.shell_py(
        FACTS_SRC,
        "read selected settings (no secrets), collected static files and the 500 handler output",
    )
    facts = marked(out, "@@FACTS@@")
    if facts:
        ctx.facts = facts[0]
        rep.note(
            "settings snapshot read from the VM through clinic-manage shell (settings module: "
            + str(ctx.facts.get("SETTINGS_MODULE"))
            + ")"
        )
    else:
        rep.note(f"could not read settings from the VM (rc={rc}): {out.strip()[-250:]}")
    rc, out = ctx.vm.run(
        'sudo -n clinic-manage check --deploy 2>&1; echo "exit=$?"',
        label="manage.py check --deploy",
    )
    if not ctx.cfg.dry:
        rep.block(
            "manage.py check --deploy on the VM (silenced checks do not appear)",
            out.strip() or "(no output)",
        )
        issues = re.search(r"System check identified (\d+) issue", out)
        if issues:
            rep.note(f"check --deploy reports {issues.group(1)} issue(s) (see the block above)")
        elif "no issues" in out.lower():
            rep.ok("manage.py check --deploy: System check identified no issues")


if __name__ == "__main__":
    sys.exit(main())
