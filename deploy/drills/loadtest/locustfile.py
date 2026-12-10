"""Load drill for the staging rig: synthetic clerks working the real screens over real HTTP.

Run from the PC (Locust 2.x; the lead pins the version):

    RIG_LOGINS=/path/to/logins.json uv run --with locust==<ver> locust \
        -f deploy/drills/loadtest/locustfile.py --headless -u 12 -r 2 -t 10m \
        --host https://<vm-ip> --csv rig-load

    RIG_SMOKE=1 ...same command with -u 2 -t 3m: every task once per user, then it exits.

``RIG_LOGINS`` is the JSON written by ``seed_world.py --size load --logins-out``. Each simulated
user signs in with one ``syn-load-NN`` account (otherwise ``syn-clerk-N``), fetches the real
forms, reads the field names, hidden ``version`` and ``key`` values and the CSRF token from the
HTML, and posts them back. Nothing is hard-coded about the application beyond its URLs and the
form field names it publishes. The certificate is self-signed, so TLS is not verified.

What each request is called (``name=``), so the CSV gives the error rate and p95 per operation:

* ``<task> <step> (form)`` for a GET and ``<task> <step>`` for the POST of that step;
* ``TASK <task>`` is one row per finished task with its whole elapsed time;
* ``BUSY-retry <name>`` a RETRYABLE_BUSY page, HTTP 503 or a deadlock text: recorded as a
  success of its own and the same POST (same operation key) is sent again, up to 3 times;
* ``CONFLICT-409 <name>`` HTTP 409 where the workload does not expect it (also a failure);
* ``EXPECTED <reason>: <name>`` a business refusal the contract allows under this workload
  (another clerk verified the delivery first; the till already has today's close);
* ``SKIP <what>`` a task left out for a stated reason (no other clerk's delivery waiting; the
  issue screen is not in this build). Success rows, so they never read as errors.

Anything else unexpected (cash not covered, stale draft, a 500, a missing field) is a failure.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import random
import re
import struct
import time
import uuid
import warnings
from collections.abc import Callable
from datetime import date, timedelta
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import gevent
from locust import HttpUser, between, events
from locust.exception import StopUser

# The rig certificate is self-signed; say so once rather than on every request.
warnings.filterwarnings("ignore", message="Unverified HTTPS request")

SMOKE = os.environ.get("RIG_SMOKE", "") not in ("", "0")
LOGINS_PATH = os.environ.get("RIG_LOGINS", "")
MAX_BUSY_RETRIES = 3
BUSY_TEXT = ("database was busy", "deadlock", "could not serialize")
ERROR_DIV = re.compile(r'<div[^>]*(?:class="errorlist"|role="alert")[^>]*>(.*?)</div>', re.S)
ERROR_PARAGRAPH = re.compile(r'<p[^>]*(?:class="[^"]*errorlist|role="alert")[^>]*>(.*?)</p>', re.S)
TAGS = re.compile(r"<[^>]+>")


# --- credentials ------------------------------------------------------------------------------


ISSUE_ITEMS = int(os.environ.get("RIG_ISSUE_ITEMS", "0"))  # 0 = any load item; N = the first N only


def _load_accounts() -> tuple[list[dict[str, Any]], float]:
    if not LOGINS_PATH or not Path(LOGINS_PATH).is_file():
        raise RuntimeError(
            "RIG_LOGINS must name the logins JSON written by seed_world.py --logins-out "
            f"(got {LOGINS_PATH!r})."
        )
    body = json.loads(Path(LOGINS_PATH).read_text(encoding="utf-8"))
    usable = [a for a in body["accounts"] if a.get("password")]
    load = sorted(
        (a for a in usable if a["username"].startswith("syn-load-")), key=lambda a: a["username"]
    )
    clerks = sorted(
        (a for a in usable if a["username"].startswith("syn-clerk-")), key=lambda a: a["username"]
    )
    pool = load or clerks
    if not pool:
        raise RuntimeError("The logins file holds no syn-load-NN or syn-clerk-N account.")
    stamp = body.get("generated_at", "")
    try:
        from datetime import datetime

        generated = datetime.fromisoformat(stamp).timestamp()
    except ValueError:
        generated = 0.0
    return pool, generated


ACCOUNTS, LOGINS_WRITTEN_AT = _load_accounts()
_NEXT_ACCOUNT = 0
_LAST_STEP: dict[str, int] = {}  # per account: the last 30-second step this run used


def next_account() -> dict[str, Any]:
    global _NEXT_ACCOUNT
    account = ACCOUNTS[_NEXT_ACCOUNT % len(ACCOUNTS)]
    _NEXT_ACCOUNT += 1
    return account


def totp_code(secret: str, step: int) -> str:
    """RFC 6238, HMAC-SHA1, 6 digits, 30 s: as clinic.identity.totp and deploy/world/totp.py."""
    key = base64.b32decode(secret, casefold=True)
    digest = hmac.new(key, struct.pack(">Q", step), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    number = struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF
    return str(number % 10**6).zfill(6)


# --- reading the HTML -------------------------------------------------------------------------


class Form:
    def __init__(self, action: str, method: str) -> None:
        self.action = action
        self.method = method
        self.fields: dict[str, str] = {}
        self.selects: dict[str, list[tuple[str, str, bool]]] = {}
        self.buttons: list[tuple[str, str]] = []
        self.checkboxes: set[str] = set()

    def payload(self, **values: str) -> dict[str, str]:
        """What a browser would send: every input as drawn, every select as chosen, then the
        values this task decided on."""
        body = dict(self.fields)
        for name, options in self.selects.items():
            chosen = next((value for value, _, selected in options if selected), None)
            body[name] = chosen if chosen is not None else (options[0][0] if options else "")
        body.update(values)
        return body

    def options(self, name: str) -> list[tuple[str, str]]:
        return [(value, text) for value, text, _ in self.selects.get(name, [])]


class Page(HTMLParser):
    """Forms, links and table rows of one HTML page (standard library only)."""

    def __init__(self, html: str) -> None:
        super().__init__(convert_charrefs=True)
        self.forms: list[Form] = []
        self.links: list[tuple[str, str]] = []
        self.rows: list[dict[str, Any]] = []
        self._form: Form | None = None
        self._select: str | None = None
        self._option: list[Any] | None = None
        self._link: list[str] | None = None
        self._row: dict[str, Any] | None = None
        self._textarea: str | None = None
        self.feed(html)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = {key: value or "" for key, value in attrs}
        if tag == "form":
            self._form = Form(a.get("action", ""), a.get("method", "get").lower())
            self.forms.append(self._form)
        elif tag == "input" and self._form is not None and a.get("name"):
            kind = a.get("type", "text").lower()
            if kind in ("checkbox", "radio"):
                self._form.checkboxes.add(a["name"])
                if "checked" in a:
                    self._form.fields[a["name"]] = a.get("value", "on")
            elif kind not in ("submit", "button", "file", "image"):
                self._form.fields[a["name"]] = a.get("value", "")
        elif tag == "select" and self._form is not None and a.get("name"):
            self._select = a["name"]
            self._form.selects[self._select] = []
        elif tag == "option" and self._form is not None and self._select:
            self._option = [a.get("value"), "", "selected" in a]
        elif tag == "textarea" and self._form is not None and a.get("name"):
            self._textarea = a["name"]
            self._form.fields[self._textarea] = ""
        elif tag == "button" and self._form is not None and a.get("name"):
            self._form.buttons.append((a["name"], a.get("value", "")))
        elif tag == "a" and a.get("href"):
            self._link = [a["href"], ""]
        elif tag == "tr":
            self._row = {"links": [], "text": ""}

    def handle_endtag(self, tag: str) -> None:
        if tag == "form":
            self._form = None
        elif tag == "select":
            self._select = None
        elif tag == "textarea":
            self._textarea = None
        elif tag == "option" and self._option is not None and self._form and self._select:
            value, text, selected = self._option
            text = " ".join(text.split())
            self._form.selects[self._select].append(
                (text if value is None else value, text, selected)
            )
            self._option = None
        elif tag == "a" and self._link is not None:
            self.links.append((self._link[0], " ".join(self._link[1].split())))
            if self._row is not None:
                self._row["links"].append(self._link[0])
            self._link = None
        elif tag == "tr" and self._row is not None:
            self._row["text"] = " ".join(self._row["text"].split())
            self.rows.append(self._row)
            self._row = None

    def handle_data(self, data: str) -> None:
        if self._option is not None:
            self._option[1] += data
        if self._link is not None:
            self._link[1] += data
        if self._row is not None:
            self._row["text"] += data
        if self._textarea and self._form is not None:
            self._form.fields[self._textarea] += data

    def form_with(self, field: str) -> Form:
        for form in self.forms:
            if field in form.fields or field in form.selects or field in form.checkboxes:
                return form
        raise TaskFailed(f"no form with a '{field}' field on the page")


# --- results and failures ---------------------------------------------------------------------


class TaskFailed(Exception):
    """An unexpected result: the step is already recorded as a failure; the task stops."""


class TaskEnded(Exception):
    """The task could not run, or ended early for a reason the contract allows."""


class Result:
    def __init__(self, status: int, location: str, text: str, kind: str, detail: str) -> None:
        self.status, self.location, self.text, self.kind, self.detail = (
            status,
            location,
            text,
            kind,
            detail,
        )


def page_error(text: str) -> str:
    """The error the page states (a form's error summary and field errors, or the error page's
    alert), else empty."""
    blocks = [*ERROR_DIV.findall(text), *ERROR_PARAGRAPH.findall(text)]
    messages = [" ".join(TAGS.sub(" ", block).split()) for block in blocks]
    return "; ".join(dict.fromkeys(m for m in messages if m))[:240]


def note(
    kind: str, name: str, *, milliseconds: float = 0.0, exception: Exception | None = None
) -> None:
    events.request.fire(
        request_type=kind,
        name=name,
        response_time=milliseconds,
        response_length=0,
        response=None,
        context={},
        exception=exception,
    )


# --- the simulated clerk ----------------------------------------------------------------------


class Clerk(HttpUser):
    abstract = True
    wait_time = between(1, 3)

    # -- session ---------------------------------------------------------------------------

    def on_start(self) -> None:
        self.account = next_account()
        self.username = self.account["username"]
        self.caps = set(self.account.get("capabilities", []))
        self.client.verify = False
        self.till_id: str | None = None
        self.closed_today = False
        self.sequence = 0
        self.issue_available: bool | None = None
        self.skipped: set[str] = set()
        digits = re.search(r"(\d+)$", self.username)
        self.till_name = f"SYN Load Till {int(digits.group(1)):02d}" if digits else ""
        # Contention mode: every clerk posts to ONE till, so cash-account locks, the non-negative
        # check and idempotency keys are exercised by concurrent writers (default: one till each).
        shared_till = os.environ.get("RIG_SHARED_TILL", "")
        if shared_till:
            self.till_name = shared_till
        try:
            self.sign_in()
        except TaskFailed:
            raise StopUser from None
        if SMOKE:
            self.smoke()
            raise StopUser

    def unique(self, prefix: str) -> str:
        self.sequence += 1
        return f"{prefix}-{self.username[4:]}-{uuid.uuid4().hex[:8]}-{self.sequence}"

    def can(self, *names: str) -> bool:
        return not self.caps or all(name in self.caps for name in names)

    # -- one HTTP exchange -----------------------------------------------------------------

    def send(
        self,
        method: str,
        path: str,
        name: str,
        *,
        data: dict[str, str] | None = None,
        expected: dict[str, str] | None = None,
        ok: tuple[int, ...] = (200, 302),
    ) -> Result:
        """One request, classified. BUSY is retried with the same body (same operation key).

        ``expected`` maps a text found in the page's error to the reason that makes it an
        allowed business refusal under this workload (recorded as EXPECTED, not a failure).
        """
        attempts = 0
        while True:
            headers = {"Referer": self.host.rstrip("/") + (path if path.startswith("/") else "/")}
            with self.client.request(
                method,
                path,
                name=name,
                data=data,
                headers=headers,
                allow_redirects=False,
                catch_response=True,
            ) as response:
                text = response.text if response.status_code else ""
                location = response.headers.get("Location", "")
                result = self.classify(response.status_code, location, text, ok, expected or {})
                if result.kind == "busy" and attempts < MAX_BUSY_RETRIES:
                    self.rename(response, f"BUSY-retry {name}")
                    response.success()
                elif result.kind in ("ok", "expected"):
                    if result.kind == "expected":
                        self.rename(response, f"EXPECTED {result.detail}: {name}")
                    response.success()
                else:
                    if result.kind == "conflict":
                        self.rename(response, f"CONFLICT-409 {name}")
                    response.failure(f"{result.kind}: {result.detail}")
            if result.kind == "busy" and attempts < MAX_BUSY_RETRIES:
                attempts += 1
                gevent.sleep(random.uniform(0.2, 0.6) * attempts)
                continue
            if result.kind not in ("ok", "expected"):
                raise TaskFailed(f"{name}: {result.kind}: {result.detail}")
            return result

    @staticmethod
    def rename(response: Any, name: str) -> None:
        meta = getattr(response, "request_meta", None)
        if isinstance(meta, dict):
            meta["name"] = name

    @staticmethod
    def classify(
        status: int, location: str, text: str, ok: tuple[int, ...], expected: dict[str, str]
    ) -> Result:
        lowered = text.lower()
        error = page_error(text) if status != 302 else ""
        if status == 503 or any(token in lowered for token in BUSY_TEXT):
            return Result(status, location, text, "busy", error or f"HTTP {status}")
        # Where the page states the refusal: a form's error summary, or the whole error page.
        haystack = (error + " " + (lowered if status in (403, 404, 409) else "")).lower()
        for fragment, reason in expected.items():
            if fragment.lower() in haystack:
                return Result(status, location, text, "expected", reason)
        if status == 409:
            return Result(status, location, text, "conflict", error)
        if status in ok:
            return Result(status, location, text, "ok", "")
        return Result(status, location, text, "refused", error or f"HTTP {status}")

    def get_page(self, path: str, name: str, *, ok: tuple[int, ...] = (200,)) -> Page:
        result = self.send("GET", path, name, ok=ok)
        return Page(result.text)

    def post_form(
        self,
        form: Form,
        fallback: str,
        name: str,
        values: dict[str, str],
        *,
        expected: dict[str, str] | None = None,
    ) -> Result:
        path = form.action or fallback
        return self.send(
            "POST", path, name, data=form.payload(**values), expected=expected, ok=(302,)
        )

    # -- task bookkeeping ------------------------------------------------------------------

    def run_task(self, label: str, work: Callable[[], None]) -> None:
        """One ``TASK <label>`` row with the whole elapsed time; failure if any step failed."""
        started = time.perf_counter()
        try:
            work()
        except TaskFailed as error:
            note(
                "AGG",
                f"TASK {label}",
                milliseconds=(time.perf_counter() - started) * 1000,
                exception=error,
            )
        except TaskEnded:
            return
        else:
            note("AGG", f"TASK {label}", milliseconds=(time.perf_counter() - started) * 1000)

    def skip(self, reason: str) -> None:
        """Record a left-out task once per user and reason (a success row, never an error)."""
        if reason not in self.skipped:
            self.skipped.add(reason)
            note("INFO", f"SKIP {reason}")

    # -- sign-in ---------------------------------------------------------------------------

    def sign_in(self) -> None:
        page = self.get_page("/login/", "login (form)")
        form = page.form_with("username")
        self.send(
            "POST",
            form.action or "/login/",
            "login",
            ok=(302,),
            data=form.payload(username=self.username, password=self.account["password"]),
        )
        secret = self.account.get("totp_secret")
        if not secret:
            return
        # A code works once. Wait out the step the seed or another user of this account used.
        written = LOGINS_WRITTEN_AT + 62
        if time.time() < written:
            gevent.sleep(written - time.time())
        for attempt in range(3):
            step = int(time.time()) // 30
            if step <= _LAST_STEP.get(self.username, -1):
                gevent.sleep(30 - (time.time() % 30) + 1)
                step = int(time.time()) // 30
            page = self.get_page("/login/mfa/", "login mfa (form)")
            form = page.form_with("code")
            _LAST_STEP[self.username] = step
            try:
                self.send(
                    "POST",
                    form.action or "/login/mfa/",
                    "login mfa",
                    ok=(302,),
                    data=form.payload(code=totp_code(secret, step)),
                )
                return
            except TaskFailed:
                if attempt == 2:
                    raise
                gevent.sleep(30 - (time.time() % 30) + 1)

    # -- operation status ------------------------------------------------------------------

    def confirm_posted(self, result: Result, label: str) -> None:
        """Follow the redirect to Operation status (UI-62) and check the command was posted."""
        if not result.location.startswith("/operations/"):
            raise TaskFailed(
                f"{label}: expected a redirect to Operation status, got "
                f"{result.location or result.status}"
            )
        for attempt in range(4):
            status = self.send("GET", result.location, f"{label} operation status", ok=(200, 302))
            if status.status == 302 and status.location.startswith("/history/"):
                return
            if "Posted as" in status.text:
                return
            if "still being processed" in status.text or "Checking whether" in status.text:
                gevent.sleep(0.3 * (attempt + 1))
                continue
            break
        raise TaskFailed(f"{label}: Operation status does not show the command as posted")

    # -- tasks -----------------------------------------------------------------------------

    def browse(self) -> None:
        def work() -> None:
            for path, name in (
                ("/stock/", "browse stock"),
                ("/purchases/", "browse purchases"),
                ("/money/", "browse money"),
            ):
                if path == "/stock/" and not self.can("stock.read"):
                    continue
                self.get_page(path, name)

        self.run_task("browse", work)

    def receive_delivery(self) -> None:
        if not self.can("receipt.create"):
            return self.skip("receive-delivery (account lacks receipt.create)")
        self.run_task("receive delivery", self._receive)

    def _receive(self) -> None:
        today = date.today()
        page = self.get_page("/purchases/receive/", "receive 1/4 delivery (form)")
        form = page.form_with("delivery_reference")
        suppliers = form.options("supplier")
        if not suppliers:
            raise TaskFailed("receive: no active supplier to choose")
        reference = self.unique("LT-DN")
        result = self.post_form(
            form,
            "/purchases/receive/",
            "receive 1/4 delivery",
            {
                "supplier": random.choice(suppliers)[0],
                "delivery_reference": reference,
                "purchase_order": "",
            },
        )
        base = result.location.rstrip("/").rsplit("/2", 1)[0]  # /purchases/receive/<check>
        if not re.fullmatch(r"/purchases/receive/[0-9a-f-]{36}", base):
            raise TaskFailed(f"receive: unexpected redirect {result.location!r}")
        for _ in range(random.randint(1, 3)):
            page = self.get_page(f"{base}/2/", "receive 2/4 item (form)")
            form = page.form_with("item_pack")
            options = [o for o in form.options("item_pack") if "SYN Load Item" in o[1]]
            if not options:
                raise TaskFailed("receive: no SYN Load Item in the item list (seed the load world)")
            result = self.post_form(
                form,
                f"{base}/2/",
                "receive 2/4 item",
                {"item_pack": random.choice(options)[0], "order_line": ""},
            )
            line = result.location.rstrip("/")
            page = self.get_page(line + "/", "receive 2/4 quantities (form)")
            form = page.form_with("offered")
            quantity = str(random.choice((10, 20, 50)))
            result = self.post_form(
                form,
                line + "/",
                "receive 2/4 quantities",
                {"offered": quantity, "accepted": quantity, "rejected": "0", "rejected_reason": ""},
            )
            batch_path = result.location
            page = self.get_page(batch_path, "receive 3/4 batch (form)")
            form = page.form_with("lot")
            self.post_form(
                form,
                batch_path,
                "receive 3/4 batch",
                {
                    "lot": self.unique("LT-LOT"),
                    "expiry_date": (
                        today + timedelta(days=500 + random.randint(0, 300))
                    ).isoformat(),
                    "expiry_precision": "day",
                    "rejected_custody": "",
                },
            )
        page = self.get_page(f"{base}/4/", "receive 4/4 save (form)")
        form = page.form_with("invoice_reference")
        self.post_form(
            form,
            f"{base}/4/",
            "receive 4/4 save",
            {"invoice_reference": "", "payment_noted": "", "payment_note": ""},
        )

    def verify_delivery(self) -> None:
        if not self.can("receipt.verify"):
            return self.skip("verify-delivery (account lacks receipt.verify)")
        self.run_task("verify delivery", self._verify)

    def _verify(self) -> None:
        me = self.account["full_name"]
        page = self.get_page("/purchases/awaiting-verification/", "verify 1/2 waiting list (form)")
        waiting = [
            row
            for row in page.rows
            if "SYN Load" in row["text"]
            and me not in row["text"]
            and any("/awaiting-verification/" in link for link in row["links"])
        ]
        if not waiting:
            self.skip("verify-delivery (no other clerk's load delivery is waiting)")
            raise TaskEnded
        link = next(
            link for link in random.choice(waiting)["links"] if "/awaiting-verification/" in link
        )
        lost = {  # what the pages say when another clerk posted this delivery first
            "cannot perform or view this": "another clerk verified it first",
            "already posted": "another clerk verified it first",
            "someone else changed": "another clerk verified it first",
        }
        detail = self.send("GET", link, "verify 2/2 delivery (form)", expected=lost)
        if detail.kind == "expected":
            raise TaskEnded
        form = Page(detail.text).form_with("checked")
        result = self.post_form(form, link, "verify 2/2 post", {"checked": "on"}, expected=lost)
        if result.kind == "expected":
            raise TaskEnded
        self.confirm_posted(result, "verify")

    def issue_stock(self) -> None:
        if not self.can("issue.create", "issue.post"):
            return self.skip("issue-stock (account lacks issue.create/issue.post)")
        if self.issue_available is None:
            probe = self.client.get(
                "/issue/", name="probe issue screen", allow_redirects=False, catch_response=True
            )
            with probe as response:
                self.issue_available = response.status_code == 200
                response.success()
        if not self.issue_available:
            return self.skip("issue-stock (no /issue/ screen in this build)")
        self.run_task("issue stock", self._issue)

    def _issue(self) -> None:
        page = self.get_page("/issue/", "issue 1/2 item (form)")
        form = page.form_with("item_pack")
        options = [
            o for o in form.options("item_pack") if "SYN Load Item" in o[1] and o[0].endswith(":")
        ]
        if not options:
            raise TaskFailed("issue: no SYN Load Item in the item list (seed the load world)")
        if ISSUE_ITEMS:  # contention runs: every clerk issues from the same few items
            options = sorted(options, key=lambda o: o[1])[:ISSUE_ITEMS]
        result = self.post_form(
            form,
            "/issue/",
            "issue 1/2 item",
            {
                "item_pack": random.choice(options)[0],
                "quantity": str(random.randint(1, 5)),
                "batch": "",
                "override_reason": "",
            },
        )
        step2 = result.location
        page = self.get_page(step2, "issue 2/2 reference (form)")
        form = page.form_with("kind")
        kinds = [value for value, _ in form.options("kind")]
        kind = "bill_later" if "bill_later" in kinds else kinds[0]
        result = self.post_form(
            form, step2, "issue 2/2 post", {"kind": kind, "use_note": "", "action": "post"}
        )
        if not result.location.rstrip("/").endswith("/posted"):
            raise TaskFailed(f"issue: expected the posted page, got {result.location!r}")
        self.get_page(result.location, "issue posted page")

    # -- the till --------------------------------------------------------------------------

    def till(self, page_path: str, label: str, field_form: str) -> tuple[Page, Form, str]:
        """Open a money screen on this user's own till; returns the page, its form and the path."""
        probe = self.get_page(page_path, f"{label} (scope form)")
        if self.till_id is None:
            scope = next((f for f in probe.forms if "account" in f.selects), None)
            options = scope.options("account") if scope else []
            if not options:
                raise TaskFailed(f"{label}: this account sees no cash account")
            chosen = next(
                (v for v, text in options if self.till_name and self.till_name in text), None
            )
            self.till_id = chosen or options[0][0]
        path = f"{page_path}?account={self.till_id}"
        page = self.get_page(path, f"{label} (form)")
        return page, page.form_with(field_form), path

    def cash_receipt(self) -> None:
        if not self.can("money.receive"):
            return self.skip("cash-receipt (account lacks money.receive)")
        self.run_task("cash receipt", self._receipt)

    def _receipt(self) -> None:
        _, form, path = self.till("/money/receipt/", "receipt 1/1", "reference_source")
        result = self.post_form(
            form,
            path,
            "receipt 1/1 post",
            {
                "amount": f"{random.randint(100, 900)}.00",
                "received_date": "",
                "reference_source": "bill_book",
                "reference": self.unique("SYN-LT-BOOK") + " / 1",
            },
        )
        self.confirm_posted(result, "receipt")

    def post_expense(self, pay_now: bool | None = None) -> None:
        if not self.can("expense.post"):
            return self.skip("expense (account lacks expense.post)")
        pay = (random.random() < 0.5) if pay_now is None else pay_now
        if pay and not self.can("money.pay"):
            pay = False
        self.run_task("expense paid" if pay else "expense accrued", lambda: self._expense(pay))

    def _expense(self, pay: bool) -> None:
        _, form, path = self.till("/money/expense/", "expense 1/1", "payee")
        categories = form.options("category")
        if not categories:
            raise TaskFailed("expense: no expense category is set up")
        result = self.post_form(
            form,
            path,
            "expense 1/1 post paid" if pay else "expense 1/1 post accrued",
            {
                "category": random.choice(categories)[0],
                "payee": f"SYN Payee {random.randint(1, 20)}",
                "amount": f"{random.randint(5, 40)}.00",
                "due_date": "",
                "action": "pay" if pay else "accrue",
            },
        )
        self.confirm_posted(result, "expense")

    def close_till(self) -> None:
        if not self.can("cash.close"):
            return self.skip("cash-close (account lacks cash.close)")
        if self.closed_today:
            return self.skip("cash-close (this user already closed its till in this run)")
        self.run_task("cash close", self._close)

    def _close(self) -> None:
        _, form, path = self.till("/money/cash-close/", "close 1/1", "cutoff_date")
        allowed = {
            "already closed": "the till already has a close for today",
            "already has a close": "the till already has a close for today",
        }
        result = self.post_form(
            form,
            path,
            "close 1/1 post",
            {"counted": "1000.00", "evidence": self.unique("SYN-LT-COUNT")},
            expected=allowed,
        )
        self.closed_today = True
        if result.kind == "expected":
            return
        self.confirm_posted(result, "close")

    # -- smoke -----------------------------------------------------------------------------

    def smoke(self) -> None:
        """Every task exactly once, in a fixed order, then the user stops."""
        self.browse()
        self.receive_delivery()
        self.verify_delivery()
        self.issue_stock()
        self.cash_receipt()
        self.post_expense(pay_now=False)
        self.post_expense(pay_now=True)
        self.close_till()


