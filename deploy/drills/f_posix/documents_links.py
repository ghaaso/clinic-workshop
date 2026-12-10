"""Drill (f), check 1: documents cleanup against REAL symlinks, hard links, odd names, permissions.

Run on the VM through the wrapper (production settings, runtime database role, user clinic):

    clinic-python /opt/clinic-rig/deploy/drills/f_posix/documents_links.py

What it does. For every scenario it builds a throw-away documents root inside the real, provisioned
documents root (``<root>/.drill-f-<stamp>/root_<x>``; a name the cleanup's own key pattern ignores,
on the same file system, with the same owner and mode rules) plus a directory OUTSIDE that scenario
root holding a "victim" file, plants the links, then calls the application's own
``clinic.documents.services.cleanup_expired``. Rows are made through ``stage_upload`` and ``attach``
inside ONE outer database transaction that is rolled back at the end, so no database row survives;
files are removed by this script's own tree remover at the end. Everything is synthetic (labels
``SYN-DRILL-F-*``).

It reports what the code DID next to what its Windows-run tests assumed (finding G03-17). It never
asserts on behaviour the code does not claim: where the code is stricter or looser than the task
text, the verdict line says so.
"""

from __future__ import annotations

import io
import os
import pwd
import subprocess
import sys
import traceback
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _drill as d

d.bootstrap_django()

from django.conf import settings  # noqa: E402
from django.db import transaction  # noqa: E402

from clinic.documents import services  # noqa: E402
from clinic.documents.models import Attachment  # noqa: E402
from clinic.identity.models import User  # noqa: E402
from clinic.settings.environment import documents_root_problem  # noqa: E402

PDF = b"%PDF-1.7\n% SYN drill f\n"
NOW = datetime.now(UTC)
HOUR = timedelta(hours=1)
OLD = (NOW - timedelta(days=3)).timestamp()
ORIGINAL_ROOT = str(settings.CLINIC_DOCUMENTS_ROOT)
USER: User
BASE: Path
HARNESS_PROBLEMS = 0


class _Rollback(Exception):
    """Raised at the end to roll the outer transaction back."""


# ---- scenario plumbing -----------------------------------------------------------------------


def fresh(name: str) -> tuple[Path, Path]:
    root, outside = BASE / f"root_{name}", BASE / f"outside_{name}"
    root.mkdir()
    outside.mkdir()
    settings.CLINIC_DOCUMENTS_ROOT = str(root)
    return root, outside


def stage(label: str, at: datetime) -> Attachment:
    return services.stage_upload(
        io.BytesIO(PDF),
        source_name=f"SYN-DRILL-F-{label}.pdf",
        purpose="supplier_invoice",
        uploaded_by=USER,
        at=at,
    )


def obj_path(att: Attachment) -> Path:
    return Path(settings.CLINIC_DOCUMENTS_ROOT) / att.storage_key[:2] / att.storage_key


def make_old(path: Path | bytes | str, when: float = OLD) -> None:
    os.utime(path, (when, when), follow_symlinks=False)


def cleanup() -> tuple[int | None, BaseException | None]:
    try:
        return services.cleanup_expired(NOW), None
    except Exception as error:  # the scenarios record it, they do not hide it
        return None, error


def key30(prefix: str = "ab") -> str:
    return prefix + uuid.uuid4().hex[:30]


def show_tree(label: str, root: Path) -> None:
    d.say(f"{label} ({root.name}):")
    for line in d.tree(root):
        d.say(f"    {line}")


def run(name: str, scenario: Callable[[], None]) -> None:
    global HARNESS_PROBLEMS
    d.heading(name)
    try:
        with transaction.atomic():  # a savepoint: a database error here cannot poison the others
            scenario()
    except Exception as error:
        HARNESS_PROBLEMS += 1
        d.say(traceback.format_exc())
        d.info(
            f"{name}: the scenario itself could not run ({error.__class__.__name__}: {error}); nothing concluded"
        )


