#!/usr/bin/env python3
"""Print the current 6-digit authenticator code for a base32 secret (standard library only).

    python totp.py JBSWY3DPEHPK3PXP
    python totp.py JBSWY3DPEHPK3PXP --next     # the code for the next 30-second step

Parameters match ``clinic.identity.totp``: RFC 6238, HMAC-SHA1, 6 digits, 30-second steps. Runs
on the host and on the VM without the application installed. The application accepts a code
for the current step and one step either side, and accepts each step once, so a second sign-in
within the same 30 seconds needs the next step's code (``--next``) or a short wait.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import struct
import sys
import time

STEP_SECONDS = 30
DIGITS = 6
ALGORITHM = hashlib.sha1  # the application's authenticator URI says algorithm=SHA1


def code_for(secret: str, step: int, digits: int = DIGITS) -> str:
    key = base64.b32decode(secret.strip().replace(" ", "").upper(), casefold=True)
    digest = hmac.new(key, struct.pack(">Q", step), ALGORITHM).digest()
    offset = digest[-1] & 0x0F
    number = struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF
    return str(number % 10**digits).zfill(digits)


def current_step(now: float | None = None) -> int:
    return int(time.time() if now is None else now) // STEP_SECONDS


def main(argv: list[str]) -> int:
    arguments = [a for a in argv[1:] if not a.startswith("--")]
    flags = {a for a in argv[1:] if a.startswith("--")}
    if len(arguments) != 1 or flags - {"--next"}:
        print(__doc__, file=sys.stderr)
        return 2
    step = current_step() + (1 if "--next" in flags else 0)
    try:
        print(code_for(arguments[0], step))
    except (ValueError, TypeError) as error:
        print(f"totp.py: not a base32 secret ({error})", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