class ReceivingClerk(Clerk):
    """Counter and stock work: receive deliveries, verify another clerk's, issue stock."""

    weight = 5
    tasks = {
        Clerk.receive_delivery: 4,
        Clerk.verify_delivery: 3,
        Clerk.issue_stock: 5,
        Clerk.browse: 1,
    }


class Cashier(Clerk):
    """Till work: cash receipts, expenses (accrued or paid now), the day's cash close."""

    weight = 3
    tasks = {
        Clerk.cash_receipt: 4,
        Clerk.post_expense: 4,
        Clerk.close_till: 1,
        Clerk.browse: 1,
    }


class MixedClerk(Clerk):
    """A small clinic: the same person receives, issues and takes cash."""

    weight = 4
    tasks = {
        Clerk.receive_delivery: 2,
        Clerk.verify_delivery: 2,
        Clerk.issue_stock: 3,
        Clerk.cash_receipt: 2,
        Clerk.post_expense: 2,
        Clerk.close_till: 1,
        Clerk.browse: 1,
    }


# --- smoke exit and the closing summary -------------------------------------------------------


@events.test_start.add_listener
def start_smoke_watchdog(environment: Any, **_: Any) -> None:
    if not SMOKE:
        return

    def watch() -> None:
        gevent.sleep(8)
        runner = environment.runner
        while runner is not None:
            if runner.state == "running" and runner.user_count == 0:
                runner.quit()
                return
            gevent.sleep(1)

    gevent.spawn(watch)


@events.quitting.add_listener
def print_summary(environment: Any, **_: Any) -> None:
    """The lead's headline numbers: per-category counts and the failures, in plain text."""
    entries = environment.stats.entries
    groups: dict[str, list[str]] = {
        "BUSY-retry": [],
        "CONFLICT-409": [],
        "EXPECTED": [],
        "SKIP": [],
    }
    for (name, _method), stat in sorted(entries.items()):
        for prefix, rows in groups.items():
            if name.startswith(prefix):
                rows.append(f"  {stat.num_requests:5d}  {name}")
    print("\n=== rig summary ===")
    for prefix, rows in groups.items():
        print(f"{prefix}: {sum(int(r.split()[0]) for r in rows)}")
        for row in rows:
            print(row)
    tasks = [(n, s) for (n, _m), s in sorted(entries.items()) if n.startswith("TASK ")]
    for name, stat in tasks:
        done, failed = stat.num_requests, stat.num_failures
        p95 = stat.get_response_time_percentile(0.95)
        print(f"{name}: {done} done, {failed} failed, p95 {p95:.0f} ms")
    print(
        f"total requests {environment.stats.total.num_requests}, "
        f"failures {environment.stats.total.num_failures}"
    )
