"""T12 on the rig: do restricted pay figures stay hidden from people who do not hold the power?

    python restricted.py <https://ip> <logins.json> <persona> [<persona> ...]

For each persona (a synthetic account from the logins file) signs in, requests every page and report that
could show pay, the salary-paying account or what moved through it (HTML, `?format=json`, and a JSON
Accept header where a page has one), and searches the answers for the synthetic restricted markers the
seeder's `pay` layer planted: the accrual (76 543.00), the payment (70 000.00), the funding receipt
(99 999.00), the staff records (SYN-EMP-W-*, SYN Staff W-*), the pay sheet reference and the salary
account's name and code, each in plain and thousands-separated form. Prints one JSON object per
persona: pages requested, statuses, and which markers appeared on which pages. It decides nothing:
the drill compares the output with who is meant to hold `payroll.read` and `cash.full`.
Standard library only; amounts and names are synthetic. Nothing is posted.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import pagetime

PAGES = [
    "/pay/",
    "/pay/staff/",
    "/pay/approvals/",
    "/pay/accruals/new/",
    "/pay/payments/new/",
    "/money/",
    "/money/pay/",
    "/money/cash-close/",
    "/money/expense/",
    "/money/receipt/",
    "/overview/",
    "/overview/money/",
    "/overview/review/",
    "/reports/payroll/",
    "/reports/cash-flow/",
    "/reports/cash-variance/",
    "/reports/operating-expense/",
    "/reports/money-open-items/",
    "/reports/supplier-payable/",
    "/history/",
    "/history/export/",
    "/people/",
    "/settings/import/",
    "/settings/import/source-ledger/",
]
JSON_VARIANTS = [
    "/reports/payroll/",
    "/reports/cash-flow/",
    "/reports/cash-variance/",
    "/reports/operating-expense/",
    "/overview/money/",
]
NEEDLES = {
    # formatted ("76,543.00") or minor units ("7654300"), never inside a longer number
    "accrual 76543.00": r"(?<![\d,.])76[ ,]?543\.00(?!\d)|(?<!\d)7654300(?!\d)",
    "payment 70000.00": r"(?<![\d,.])70[ ,]?000\.00(?!\d)|(?<!\d)7000000(?!\d)",
    "funding 99999.00": r"(?<![\d,.])99[ ,]?999\.00(?!\d)|(?<!\d)9999900(?!\d)",
    "staff record": r"SYN-EMP-W|SYN Staff W",
    "pay sheet": r"SYN-PAYSHEET-W",
    "salary account": r"SYN-W-PAY-1|SYN Pay Account|SYN-PAY-FUND",
}


def scan(text: str) -> list[str]:
    return [name for name, pattern in NEEDLES.items() if re.search(pattern, text)]


def main(argv: list[str]) -> int:
    base, logins_path = argv[1], argv[2]
    data = json.loads(Path(logins_path).read_text(encoding="utf-8"))
    accounts = {
        a["username"]: a
        for a in (
            data["accounts"] if isinstance(data["accounts"], list) else data["accounts"].values()
        )
    }
    for name in argv[3:]:
        client = pagetime.Client(base)
        if not pagetime.sign_in(client, accounts[name]):
            print(json.dumps({"persona": name, "error": "sign-in failed"}))
            continue
        statuses: dict[str, int] = {}
        found: dict[str, list[str]] = {}
        for path in PAGES + [p + "?format=json" for p in JSON_VARIANTS]:
            status, text, _ms = client.fetch(path)
            statuses[path] = status
            hits = scan(text) if status == 200 else []
            if hits:
                found[path] = hits
        print(
            json.dumps(
                {
                    "persona": name,
                    "capabilities": accounts[name].get("capabilities"),
                    "pages": len(statuses),
                    "ok_200": sum(1 for s in statuses.values() if s == 200),
                    "refused_403": sum(1 for s in statuses.values() if s == 403),
                    "other": {p: s for p, s in statuses.items() if s not in (200, 403)},
                    "markers_seen_on": found,
                }
            )
        )
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
