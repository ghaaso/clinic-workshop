"""Shared helpers for the drill (f) VM-side scripts. Synthetic only; nothing here talks to anything
but the local application database and the local file system of the staging VM.

Output protocol: free-form evidence lines, plus verdict lines that the host script turns into
result_pass / result_fail / result_info entries:

    @@PASS@@ text      the check ran and the observed behaviour met the stated expectation
    @@FAIL@@ text      the check ran and the observed behaviour did not meet it
    @@INFO@@ text      observation, or a check that could not run (neither pass nor fail)

Verdict text must stay on one line.
"""

from __future__ import annotations

import os
import stat
import sys
import time

try:
    sys.stdout.reconfigure(errors="backslashreplace")  # file names in the evidence may be odd
except (AttributeError, ValueError):
    pass


def _line(kind: str, text: str) -> None:
    print(f"@@{kind}@@ " + " ".join(str(text).split()), flush=True)


def passed(text: str) -> None:
    _line("PASS", text)


def failed(text: str) -> None:
    _line("FAIL", text)


def info(text: str) -> None:
    _line("INFO", text)


def say(text: str = "") -> None:
    print(text, flush=True)


def heading(text: str) -> None:
    print(f"\n--- {text}", flush=True)


def bootstrap_django() -> None:
    """The wrapper sets DJANGO_SETTINGS_MODULE and PYTHONPATH; set up Django if nobody has."""
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "clinic.settings.production")
    import django

    django.setup()


def describe(path: os.PathLike[str] | str | bytes) -> str:
    """lstat-style one-liner: type, octal mode, owner:group (numeric), link count, inode, size."""
    try:
        info_ = os.lstat(path)
    except OSError as error:
        shown = os.fsdecode(path) if isinstance(path, bytes) else str(path)
        return f"{shown}: <{error.__class__.__name__}: {error.strerror}>"
    kinds = {
        stat.S_IFREG: "file", stat.S_IFDIR: "dir", stat.S_IFLNK: "symlink",
        stat.S_IFIFO: "fifo", stat.S_IFSOCK: "socket", stat.S_IFCHR: "chardev", stat.S_IFBLK: "blockdev",
    }  # fmt: skip
    kind = kinds.get(stat.S_IFMT(info_.st_mode), "other")
    shown = os.fsdecode(path) if isinstance(path, bytes) else str(path)
    extra = ""
    if stat.S_ISLNK(info_.st_mode):
        extra = f" -> {os.readlink(path)!s}"
    return (
        f"{kind:7} {stat.S_IMODE(info_.st_mode):04o} {info_.st_uid}:{info_.st_gid} "
        f"nlink={info_.st_nlink} ino={info_.st_ino} size={info_.st_size} {shown!r}{extra}"
    )


def tree(root: os.PathLike[str] | str) -> list[str]:
    """Sorted listing of everything under root without following links (relative, typed)."""
    out: list[str] = []
    for current, dirs, files in os.walk(os.fsencode(os.fspath(root)), followlinks=False):
        for name in sorted(dirs + files):
            full = os.path.join(current, name)
            rel = os.fsdecode(os.path.relpath(full, os.fsencode(os.fspath(root))))
            mode = os.lstat(full).st_mode
            tag = (
                "L" if stat.S_ISLNK(mode) else "D" if stat.S_ISDIR(mode)
                else "F" if stat.S_ISREG(mode) else "P" if stat.S_ISFIFO(mode) else "?"
            )  # fmt: skip
            out.append(f"{tag} {rel!r}")
    return sorted(out)


def force_remove_tree(path: os.PathLike[str] | str) -> None:
    """rmtree that never follows links and repairs modes it needs to (the scenarios leave
    read-only files and mode-000 directories behind on purpose)."""
    target = os.fspath(path)
    try:
        mode = os.lstat(target).st_mode
    except FileNotFoundError:
        return
    if stat.S_ISLNK(mode) or not stat.S_ISDIR(mode):
        os.unlink(target)
        return
    os.chmod(target, 0o700)
    with os.scandir(target) as entries:
        children = [entry.path for entry in entries]
    for child in children:
        force_remove_tree(child)
    os.rmdir(target)


def stamp() -> str:
    return time.strftime("%Y%m%dT%H%M%S", time.gmtime())


def finish(code: int = 0) -> None:
    sys.stdout.flush()
    sys.exit(code)
