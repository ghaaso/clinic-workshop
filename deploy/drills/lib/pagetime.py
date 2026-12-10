"""Time named pages of the rig as one signed-in synthetic person (standard library only; runs on the PC).

    python pagetime.py <https://ip> <logins.json> <username> <repeats> <path> [<path> ...]

Signs in (password, then the authenticator code when the account has a secret), requests each path
`repeats` times in turn after two warm-up requests, and prints one JSON object per path:
{"path", "status", "n", "p50_ms", "p95_ms", "max_ms", "bytes"}, then {"signed_in_as", "mfa"}. Elapsed time
is the client's, to the last byte, from the PC to the VM on the same host, so it includes the proxy and TLS
but no real network: it is a comparison across data sizes, not a promise about the clinic's connection.
Exit status 1 if sign-in fails or any page does not answer 200.
"""

from __future__ import annotations

import http.cookiejar
import json
import re
import ssl
import statistics
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "world"))
import totp

CSRF = re.compile(r'name="csrfmiddlewaretoken" value="([^"]+)"')
CONTEXT = ssl.create_default_context()
CONTEXT.check_hostname = False
CONTEXT.verify_mode = ssl.CERT_NONE


class Client:
    def __init__(self, base: str) -> None:
        self.base = base.rstrip("/")
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPSHandler(context=CONTEXT),
            urllib.request.HTTPCookieProcessor(self.jar),
        )

    def fetch(self, path: str, data: dict[str, str] | None = None) -> tuple[int, str, float]:
        body = urllib.parse.urlencode(data).encode() if data is not None else None
        request = urllib.request.Request(self.base + path, data=body)  # noqa: S310 - https from argv
        request.add_header("Referer", self.base + "/login/")
        started = time.perf_counter()
        try:
            with self.opener.open(request, timeout=60) as response:
                text = response.read().decode("utf-8", "replace")
                status = response.status
        except urllib.error.HTTPError as error:
            text = error.read().decode("utf-8", "replace")
            status = error.code
        return status, text, (time.perf_counter() - started) * 1000

    def token(self, text: str) -> str:
        match = CSRF.search(text)
        return match.group(1) if match else ""


def sign_in(client: Client, account: dict[str, str]) -> bool:
    _status, page, _ms = client.fetch("/login/")
    client.fetch(
        "/login/",
        {
            "csrfmiddlewaretoken": client.token(page),
            "username": account["username"],
            "password": account["password"],
        },
    )
    secret = account.get("totp_secret")
    if not secret:
        _status, probe, _ms = client.fetch("/stock/")
        return 'name="username"' not in probe
    for _ in range(3):
        _status, page, _ms = client.fetch("/login/mfa/")
        step = totp.current_step()
        client.fetch(
            "/login/mfa/",
            {"csrfmiddlewaretoken": client.token(page), "code": totp.code_for(secret, step)},
        )
        _status, probe, _ms = client.fetch("/stock/")
        if 'name="code"' not in probe and 'name="username"' not in probe:
            return True
        time.sleep(31)  # a code works once per 30-second step
    return False


def main(argv: list[str]) -> int:
    base, logins_path, username, repeats = argv[1], argv[2], argv[3], int(argv[4])
    paths = argv[5:]
    data = json.loads(Path(logins_path).read_text(encoding="utf-8"))
    accounts = (
        data["accounts"] if isinstance(data["accounts"], list) else list(data["accounts"].values())
    )
    account = next(a for a in accounts if a["username"] == username)
    client = Client(base)
    if not sign_in(client, account):
        print(json.dumps({"error": "sign-in failed", "username": username}))
        return 1
    failed = 0
    for path in paths:
        for _ in range(2):
            client.fetch(path)
        times: list[float] = []
        status, size = 0, 0
        for _ in range(repeats):
            status, text, elapsed = client.fetch(path)
            size = len(text)
            times.append(elapsed)
        times.sort()
        failed += status != 200
        print(
            json.dumps(
                {
                    "path": path,
                    "status": status,
                    "n": len(times),
                    "p50_ms": round(statistics.median(times)),
                    "p95_ms": round(times[max(0, int(len(times) * 0.95) - 1)]),
                    "max_ms": round(times[-1]),
                    "bytes": size,
                }
            )
        )
    print(json.dumps({"signed_in_as": username, "mfa": bool(account.get("totp_secret"))}))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
