"""Does the Content-Security-Policy let the built screens work, and does it block what it claims to?

    python csp_browser.py <https://ip> <logins.json> <persona> [<persona> ...]

Runs headless Chromium (Playwright, a development dependency of the repository) against the rig, ignoring its
self-signed certificate. For each persona it signs in through the real form (and the authenticator step where the
account has one), opens a list of screens, and records every console message that mentions the policy. It also
proves the policy is live: after the first page it injects an inline script and an inline style through the DOM
and reports whether the browser ran or applied them. Prints one JSON object per persona. Exit status 1 if any
page produced a policy violation or the injected script ran.
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "world"))
import totp

PAGES = [
    "/stock/",
    "/purchases/",
    "/purchases/receive/",
    "/purchases/awaiting-verification/",
    "/money/",
    "/money/expense/",
    "/money/receipt/",
    "/money/cash-close/",
    "/overview/",
    "/overview/money/",
    "/reports/on-hand/",
    "/reports/cash-flow/",
    "/history/",
    "/people/",
    "/pay/",
    "/settings/import/",
]


def main(argv: list[str]) -> int:
    base, logins_path = argv[1].rstrip("/"), argv[2]
    data = json.loads(Path(logins_path).read_text(encoding="utf-8"))
    accounts = {
        a["username"]: a
        for a in (
            data["accounts"] if isinstance(data["accounts"], list) else data["accounts"].values()
        )
    }
    bad = 0
    with sync_playwright() as p:
        browser = p.chromium.launch()
        for name in argv[3:]:
            account = accounts[name]
            context = browser.new_context(
                ignore_https_errors=True, viewport={"width": 1280, "height": 900}
            )
            page = context.new_page()
            messages: list[str] = []
            page.on(
                "console",
                lambda m, bucket=messages: bucket.append(m.text)
                if "Content Security Policy" in m.text or "Refused to" in m.text
                else None,
            )
            page.goto(base + "/login/")
            page.fill('input[name="username"]', account["username"])
            page.fill('input[name="password"]', account["password"])
            page.click('form:has(input[name="password"]) button[type="submit"]')
            page.wait_for_load_state()
            secret = account.get("totp_secret")
            if secret and page.locator('input[name="code"]').count():
                page.fill('input[name="code"]', totp.code_for(secret, totp.current_step()))
                page.click('form:has(input[name="code"]) button[type="submit"]')
                page.wait_for_load_state()
            visited, styled, statuses = 0, 0, {}
            for path in PAGES:
                response = page.goto(base + path)
                statuses[path] = response.status if response else 0
                if response and "/login/" in page.url:
                    statuses[path] = -1  # bounced to the sign-in page: not signed in
                elif response and response.status in (200, 403):
                    visited += 1
                    if page.evaluate(
                        "document.styleSheets.length > 0 && document.styleSheets[0].cssRules.length > 20"
                    ):
                        styled += 1
            on_pages = len(messages)
            # the policy must be live: an inline script and an inline style injected through the DOM are refused
            page.goto(base + "/login/")
            page.evaluate(
                """() => { const s = document.createElement('script'); s.textContent = 'window.__s11_ran = true'; document.body.appendChild(s);
                           const t = document.createElement('div'); t.id = 's11probe'; t.setAttribute('style', 'color: rgb(1, 2, 3)'); document.body.appendChild(t); }"""
            )
            time.sleep(0.5)
            ran = page.evaluate("window.__s11_ran === true")
            styled_inline = page.evaluate(
                "getComputedStyle(document.getElementById('s11probe')).color === 'rgb(1, 2, 3)'"
            )
            violations_on_pages = messages[:on_pages]
            refused_injection = len(messages) - on_pages
            print(
                json.dumps(
                    {
                        "persona": name,
                        "pages_shown_or_refused": visited,
                        "pages_with_stylesheet_applied": styled,
                        "refused_403": sum(1 for v in statuses.values() if v == 403),
                        "signed_out_bounces": sum(1 for v in statuses.values() if v == -1),
                        "other_status": {
                            k: v for k, v in statuses.items() if v not in (200, 403, -1)
                        },
                        "inline_script_ran": ran,
                        "inline_style_applied": styled_inline,
                        "policy_messages_on_screens": len(violations_on_pages),
                        "policy_messages_for_the_injected_script_and_style": refused_injection,
                        "first_messages": [m[:160] for m in violations_on_pages[:3]],
                    }
                )
            )
            bad += bool(
                ran
                or styled_inline
                or not visited
                or violations_on_pages
                or -1 in statuses.values()
            )
            context.close()
        browser.close()
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
