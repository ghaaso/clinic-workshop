"""Staged upload, validation, attaching, reading and orphan cleanup of attachments (S03).

- Upload: at most ``MAX_BYTES``; the type is decided from the file's first bytes (PDF, JPEG,
  PNG), never from the name or the browser's claim; anything else is refused. The content is
  hashed and written once under a random key (exclusive create, then read-only), and the row
  is created "staged" with an expiry.
- Attach: the record that owns the file (a delivery check) attaches it inside its own
  transaction; only the uploader may attach their staged file, before it expires. Attached
  files are never removed.
- Read: the bytes are checked against the stored SHA-256 on every read; a mismatch is refused.
- Cleanup: removes staged rows past their expiry with their files, and files that have no row
  and are older than the staging period (a crash between writing a file and committing its
  row). It never touches an attached file, a symbolic link, or a name that is not a storage
  key in its own two-character directory. It never follows a link at the root or at the
  two-character directory (S11, F-S03-1: on POSIX the directories are opened one at a time
  without following links and the file is unlinked relative to the directory it was found in),
  and one unreadable directory or file is reported and skipped, never allowed to stop the pass
  (F-S03-2). The management command ``cleanup_documents`` is the entry point a timer runs.
- Stored files are mode 0440: readable by the owner and its group only, so the files do not
  depend on the directory's mode alone to stay private (F-S03-3).

Storage is local files under ``CLINIC_DOCUMENTS_ROOT``: an absolute directory that is not the
code tree or above it (development default ``var/documents`` beside the project; production
requires the variable, settings/environment.py). S11 chooses where files and backups live.
"""

from __future__ import annotations

import errno
import hashlib
import os
import re
import stat
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import IO, Final

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.db import transaction

from clinic.documents.models import Attachment
from clinic.identity.models import User
from clinic.settings.environment import documents_root_problem
from clinic.shared.errors import ClinicError, ErrorCode

MAX_BYTES: Final = 10 * 1024 * 1024
STAGING_LIFETIME: Final = timedelta(hours=24)
_CHUNK: Final = 64 * 1024
_KEY: Final = re.compile(r"[0-9a-f]{32}")
_SIGNATURES: Final = (
    (b"%PDF-", "application/pdf"),
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"\x89PNG\r\n\x1a\n", "image/png"),
)


def storage_root() -> Path:
    """The configured root, refused (ImproperlyConfigured) if relative or the code tree."""
    configured = getattr(settings, "CLINIC_DOCUMENTS_ROOT", None)
    root = str(configured) if configured else str(Path(settings.BASE_DIR) / "var" / "documents")
    if (problem := documents_root_problem(root, production=False)) is not None:
        raise ImproperlyConfigured(problem)
    return Path(root)


def _path(key: str) -> Path:
    return storage_root() / key[:2] / key


def _invalid(message: str) -> ClinicError:
    return ClinicError(
        ErrorCode.INVALID_VALUE, message, field_errors={"invoice_attachment": [message]}
    )


def sniff(head: bytes) -> str | None:
    for signature, media_type in _SIGNATURES:
        if head.startswith(signature):
            return media_type
    return None


def _clean_name(name: str) -> str:
    base = os.path.basename(name.replace("\\", "/"))
    printable = "".join(ch for ch in base if ch.isprintable())
    return " ".join(printable.split())[:120] or "file"


def stage_upload(
    stream: IO[bytes], *, source_name: str, purpose: str, uploaded_by: User, at: datetime
) -> Attachment:
    """Validate and store one uploaded file; return its staged row.

    The caller has already checked the uploader's capability for ``purpose``.
    """
    digest = hashlib.sha256()
    chunks: list[bytes] = []
    size = 0
    while True:
        chunk = stream.read(_CHUNK)
        if not chunk:
            break
        size += len(chunk)
        if size > MAX_BYTES:
            raise _invalid(f"The file is larger than {MAX_BYTES // (1024 * 1024)} MB.")
        digest.update(chunk)
        chunks.append(chunk)
    if size == 0:
        raise _invalid("The file is empty.")
    content = b"".join(chunks)
    media_type = sniff(content[:16])
    if media_type is None:
        raise _invalid("Attach a PDF, JPEG or PNG file.")
    key = uuid.uuid4().hex
    path = _path(key)
    path.parent.mkdir(mode=0o750, parents=True, exist_ok=True)
    # Created with its final mode (owner and group read), never wider for even a moment (GS-07);
    # exclusive: a key is written once and never overwritten.
    descriptor = os.open(
        path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o440
    )
    with os.fdopen(descriptor, "wb") as handle:
        handle.write(content)
    path.chmod(0o440)  # owner and group read, nothing for others (F-S03-3)
    try:
        with transaction.atomic():
            return Attachment.objects.create(
                storage_key=key,
                sha256=digest.hexdigest(),
                media_type=media_type,
                size_bytes=size,
                source_name=_clean_name(source_name),
                purpose=purpose,
                uploaded_by=uploaded_by,
                uploaded_at=at,
                expires_at=at + STAGING_LIFETIME,
            )
    except BaseException:
        _remove(path)
        raise