# ---- scenarios -------------------------------------------------------------------------------


def environment() -> None:
    umask = os.umask(0)
    os.umask(umask)
    d.say(
        f"user={pwd.getpwuid(os.geteuid()).pw_name} euid={os.geteuid()} egid={os.getegid()} umask={umask:04o}"
    )
    d.say(f"python={sys.version.split()[0]} platform={sys.platform}")
    d.say(f"os.chmod in os.supports_follow_symlinks = {os.chmod in os.supports_follow_symlinks}")
    d.say(f"os.utime in os.supports_follow_symlinks = {os.utime in os.supports_follow_symlinks}")
    d.say(f"os.stat  in os.supports_follow_symlinks = {os.stat in os.supports_follow_symlinks}")
    d.say(
        f"hasattr(os.path, 'isjunction') = {hasattr(os.path, 'isjunction')}  (junctions are a Windows-only concept)"
    )
    for knob in ("protected_symlinks", "protected_hardlinks"):
        try:
            d.say(f"/proc/sys/fs/{knob} = {Path('/proc/sys/fs/' + knob).read_text().strip()}")
        except OSError as error:
            d.say(f"/proc/sys/fs/{knob}: {error}")
    real = Path(ORIGINAL_ROOT)
    d.say("provisioned documents root: " + d.describe(real))
    fs = subprocess.run(
        ["stat", "-f", "-c", "filesystem type=%T", str(real)], capture_output=True, text=True
    )
    d.say((fs.stdout or fs.stderr).strip())
    d.say("scenario base (inside the root): " + d.describe(BASE))
    d.info(
        "branch taken by services._remove on this platform: "
        + (
            "os.chmod(follow_symlinks=False) (no link followed by the mode change)"
            if os.chmod in os.supports_follow_symlinks
            else "plain os.chmod (FOLLOWS a link swapped in after the lstat check; the documented residual window)"
        )
    )


def a_control_and_ages() -> None:
    root, _outside = fresh("A")
    expired = stage("A-expired", NOW - 72 * HOUR)
    path = obj_path(expired)
    d.say("object as the application wrote it: " + d.describe(path))
    d.say("its shard directory:                " + d.describe(path.parent))
    shard = root / "ab"
    shard.mkdir(exist_ok=True)
    plan = {
        "ab" + "1" * 30: ("older than 3 days", OLD, True),
        "ab" + "2" * 30: ("1 hour old", (NOW - HOUR).timestamp(), False),
        "ab" + "3" * 30: ("23 hours old", (NOW - 23 * HOUR).timestamp(), False),
        "ab" + "4" * 30: ("modified 2 hours in the FUTURE", (NOW + 2 * HOUR).timestamp(), False),
        "ab" + "5" * 30: ("25 hours old", (NOW - 25 * HOUR).timestamp(), True),
    }
    for name, (_why, when, _gone) in plan.items():
        (shard / name).write_bytes(PDF)
        make_old(shard / name, when)
    show_tree("before", root)
    count, error = cleanup()
    show_tree("after", root)
    row_left = Attachment.objects.filter(pk=expired.pk).exists()
    d.say(f"cleanup_expired -> {count!r}, exception={error!r}; staged row still present={row_left}")
    wrong = [
        f"{name[:6]}.. ({why}) {'survived' if (shard / name).exists() else 'removed'}"
        for name, (why, _when, gone) in plan.items()
        if (shard / name).exists() == gone
    ]
    ok = error is None and count == 3 and not row_left and not path.exists() and not wrong
    (d.passed if ok else d.failed)(
        "A control: the expired staged upload (row and file) and the two orphans older than 24 hours were "
        "removed, orphans of 1 h, 23 h and a future mtime survived (count=3)"
        if ok
        else f"A control: unexpected result count={count!r} error={error!r} row_left={row_left} wrong={wrong}"
    )


