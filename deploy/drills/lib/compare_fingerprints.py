"""Compare two clinic-verify outputs. Usage: lib_compare.py <before.json> <after.json> <upgrade|restore>

upgrade: every primary key present before must be present after (rows may be added by migrations),
         invariants must hold, journal totals must be unchanged. Count growth and measure-column sum
         changes are reported as INFO lines.
restore: both must be row-fingerprint outputs; every table must have the same row count and md5, and
         the invariants and journal totals must match exactly.
Prints one line per finding prefixed PASS, FAIL or INFO; exit status 1 if any FAIL.
"""

from __future__ import annotations

import json
import sys


def main() -> int:
    before = json.load(open(sys.argv[1], encoding="utf-8"))
    after = json.load(open(sys.argv[2], encoding="utf-8"))
    mode = sys.argv[3]
    fails = 0

    def out(kind: str, text: str) -> None:
        nonlocal fails
        fails += kind == "FAIL"
        print(f"{kind}: {text}")

    for label, doc in (("before", before), ("after", after)):
        out(
            "PASS" if doc.get("ok") else "FAIL",
            f"invariants hold {label} (projections and journal balance)",
        )
    for key in ("journal_total_debits", "journal_total_credits"):
        b, a = before["invariants"].get(key), after["invariants"].get(key)
        if b is None and a == 0:
            b = 0  # the older commit has no journal at all: no journal and an empty journal agree
        out("PASS" if b == a else "FAIL", f"{key} {b} -> {a}")
    bt, at = before["tables"], after["tables"]
    out(
        "INFO", f"tables before {len(bt)}, after {len(at)}; new tables: {sorted(set(at) - set(bt))}"
    )
    gone = sorted(set(bt) - set(at))
    out("PASS" if not gone else "FAIL", f"no table disappeared {gone if gone else ''}")
    total_rows_before = sum(t["rows"] for t in bt.values())
    for name in sorted(set(bt) & set(at)):
        b, a = bt[name], at[name]
        if mode == "restore":
            same = b["rows"] == a["rows"] and b.get("md5") == a.get("md5")
            if not same:
                out(
                    "FAIL",
                    f"{name}: rows {b['rows']} -> {a['rows']}, md5 {b.get('md5')} -> {a.get('md5')}",
                )
        else:
            missing = sorted(set(b.get("keys", [])) - set(a.get("keys", [])))
            if missing:
                out("FAIL", f"{name}: {len(missing)} primary key(s) lost, first {missing[:3]}")
            elif a["rows"] != b["rows"]:
                out("INFO", f"{name}: rows {b['rows']} -> {a['rows']} (added by the upgrade)")
            if b.get("sums") and a.get("sums"):
                diff = {
                    k: (b["sums"][k], a["sums"][k])
                    for k in b["sums"]
                    if k in a["sums"] and b["sums"][k] != a["sums"][k]
                }
                if diff:
                    out("INFO", f"{name}: measure sums changed {diff}")
    if mode == "restore" and fails == 0:
        out(
            "PASS",
            f"all {len(bt)} tables identical by row count and row md5 ({total_rows_before} rows)",
        )
    if mode == "upgrade" and fails == 0:
        out("PASS", f"every primary key of {total_rows_before} pre-upgrade rows survived")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