def attach(attachment_id: uuid.UUID, *, by: User, at: datetime, purpose: str) -> Attachment:
    """Mark a staged file attached (call inside the owning record's transaction)."""
    if not transaction.get_connection().in_atomic_block:
        raise RuntimeError("attach must run inside the owning record's transaction.")
    row = Attachment.objects.select_for_update().filter(pk=attachment_id).first()
    if row is None or row.uploaded_by_id != by.pk or row.purpose != purpose:
        raise _invalid("That file is not one of your uploads; upload it again.")
    if row.status == "attached":
        raise _invalid("That file is already attached to another record.")
    if row.expires_at <= at:
        raise _invalid("That upload expired; upload the file again.")
    row.status = "attached"
    row.attached_at = at
    row.save(update_fields=["status", "attached_at"])
    return row


@dataclass(frozen=True, slots=True)
class Content:
    attachment: Attachment
    data: bytes


def read(attachment: Attachment) -> Content:
    """The stored bytes, refused if missing, unreadable, a link, or no longer matching the
    recorded SHA-256. Read-only mode and this check detect a change; they do not prevent one."""
    path = _path(attachment.storage_key)
    try:
        if path.is_symlink():
            raise OSError("stored file is a symbolic link")
        data = path.read_bytes()
    except OSError as error:
        raise ClinicError(
            ErrorCode.INVALID_VALUE,
            "This file cannot be read from storage; it is not shown.",
            suggested_next_action="Tell the maintainer; the original record is unchanged.",
        ) from error
    if hashlib.sha256(data).hexdigest() != attachment.sha256:
        raise ClinicError(
            ErrorCode.INVALID_VALUE,
            "This file's content does not match what was stored; it is not shown.",
            suggested_next_action="Tell the maintainer; the original record is unchanged.",
        )
    return Content(attachment, data)


def _remove(path: Path) -> bool:
    """Remove one stored file; never a link, and never a file with another name (a hard link),
    whose shared inode a mode change would alter (S03 gate X8).

    The write bit is restored without following links where the platform allows it; elsewhere
    the mode change follows a link swapped in after the check, a window this cannot
    close. Unlinking removes only this name. Used where the caller has just created the file
    itself and, on Windows, by :func:`_remove_key`.
    """
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink > 1:
            return False
        if os.chmod in os.supports_follow_symlinks:
            os.chmod(path, 0o644, follow_symlinks=False)
        else:
            os.chmod(path, 0o644)
        path.unlink()
    except FileNotFoundError:
        return False
    return True


class UnsafeLocation(OSError):
    """The root or a two-character directory is a link (or not a directory): nothing was touched."""


class NotPlainFile(OSError):
    """The stored file has another name or is not a regular file: it is left alone and reported."""


class InvalidKey(OSError):
    """The key is not a storage key (a row changed by hand): no path is built from it (GT-23)."""


_DIR_FLAGS: Final = (
    0
    if os.name == "nt"
    else os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
)


def _is_link(path: Path | str) -> bool:
    return os.path.islink(path) or os.path.isjunction(path)


def _open_directory(name: str | Path, dir_fd: int | None = None) -> int:
    try:
        return os.open(name, _DIR_FLAGS, dir_fd=dir_fd)
    except OSError as error:
        if error.errno in (errno.ELOOP, errno.ENOTDIR):  # a link, or not a directory
            raise UnsafeLocation(error.errno, "not a plain directory", str(name)) from error
        raise


def _remove_key(root: Path, key: str) -> bool:
    """Remove the stored file ``key`` below ``root`` without following a link at the root or the
    two-character directory. True when removed; False when the file is absent. Raises
    :class:`UnsafeLocation` for a link, :class:`NotPlainFile` for a hard-linked, linked or
    non-regular file, :class:`InvalidKey` for a key that is not a storage key and ``OSError``
    for anything the operating system refuses (the caller records it and goes on).

    POSIX: the root and the directory are opened with ``O_NOFOLLOW``, the file is examined with
    ``lstat`` relative to that open directory and unlinked relative to it, so a link swapped in
    afterwards cannot redirect the removal; no mode change is needed to unlink. Windows: the
    directories are checked for links and junctions first, then :func:`_remove` runs (a check
    followed by a use: the window that platform cannot close).
    """
    if not _KEY.fullmatch(key):
        raise InvalidKey(errno.EINVAL, "not a storage key")
    if os.name == "nt":
        shard = root / key[:2]
        if _is_link(root) or _is_link(shard):
            raise UnsafeLocation(errno.ELOOP, "root or directory is a link", str(shard))
        path = shard / key
        # lstat, not exists/is_file/stat: those follow a symbolic link, so a link where the file
        # belongs would read as absent (or as the file behind it) and be skipped silently (GT-19)
        try:
            info = path.lstat()
        except FileNotFoundError:
            return False
        if _is_link(path) or not stat.S_ISREG(info.st_mode) or info.st_nlink > 1:
            raise NotPlainFile(errno.EPERM, "not a plain single-name file", key[:2])
        return _remove(path)
    try:
        root_fd = _open_directory(root)
    except FileNotFoundError:
        return False
    try:
        try:
            shard_fd = _open_directory(key[:2], root_fd)
        except FileNotFoundError:
            return False
        try:
            try:
                info = os.stat(key, dir_fd=shard_fd, follow_symlinks=False)
            except FileNotFoundError:
                return False
            if not stat.S_ISREG(info.st_mode) or info.st_nlink > 1:
                raise NotPlainFile(errno.EPERM, "not a plain single-name file", key[:2])
            os.unlink(key, dir_fd=shard_fd)
            return True
        finally:
            os.close(shard_fd)
    finally:
        os.close(root_fd)