def b_symlink_to_outside_file() -> None:
    _root, outside = fresh("B")
    victim = outside / "victim.pdf"
    victim.write_bytes(PDF)
    victim.chmod(0o640)
    att = stage("B", NOW - 72 * HOUR)
    path = obj_path(att)
    path.unlink()
    os.symlink(victim, path)
    before = d.describe(victim)
    d.say("staged object path is now: " + d.describe(path))
    d.say("victim before:             " + before)
    count, error = cleanup()
    after = d.describe(victim)
    d.say(f"cleanup_expired -> {count!r}, exception={error!r}")
    d.say("victim after:              " + after)
    d.say("object path after:         " + d.describe(path))
    d.say(f"row still present: {Attachment.objects.filter(pk=att.pk).exists()}")
    intact = error is None and victim.read_bytes() == PDF and before == after
    (d.passed if intact else d.failed)(
        "B staged row whose object path is a symlink to a file outside the root: the outside file was neither "
        "deleted, followed nor re-moded"
        if intact
        else f"B symlink-to-outside-file: OUTSIDE FILE AFFECTED or cleanup raised (error={error!r}); before/after differ"
    )
    d.info(
        f"B detail: row deleted={not Attachment.objects.filter(pk=att.pk).exists()}, symlink left in place="
        f"{os.path.islink(path)}, removed count={count!r} (a left-behind link is skipped by every later pass: a harmless leak)"
    )


def c_symlink_to_outside_directory() -> None:
    _root, outside = fresh("C")
    target = outside / "dir"
    target.mkdir()
    (target / "inner.pdf").write_bytes(PDF)
    att = stage("C", NOW - 72 * HOUR)
    path = obj_path(att)
    path.unlink()
    os.symlink(target, path, target_is_directory=True)
    before = (d.describe(target), d.describe(target / "inner.pdf"))
    count, error = cleanup()
    after = (d.describe(target), d.describe(target / "inner.pdf"))
    d.say(f"cleanup_expired -> {count!r}, exception={error!r}")
    d.say(
        "outside dir before/after: "
        + ("identical" if before == after else f"CHANGED {before} -> {after}")
    )
    ok = error is None and before == after and (target / "inner.pdf").read_bytes() == PDF
    (d.passed if ok else d.failed)(
        "C staged row whose object path is a symlink to a directory outside the root: the directory and its "
        "content were not touched"
        if ok
        else f"C symlink-to-directory: outside directory affected or cleanup raised (error={error!r})"
    )


def d_orphan_symlinks() -> None:
    root, outside = fresh("D")
    victim = outside / "victim.pdf"
    victim.write_bytes(PDF)
    victim.chmod(0o640)
    make_old(victim)
    target = outside / "dir"
    target.mkdir()
    (target / "inner.pdf").write_bytes(PDF)
    shard = root / "ab"
    shard.mkdir()
    link_file, link_dir = shard / key30(), shard / key30()
    os.symlink(victim, link_file)
    make_old(link_file)
    os.symlink(target, link_dir, target_is_directory=True)
    make_old(link_dir)
    before = (d.describe(victim), d.describe(target / "inner.pdf"))
    show_tree("before", root)
    count, error = cleanup()
    show_tree("after", root)
    after = (d.describe(victim), d.describe(target / "inner.pdf"))
    d.say(f"cleanup_expired -> {count!r}, exception={error!r}")
    ok = (
        error is None
        and count == 0
        and before == after
        and os.path.islink(link_file)
        and os.path.islink(link_dir)
    )
    (d.passed if ok else d.failed)(
        "D orphan-named symlinks (to a file and to a directory outside the root, both aged): skipped by the "
        "orphan pass; targets untouched; nothing counted as removed"
        if ok
        else f"D orphan symlinks: count={count!r} error={error!r} targets_unchanged={before == after}"
    )


