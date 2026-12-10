"""Off-host watcher for the clinic's health and backup heartbeat (operations-and-costs.md, "Monitoring").

Runs on a SECOND machine (rehearsed from the PC that hosts the rig; standard library only) and needs
nothing but HTTPS access to the host:

    python watch_heartbeat.py https://<host>/heartbeat/<token>/health.json [--insecure] [--once]
        [--max-backup-age 14400] [--max-doc-age 180] [--offsite-state <path to STATE.json>]
        [--disk-warn 70] [--disk-critical 85] [--alert-file <path>]

Checks, one line each (OK, WARN or ALERT): the document is fresh (the host's own timer rewrites it every
minute, so a stale document means the host or its timer is down), database, nginx and sign-in page ok, the
newest complete recovery set is not older than 4 hours (the plan's RPO), the offsite copy is not older than
4 hours (when --offsite-state is given), disk and inode use, no OOM kill in the last day, memory available.
Exits 0 when everything is OK or WARN, 1 on any ALERT, 2 when the document cannot be fetched at all (which is
itself an alert). With --alert-file the alert lines are appended there: a stand-in for a notification
channel, which is not configured (no message is ever sent by this script; choosing and testing a real channel
is an open S11 item, Q-12).

--insecure skips certificate verification and exists ONLY for the rehearsal's self-signed certificate; a real
host uses a real certificate and the flag is not used.
"""

from __future__ import annotations

import argparse
import json
import ssl
import sys
import urllib.error
import urllib.request
from datetime import UTC, datetime
from pathlib import Path


def parse_utc(text: str) -> datetime | None:
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None


def fetch(url: str, insecure: bool) -> dict[str, object]:
    context = ssl.create_default_context()
    if insecure:
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    with urllib.request.urlopen(url, timeout=15, context=context) as response:  # noqa: S310
        return json.loads(response.read().decode("utf-8"))  # type: ignore[no-any-return]


def evaluate(
    doc: dict[str, object], args: argparse.Namespace, now: datetime
) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []

    def add(level: str, text: str) -> None:
        out.append((level, text))

    checked = parse_utc(str(doc.get("checked_utc", "")))
    age = (now - checked).total_seconds() if checked else None
    if age is None or age > args.max_doc_age:
        add(
            "ALERT",
            f"heartbeat document is stale or unreadable (age {age if age is not None else '?'} s, limit {args.max_doc_age} s): the host or its health timer is down",
        )
    else:
        add("OK", f"heartbeat document is fresh ({age:.0f} s old)")
    for key, label in (
        ("database", "database"),
        ("nginx", "nginx"),
        ("web_socket", "web socket"),
        ("https_login_page", "sign-in page over HTTPS"),
    ):
        value = doc.get(key)
        add("OK" if value == "ok" else "ALERT", f"{label}: {value}")
    backup_age = doc.get("backup_age_seconds", -1)
    if not isinstance(backup_age, int) or backup_age < 0:
        add("ALERT", "no complete recovery set has ever been recorded")
    elif backup_age > args.max_backup_age:
        add(
            "ALERT",
            f"newest complete recovery set is {backup_age / 3600:.1f} h old (limit {args.max_backup_age / 3600:.1f} h): a local dump is not a recovery point until it is offsite",
        )
    else:
        add("OK", f"newest complete recovery set is {backup_age / 60:.0f} min old")
    for key, label in (("disk_percent_used", "disk"), ("inode_percent_used", "inodes")):
        used = doc.get(key, 0)
        if not isinstance(used, int):
            add("ALERT", f"{label}: unreadable")
        elif used >= args.disk_critical:
            add("ALERT", f"{label} {used}% used (critical at {args.disk_critical}%)")
        elif used >= args.disk_warn:
            add("WARN", f"{label} {used}% used (warn at {args.disk_warn}%)")
        else:
            add("OK", f"{label} {used}% used")
    oom = doc.get("oom_kills_24h", 0)
    add("ALERT" if isinstance(oom, int) and oom > 0 else "OK", f"OOM kills in the last 24 h: {oom}")
    memory = doc.get("memory_available_mb", 0)
    add(
        "WARN" if isinstance(memory, int) and memory < 300 else "OK",
        f"memory available: {memory} MB",
    )
    if args.offsite_state:
        try:
            state = json.loads(Path(args.offsite_state).read_text(encoding="utf-8"))
            completed = parse_utc(
                str(state.get("newest_set_utc") or state.get("vm_completed_utc", ""))
            )
            offsite_age = (now - completed).total_seconds() if completed else None
            if offsite_age is None or offsite_age > args.max_backup_age:
                add(
                    "ALERT",
                    f"newest OFFSITE copy is {'unknown' if offsite_age is None else f'{offsite_age / 3600:.1f} h'} old (limit {args.max_backup_age / 3600:.1f} h)",
                )
            else:
                add(
                    "OK",
                    f"newest offsite copy is {offsite_age / 60:.0f} min old ({state.get('note', '')})",
                )
        except (OSError, ValueError) as error:
            add("ALERT", f"offsite state unreadable: {type(error).__name__}")
    return out


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("url")
    parser.add_argument("--insecure", action="store_true")
    parser.add_argument(
        "--once", action="store_true", help="accepted for clarity; the script always checks once"
    )
    parser.add_argument("--max-backup-age", type=int, default=4 * 3600)
    parser.add_argument("--max-doc-age", type=int, default=180)
    parser.add_argument("--disk-warn", type=int, default=70)
    parser.add_argument("--disk-critical", type=int, default=85)
    parser.add_argument("--offsite-state")
    parser.add_argument("--alert-file")
    args = parser.parse_args()
    now = datetime.now(UTC)
    try:
        doc = fetch(args.url, args.insecure)
    except (urllib.error.URLError, OSError, ValueError) as error:
        line = f"{now:%Y-%m-%dT%H:%M:%SZ} ALERT cannot fetch the heartbeat document ({type(error).__name__}): the host is unreachable or the proxy is down"
        print(line)
        if args.alert_file:
            with open(args.alert_file, "a", encoding="utf-8") as handle:
                handle.write(line + "\n")
        return 2
    results = evaluate(doc, args, now)
    alerts = [text for level, text in results if level == "ALERT"]
    for level, text in results:
        print(f"{level:<5} {text}")
    if alerts and args.alert_file:
        with open(args.alert_file, "a", encoding="utf-8") as handle:
            for text in alerts:
                handle.write(f"{now:%Y-%m-%dT%H:%M:%SZ} ALERT {text}\n")
    print("watch: ALERT" if alerts else "watch: OK")
    return 1 if alerts else 0


if __name__ == "__main__":
    sys.exit(main())