def _orphan_candidates(
    root: Path, cutoff: float, problems: list[str], reported: set[str] | None = None
) -> list[Path]:
    """Regular files laid out as storage keys (``ab/ab...``, 32 hex characters, in the
    directory named by their first two) and older than ``cutoff``. Links and Windows
    junctions are skipped at both levels and nothing else under the root is considered.
    A directory that cannot be read is recorded in ``problems`` and skipped; a directory the
    expired pass already reported (``reported``) is not reported a second time."""
    found: list[Path] = []
    try:
        with os.scandir(root) as scan:
            directories = list(scan)
    except OSError as error:
        problems.append(f"documents root cannot be listed ({type(error).__name__})")
        return found
    for directory in directories:
        if not re.fullmatch(r"[0-9a-f]{2}", directory.name):
            continue
        if directory.is_symlink() or os.path.isjunction(directory.path):
            # reported on every run, not once: a link in a shard's place stays a problem
            if directory.name not in (reported or ()):
                problems.append(f"directory {directory.name} is a link; files behind it left alone")
            continue
        if not directory.is_dir(follow_symlinks=False):
            continue
        try:
            with os.scandir(directory.path) as files:
                for entry in files:
                    if not _KEY.fullmatch(entry.name) or entry.name[:2] != directory.name:
                        continue
                    info = entry.stat(follow_symlinks=False)
                    if (
                        info.st_mtime <= cutoff
                    ):  # any kind: a non-regular one is reported, not skipped
                        found.append(Path(entry.path))
        except OSError as error:
            problems.append(f"directory {directory.name} cannot be read ({type(error).__name__})")
    return found


@dataclass(frozen=True, slots=True)
class CleanupReport:
    """What one cleanup pass did: files removed, and one line per thing it had to skip (a link at
    the root or a directory, a directory or file the operating system refused). No path beyond
    the two-character directory and no content is recorded."""

    removed: int
    problems: tuple[str, ...]


def cleanup_report(at: datetime) -> CleanupReport:
    """Remove staged uploads past their expiry, and files with no row older than the staging
    period; skip and report what cannot be handled. Attached files are never touched."""
    removed = 0
    problems: list[str] = []
    root = storage_root()
    if root.is_symlink() or root.is_junction():
        # Neither pass runs through a link at the root (F-S03-1): the operator fixes the setting.
        return CleanupReport(0, ("documents root is a link; no file was touched",))

    if not root.is_dir():
        return CleanupReport(0, ("documents root is missing; no row was deleted",))

    # keys whose removal failed: reported once per run, not again by the orphan pass (GT-20)
    attempted: set[str] = set()
    reported_shards: set[str] = set()

    def drop(key: str) -> None:
        nonlocal removed
        try:
            if _remove_key(root, key):
                removed += 1
        except InvalidKey:
            attempted.add(key)
            problems.append("a stored key is not a storage key; no file was touched")
        except UnsafeLocation:
            attempted.add(key)
            reported_shards.add(key[:2])
            problems.append(f"directory {key[:2]} is a link or not a directory; file left alone")
        except NotPlainFile:
            attempted.add(key)
            problems.append(
                f"a file in directory {key[:2]} has another name or is not a file; left alone"
            )
        except OSError as error:
            attempted.add(key)
            problems.append(f"file in directory {key[:2]} not removed ({type(error).__name__})")

    expired = list(
        Attachment.objects.filter(status="staged", expires_at__lte=at).values_list(
            "pk", "storage_key"
        )
    )
    for pk, key in expired:
        with transaction.atomic():
            # Delete the row only if it is still staged (an attach in flight wins).
            deleted, _ = Attachment.objects.filter(pk=pk, status="staged").delete()
        if deleted:
            # A file that could not be removed is now an orphan: the orphan pass of the next
            # run retries it (it has no row and is older than the staging period).
            drop(key)
    for path in _orphan_candidates(
        root, (at - STAGING_LIFETIME).timestamp(), problems, reported_shards
    ):
        if (
            path.name not in attempted
            and not Attachment.objects.filter(storage_key=path.name).exists()
        ):
            drop(path.name)
    return CleanupReport(removed, tuple(problems))


def cleanup_expired(at: datetime) -> int:
    """How many files :func:`cleanup_report` removed (the problems it skipped are not returned)."""
    return cleanup_report(at).removed