def e_symlinked_shard_directory() -> None:
    root, outside = fresh("E")
    att = stage("E", NOW - 72 * HOUR)
    shard = att.storage_key[:2]
    moved = outside / f"shard_{shard}"
    os.rename(root / shard, moved)  # the real shard directory now lives outside the root...
    os.symlink(moved, root / shard)  # ...and the root's shard name is a symlink to it
    staged_file = moved / att.storage_key
    orphan = moved / (shard + "9" * 30)
    orphan.write_bytes(PDF)
    make_old(orphan)
    d.say("root/<shard>: " + d.describe(root / shard))
    d.say("outside staged object (reachable through the link): " + d.describe(staged_file))
    d.say("outside orphan-named aged file:                    " + d.describe(orphan))
    count, error = cleanup()
    d.say(f"cleanup_expired -> {count!r}, exception={error!r}")
    staged_gone = not os.path.lexists(staged_file)
    orphan_ok = orphan.exists() and orphan.read_bytes() == PDF
    d.say(
        f"outside staged object still exists: {not staged_gone}; outside orphan still exists: {orphan_ok}"
    )
    (d.failed if staged_gone else d.passed)(
        "E1 staged-row pass through a SYMLINKED SHARD DIRECTORY: "
        + (
            "FINDING: the file BEHIND the link (outside the root) was chmod-ed and DELETED; services._remove "
            "lstat()s only the last path component, so a symlinked <root>/<shard> is followed (services.py _remove, "
            "called from cleanup_expired staged loop)"
            if staged_gone
            else "the object behind the link was left alone"
        )
    )
    (d.passed if orphan_ok and error is None else d.failed)(
        "E2 orphan pass over a symlinked shard directory: skipped (aged orphan-named file behind the link untouched)"
        if orphan_ok and error is None
        else f"E2 orphan pass followed the symlinked shard or raised (error={error!r})"
    )


def f_symlinked_root() -> None:
    real = BASE / "root_F_real"
    real.mkdir()
    link = BASE / "root_F_link"
    os.symlink(real, link)
    (BASE / "outside_F").mkdir()
    settings.CLINIC_DOCUMENTS_ROOT = str(link)
    d.say("configured root: " + d.describe(link))
    d.say(
        f"documents_root_problem(link, production=True) -> {documents_root_problem(str(link), production=True)!r}"
    )
    d.say(f"services.storage_root() -> {services.storage_root()!s}  (no refusal)")
    att = stage("F", NOW - 72 * HOUR)
    staged_real = real / att.storage_key[:2] / att.storage_key
    shard = real / "ab"
    shard.mkdir(exist_ok=True)
    orphan = shard / key30()
    orphan.write_bytes(PDF)
    make_old(orphan)
    d.say("staged object written through the link: " + d.describe(staged_real))
    count, error = cleanup()
    d.say(f"cleanup_expired -> {count!r}, exception={error!r}")
    orphan_survived = orphan.exists()
    staged_removed = not staged_real.exists()
    d.say(
        f"orphan survived: {orphan_survived}; staged object removed through the link: {staged_removed}"
    )
    (d.passed if orphan_survived and error is None else d.failed)(
        "F1 symlinked root: the ORPHAN pass is skipped (an aged orphan behind the link survived)"
        if orphan_survived and error is None
        else f"F1 symlinked root: the orphan pass ran through the link or cleanup raised (error={error!r})"
    )
    d.info(
        f"F2 symlinked root is refused only for the orphan pass: the staged-row pass "
        f"{'DID' if staged_removed else 'did not'} delete an expired staged object through the link "
        f"(count={count!r}); stage_upload also writes through it and the production settings validator accepts it"
    )


def g_hard_links() -> None:
    root, outside = fresh("G")
    precious = outside / "precious.pdf"
    precious.write_bytes(PDF)
    precious.chmod(0o440)
    shard = root / "ab"
    shard.mkdir()
    name = shard / key30()
    os.link(precious, name)
    make_old(name)  # one inode, so both names are aged
    before = d.describe(precious)
    d.say("outside file (before): " + before)
    d.say("orphan name:           " + d.describe(name))
    count, error = cleanup()
    after = d.describe(precious)
    d.say(f"cleanup_expired -> {count!r}, exception={error!r}")
    d.say("outside file (after):  " + after)
    d.say("orphan name (after):   " + d.describe(name))
    intact = error is None and precious.read_bytes() == PDF and before == after
    (d.passed if intact else d.failed)(
        "G1 orphan name hard-linked to a file outside the root: the other link's content and mode (0440) are intact"
        if intact
        else f"G1 hard link: outside file changed or cleanup raised (error={error!r})"
    )
    d.info(
        f"G1 detail: the orphan name was {'left in place' if name.exists() else 'unlinked'} "
        f"(count={count!r}); the code refuses any name with st_nlink>1, which is stricter than 'may unlink the name'"
    )

    att = stage("G2", NOW - 72 * HOUR)
    path = obj_path(att)
    second = outside / "second-name.pdf"
    os.link(path, second)
    count2, error2 = cleanup()
    d.say(
        f"G2 expired staged object that also has an outside name: cleanup -> {count2!r}, exception={error2!r}, "
        f"row present={Attachment.objects.filter(pk=att.pk).exists()}, object exists={path.exists()}, "
        f"outside name exists={second.exists()} content ok={second.exists() and second.read_bytes() == PDF}"
    )
    ok2 = error2 is None and second.exists() and second.read_bytes() == PDF
    (d.passed if ok2 else d.failed)(
        "G2 staged row whose object has a second (outside) name: the content stays reachable; row deleted, object "
        "left (a harmless leak the orphan pass will also skip)"
        if ok2
        else "G2 hard-linked staged object: content lost or cleanup raised"
    )


def h_odd_names() -> None:
    root, _outside = fresh("H")
    shard = root / "ab"
    shard.mkdir()
    base = os.fsencode(str(shard))

    def mk(name: bytes) -> None:
        fd = os.open(base + b"/" + name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        os.write(fd, PDF)
        os.close(fd)
        make_old(base + b"/" + name)

    ab30 = "ab" + "c" * 30
    odd_files = [
        ("ab" + "c" * 29 + " ").encode(),  # 32 characters, trailing space
        ("ab" + "c" * 29 + "\n").encode(),  # 32 characters, trailing newline
        ("ab" + "c" * 31).encode(),  # 33 hex characters
        ("ab" + "c" * 29).encode(),  # 31 hex characters
        ("ab" + "C" * 30).encode(),  # upper case
        ("." + ab30).encode(),  # hidden
        (ab30 + ".pdf").encode(),  # with an extension
        ("ab" + "٣" * 30).encode(),  # Arabic-Indic digits (\d would match, [0-9] must not)
        b"ab" + b"c" * 28 + b"\xff\xfe",  # not valid UTF-8
        ("ab" + "ZZ " * 10).encode(),
    ]
    for name in odd_files:
        mk(name)
    (shard / ("ab" + "d" * 30)).mkdir()  # a directory with a key name
    (shard / ("ab" + "d" * 30) / "inner").write_bytes(PDF)
    os.mkfifo(shard / ("ab" + "e" * 30))  # a FIFO with a key name (an open() would block)
    make_old(shard / ("ab" + "e" * 30))
    (root / "cd").write_bytes(PDF)  # a REGULAR FILE where a shard directory would be
    make_old(root / "cd")
    for stray in ("AB", "abc", ".hidden"):
        (root / stray).mkdir()
        (root / stray / ("ab" + "f" * 30)).write_bytes(PDF)
        make_old(root / stray / ("ab" + "f" * 30))
    control = shard / ("ab" + "b" * 30)
    control.write_bytes(PDF)
    make_old(control)
    before = d.tree(root)
    show_tree("before", root)
    count, error = cleanup()
    show_tree("after", root)
    after = d.tree(root)
    d.say(f"cleanup_expired -> {count!r}, exception={error!r}")
    expected_after = [line for line in before if "'ab/" + "ab" + "b" * 30 + "'" not in line]
    ok = error is None and count == 1 and after == expected_after
    (d.passed if ok else d.failed)(
        "H odd names (trailing space/newline, 31/33 characters, upper case, hidden, extension, non-ASCII digits, "
        "invalid UTF-8, a directory and a FIFO with key names, a regular file named like a shard, upper-case and "
        "3-letter directories): all survived; only the true aged orphan was removed (count=1)"
        if ok
        else f"H odd names: count={count!r} error={error!r}; survivors differ from expectation"
    )


def j_attached_object() -> None:
    _root, _outside = fresh("J")
    att = stage("J", NOW - 72 * HOUR)
    services.attach(att.pk, by=USER, at=NOW - 71 * HOUR, purpose="supplier_invoice")
    path = obj_path(att)
    make_old(path)
    d.say("attached object: " + d.describe(path))
    count, error = cleanup()
    row = Attachment.objects.filter(pk=att.pk).first()
    d.say(
        f"cleanup_expired -> {count!r}, exception={error!r}; row status={getattr(row, 'status', None)!r}"
    )
    readable = False
    try:
        readable = row is not None and services.read(row).data == PDF
    except Exception as exc:
        d.say(f"services.read failed: {exc!r}")
    ok = (
        error is None
        and count == 0
        and row is not None
        and row.status == "attached"
        and path.exists()
        and readable
    )
    (d.passed if ok else d.failed)(
        "J an ATTACHED object (file aged 3 days, row expired 2 days ago) was never touched: row, file and "
        "SHA-256-checked read all intact"
        if ok
        else f"J attached object affected: count={count!r} error={error!r} row={row!r}"
    )


def k_permission_failures() -> None:
    if os.geteuid() == 0:
        d.info(
            "K permission scenarios skipped: running as root, where mode bits do not stop anything"
        )
        return
    root, _outside = fresh("K1")
    planted = {}
    for name in ("aa", "ff"):
        (root / name).mkdir()
        planted[name] = root / name / key30(name)
        planted[name].write_bytes(PDF)
        make_old(planted[name])
    os.chmod(root / "aa", 0o000)  # as left by a restore performed by root or a bad chown
    count, error = cleanup()
    os.chmod(root / "aa", 0o755)
    d.say(f"K1 unreadable shard dir 'aa' (mode 000): cleanup -> {count!r}, exception={error!r}")
    d.say(
        f"   orphan in 'aa' present={planted['aa'].exists()}, orphan in 'ff' present={planted['ff'].exists()}"
    )
    if isinstance(error, PermissionError):
        d.failed(
            "K1 an unreadable shard directory makes cleanup_expired RAISE PermissionError out of the orphan scan "
            "(os.scandir in _orphan_candidates is not guarded): one bad directory stops the whole pass, every run "
            "(a POSIX-only failure, e.g. after a restore as root; the Windows tests could not hit it)"
        )
    else:
        d.passed(
            f"K1 an unreadable shard directory did not abort the pass (count={count!r}, error={error!r})"
        )

    root, _outside = fresh("K2")
    att = stage("K2", NOW - 72 * HOUR)
    path = obj_path(att)
    orphan_shard = root / "ee"
    orphan_shard.mkdir()
    orphan = orphan_shard / key30("ee")
    orphan.write_bytes(PDF)
    make_old(orphan)
    os.chmod(path.parent, 0o555)  # shard of the staged object is read-only
    os.chmod(orphan_shard, 0o555)  # and so is the orphan's
    count, error = cleanup()
    os.chmod(path.parent, 0o755)
    os.chmod(orphan_shard, 0o755)
    row = Attachment.objects.filter(pk=att.pk).exists()
    d.say(f"K2 read-only shard directories: cleanup -> {count!r}, exception={error!r}")
    d.say(
        f"   staged row still present={row}, staged object exists={path.exists()}, orphan exists={orphan.exists()}"
    )
    if isinstance(error, PermissionError):
        d.failed(
            "K2 a read-only shard directory makes services._remove raise PermissionError from unlink(): only "
            "FileNotFoundError is handled, so cleanup_expired aborts; for a staged row the DATABASE ROW IS ALREADY "
            f"DELETED before the file removal (row still present={row}), leaving the file as an orphan"
        )
    else:
        d.passed(
            f"K2 read-only shard directories were handled without aborting (count={count!r}, error={error!r})"
        )


def tests_assumed_versus_observed() -> None:
    d.heading("What the Windows-run tests assumed versus what POSIX showed (G03-17)")
    for line in (
        "test_cleanup_touches_only_storage_keys_and_never_follows_links: the real directory-symlink branch is skipped "
        "on Windows (_plant_directory_link returns False when os.name == 'nt'); the junction is SIMULATED by "
        "monkeypatching os.path.isjunction. No symlink to a FILE, no symlinked shard on the staged-row path and no "
        "symlinked root were ever exercised. Here: B, C, D, E, F.",
        "test_cleanup_leaves_a_key_named_file_with_a_second_name_and_its_mode: asserts os.access(path, W_OK) is false "
        "for the hard-linked name, which on Windows reflects only the read-only attribute. Here: G1 compares the "
        "full lstat mode, link count and content before and after.",
        "No test creates an unreadable or read-only directory; os.chmod permission semantics differ on Windows. "
        "Here: K1, K2.",
        "File modes: the tests check os.access(W_OK) only. The mode and group of app-created files and shard "
        "directories under the provisioned root are in drill check 2.",
    ):
        d.info(line)


# ---- main ------------------------------------------------------------------------------------


def main() -> None:
    global USER, BASE
    real = Path(ORIGINAL_ROOT)
    BASE = real / f".drill-f-{d.stamp()}-{os.getpid()}"
    try:
        BASE.mkdir(mode=0o700)
    except OSError as error:
        d.info(
            f"cannot create a scenario directory inside the documents root ({error}); nothing run"
        )
        d.finish(0)
        return
    d.say(f"scenario base: {BASE}")
    try:
        try:
            with transaction.atomic():
                USER = User.objects.create_user("syn-drill-f", "SYN Drill F")
                run("Environment", environment)
                run("A control and age boundaries", a_control_and_ages)
                run(
                    "B staged row, object path is a symlink to a file outside",
                    b_symlink_to_outside_file,
                )
                run(
                    "C staged row, object path is a symlink to a directory outside",
                    c_symlink_to_outside_directory,
                )
                run("D orphan-named symlinks (file and directory)", d_orphan_symlinks)
                run("E symlinked shard directory", e_symlinked_shard_directory)
                run("F symlinked root", f_symlinked_root)
                run("G hard links", g_hard_links)
                run("H odd names and entry types", h_odd_names)
                run("J attached object", j_attached_object)
                run("K permission failures (POSIX only)", k_permission_failures)
                raise _Rollback  # roll back every row the scenarios created
        except _Rollback:
            pass
        settings.CLINIC_DOCUMENTS_ROOT = ORIGINAL_ROOT
        left_rows = Attachment.objects.filter(source_name__startswith="SYN-DRILL-F-").count()
        left_users = User.objects.filter(username="syn-drill-f").count()
        (d.passed if left_rows == 0 and left_users == 0 else d.failed)(
            f"no database rows left behind (attachments={left_rows}, users={left_users})"
        )
        tests_assumed_versus_observed()
    finally:
        settings.CLINIC_DOCUMENTS_ROOT = ORIGINAL_ROOT
        try:
            d.force_remove_tree(BASE)
        except OSError as error:
            d.failed(f"could not remove the scenario directory {BASE}: {error}")
        else:
            (d.passed if not BASE.exists() else d.failed)(
                f"scenario files removed ({BASE} exists={BASE.exists()})"
            )
    sys.stdout.flush()
    sys.exit(0)  # verdicts are in the @@ lines; a non-zero exit is reserved for a crash


if __name__ == "__main__":
    main()
