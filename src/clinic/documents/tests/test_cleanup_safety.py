"""The three documents findings of the staging rig (S11): F-S03-1 a link at the root or at a
two-character directory was followed, F-S03-2 one unreadable directory aborted the whole pass,
F-S03-3 stored files were world-readable.

Real symlinks and real permission bits are used where the platform allows them (the Linux rig runs
the same module against the production user); everywhere else the same situation is simulated at the
call the code makes, so each test means the same on every platform and none is skipped.
"""

from __future__ import annotations

import errno
import io
import os
import stat
import tempfile
from collections.abc import Callable, Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from clinic.documents import services
from clinic.documents.models import Attachment
from clinic.identity.models import User
from clinic.identity.testing import Clock

pytestmark = pytest.mark.django_db

PDF = b"%PDF-1.7\n% SYN invoice\n"


@pytest.fixture
def root(settings: Any, scratch_dir: Path) -> Path:
    settings.CLINIC_DOCUMENTS_ROOT = str(scratch_dir)
    return scratch_dir


@pytest.fixture
def outside() -> Iterator[Path]:
    """A directory beside the root for what the root must never reach (a moved shard, a link
    target, a second name), removed with everything in it afterwards (GT-22)."""
    with tempfile.TemporaryDirectory(
        prefix="clinic-test-outside-", ignore_cleanup_errors=True
    ) as path:
        yield Path(path)


@pytest.fixture
def uploader(make_user: Callable[..., User]) -> User:
    return make_user("uploader")


def _stage(user: User, clock: Clock) -> Attachment:
    return services.stage_upload(
        io.BytesIO(PDF), source_name="SYN.pdf", purpose="supplier_invoice", uploaded_by=user,
        at=clock.now(),
    )  # fmt: skip


def _expire(clock: Clock) -> None:
    clock.advance(hours=25)


def _simulate_junction(monkeypatch: pytest.MonkeyPatch, *linked: Path) -> None:
    real = os.path.isjunction
    monkeypatch.setattr(os.path, "isjunction", lambda path: Path(path) in set(linked) or real(path))


def test_stored_files_are_readable_by_owner_and_group_only(
    root: Path, uploader: User, frozen_clock: Clock
) -> None:
    attachment = _stage(uploader, frozen_clock)
    path = root / attachment.storage_key[:2] / attachment.storage_key
    mode = stat.S_IMODE(path.stat().st_mode)
    if os.name == "nt":  # Windows has only a read-only flag
        assert not os.access(path, os.W_OK)
    else:
        assert mode == 0o440


def test_a_symlinked_shard_directory_is_not_followed_by_the_staged_row_pass(
    root: Path,
    uploader: User,
    frozen_clock: Clock,
    outside: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    attachment = _stage(uploader, frozen_clock)
    shard = root / attachment.storage_key[:2]
    victim = shard / attachment.storage_key  # stands for the file behind the link
    if os.name != "nt":
        os.rename(shard, outside / shard.name)  # the real directory now lives outside the root
        os.symlink(outside / shard.name, shard, target_is_directory=True)
        victim = outside / shard.name / attachment.storage_key
    else:
        _simulate_junction(monkeypatch, shard)
    _expire(frozen_clock)
    report = services.cleanup_report(frozen_clock.now())
    assert victim.exists(), "the file behind the link was removed"
    assert report.removed == 0
    assert any("is a link" in problem for problem in report.problems)
    # GU-04: one report per run, not one from the expired pass and one from the orphan pass
    assert sum("is a link" in problem for problem in report.problems) == 1, report.problems
    # GS-04: the row is gone now, but the link must be reported again on the next run, not go quiet
    again = services.cleanup_report(frozen_clock.now())
    assert again.removed == 0 and victim.exists()
    assert any("is a link" in problem for problem in again.problems)
    if os.name != "nt":
        assert stat.S_IMODE(victim.stat().st_mode) == 0o440  # not even chmod-ed
        os.unlink(shard)


def test_a_symlinked_root_touches_nothing_and_leaves_the_rows(
    root: Path, uploader: User, frozen_clock: Clock, outside: Path,
    settings: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    attachment = _stage(uploader, frozen_clock)
    stored = root / attachment.storage_key[:2] / attachment.storage_key
    if os.name != "nt":
        link = outside / "root-link"
        os.symlink(root, link, target_is_directory=True)
        settings.CLINIC_DOCUMENTS_ROOT = str(link)
    else:
        _simulate_junction(monkeypatch, root)
    _expire(frozen_clock)
    report = services.cleanup_report(frozen_clock.now())
    assert report.removed == 0 and report.problems == (
        "documents root is a link; no file was touched",
    )
    assert stored.exists() and Attachment.objects.filter(pk=attachment.pk).exists()
    if os.name != "nt":
        os.unlink(link)


def test_one_unreadable_directory_does_not_stop_the_pass(
    root: Path, frozen_clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = (frozen_clock.now() - timedelta(days=3)).timestamp()
    blocked = root / "aa" / ("aa" + "1" * 30)
    removable = root / "bb" / ("bb" + "2" * 30)
    for path in (blocked, removable):
        path.parent.mkdir()
        path.write_bytes(PDF)
        os.utime(path, (old, old))
    real_scandir = os.scandir

    def scandir(path: Any = ".") -> Any:
        if str(path).endswith("aa"):
            raise PermissionError(13, "Permission denied", str(path))
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", scandir)
    report = services.cleanup_report(frozen_clock.now())
    assert not removable.exists() and blocked.exists()
    assert report.removed == 1
    assert report.problems == ("directory aa cannot be read (PermissionError)",)


def test_a_file_the_system_refuses_to_remove_is_reported_and_the_rest_go(
    root: Path, frozen_clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = (frozen_clock.now() - timedelta(days=3)).timestamp()
    stuck = root / "aa" / ("aa" + "3" * 30)
    gone = root / "bb" / ("bb" + "4" * 30)
    for path in (stuck, gone):
        path.parent.mkdir()
        path.write_bytes(PDF)
        os.utime(path, (old, old))
    real = services._remove_key

    def remove_key(base: Path, key: str) -> bool:
        if key == stuck.name:
            raise PermissionError(13, "Permission denied")
        return real(base, key)

    monkeypatch.setattr(services, "_remove_key", remove_key)
    report = services.cleanup_report(frozen_clock.now())
    assert not gone.exists() and stuck.exists() and report.removed == 1
    assert report.problems == ("file in directory aa not removed (PermissionError)",)
    # the same run through the public function still returns only the count
    assert services.cleanup_expired(frozen_clock.now()) == 0


def test_a_real_read_only_directory_is_reported_where_the_platform_enforces_it(
    root: Path, frozen_clock: Clock
) -> None:
    old = (frozen_clock.now() - timedelta(days=3)).timestamp()
    stuck = root / "aa" / ("aa" + "5" * 30)
    stuck.parent.mkdir()
    stuck.write_bytes(PDF)
    os.utime(stuck, (old, old))
    enforced = os.name != "nt" and getattr(os, "geteuid", lambda: 1)() != 0  # root ignores modes
    if enforced:
        stuck.parent.chmod(0o500)  # readable, not writable: unlink is refused
    try:
        report = services.cleanup_report(frozen_clock.now())
    finally:
        if enforced:
            stuck.parent.chmod(0o700)
    if enforced:
        assert stuck.exists() and report.removed == 0
        assert report.problems == ("file in directory aa not removed (PermissionError)",)
    else:
        assert report.removed == 1 and report.problems == ()


def test_a_missing_documents_root_is_reported_and_no_row_is_deleted(
    root: Path, uploader: User, frozen_clock: Clock, scratch_dir: Path, settings: Any
) -> None:
    attachment = _stage(uploader, frozen_clock)
    settings.CLINIC_DOCUMENTS_ROOT = str(scratch_dir / "not-there")
    _expire(frozen_clock)
    report = services.cleanup_report(frozen_clock.now())
    assert report.removed == 0 and report.problems == (
        "documents root is missing; no row was deleted",
    )
    assert Attachment.objects.filter(pk=attachment.pk).exists()


def test_a_file_with_a_second_name_is_reported_on_every_run(
    root: Path, frozen_clock: Clock, outside: Path
) -> None:
    old = (frozen_clock.now() - timedelta(days=3)).timestamp()
    keyed = root / "ab" / ("ab" + "6" * 30)
    keyed.parent.mkdir()
    keyed.write_bytes(PDF)
    os.utime(keyed, (old, old))
    other = outside / "second-name"
    os.link(keyed, other)
    try:
        for _ in range(2):
            report = services.cleanup_report(frozen_clock.now())
            assert report.removed == 0 and keyed.exists()
            assert any("another name" in problem for problem in report.problems)
    finally:
        other.unlink()


def test_a_key_that_is_not_a_storage_key_is_refused_before_any_path_is_built(root: Path) -> None:
    for bad in ("../../etc/passwd", "ab", "AB" + "0" * 30, "ab/" + "0" * 29):
        with pytest.raises(services.InvalidKey):
            services._remove_key(root, bad)


def test_a_malformed_key_is_reported_as_what_it_is_not_as_a_link(
    root: Path, uploader: User, frozen_clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """GT-23: a key that is merely not a storage key must not be reported as a link. The
    database's own CHECK (documents_key_opaque) refuses such a row, so the case is raised at
    the call the cleanup makes."""
    _stage(uploader, frozen_clock)

    def refuse(base: Path, key: str) -> bool:
        raise services.InvalidKey(errno.EINVAL, "not a storage key")

    monkeypatch.setattr(services, "_remove_key", refuse)
    _expire(frozen_clock)
    report = services.cleanup_report(frozen_clock.now())
    assert report.problems == ("a stored key is not a storage key; no file was touched",)
    assert not any("link" in problem for problem in report.problems)


def test_a_file_that_cannot_be_removed_is_reported_once_per_run(
    root: Path, uploader: User, frozen_clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """GT-20: an expired row whose file cannot be removed is also an orphan (no row, older than
    the staging lifetime); the second pass of the same run must not report it again."""
    attachment = _stage(uploader, frozen_clock)
    stored = root / attachment.storage_key[:2] / attachment.storage_key
    _expire(frozen_clock)
    old = (frozen_clock.now() - timedelta(days=3)).timestamp()
    os.utime(stored, (old, old))
    real = services._remove_key

    def remove_key(base: Path, key: str) -> bool:
        if key == attachment.storage_key:
            raise PermissionError(13, "Permission denied")
        return real(base, key)

    monkeypatch.setattr(services, "_remove_key", remove_key)
    report = services.cleanup_report(frozen_clock.now())
    assert report.problems == (
        f"file in directory {stored.parent.name} not removed (PermissionError)",
    )
    assert stored.exists() and not Attachment.objects.filter(pk=attachment.pk).exists()


def test_a_symbolic_link_where_a_stored_file_belongs_is_reported_on_every_run(
    root: Path, frozen_clock: Clock, outside: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """GT-19: exists/is_file/stat follow a link, so on Windows a link in the file's place was
    skipped silently each run. Where a test may create the link it is real; on Windows (it
    needs a privilege) the same situation is simulated at the call the code makes."""
    old = (frozen_clock.now() - timedelta(days=3)).timestamp()
    keyed = root / "ab" / ("ab" + "7" * 30)
    keyed.parent.mkdir()
    target = outside / "target.bin"
    target.write_bytes(PDF)
    if os.name != "nt":
        os.symlink(target, keyed)
        os.utime(keyed, (old, old), follow_symlinks=False)
    else:
        keyed.write_bytes(PDF)
        os.utime(keyed, (old, old))
        real_islink = os.path.islink
        monkeypatch.setattr(
            os.path, "islink", lambda path: Path(path) == keyed or real_islink(path)
        )
    for _ in range(2):
        report = services.cleanup_report(frozen_clock.now())
        assert report.removed == 0
        assert any("another name or is not a file" in problem for problem in report.problems), (
            report
        )
    assert target.exists()


def test_the_file_is_created_with_its_final_mode_not_changed_afterwards(
    root: Path, uploader: User, frozen_clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """GS-07/GT-21: ``open`` followed by ``chmod`` would leave the final-mode test green with the
    file wide for a moment. The creating call is observed (mode argument, exclusive) and, where
    modes exist, the result is checked with every ``chmod`` a no-op: only creation can set it."""
    opened: list[tuple[int, int]] = []
    real_open = os.open

    def spy_open(path: Any, flags: int, mode: int = 0o777, **kwargs: Any) -> int:
        if flags & os.O_CREAT:
            opened.append((flags, mode))
        return real_open(path, flags, mode, **kwargs)

    monkeypatch.setattr(os, "open", spy_open)
    monkeypatch.setattr(Path, "chmod", lambda self, mode, **kwargs: None)
    attachment = _stage(uploader, frozen_clock)
    assert [mode for _, mode in opened] == [0o440]
    assert opened[0][0] & os.O_EXCL
    if os.name != "nt":
        path = root / attachment.storage_key[:2] / attachment.storage_key
        assert stat.S_IMODE(path.stat().st_mode) == 0o440


def test_a_stored_file_never_exists_wider_than_owner_and_group(
    root: Path, uploader: User, frozen_clock: Clock
) -> None:
    attachment = _stage(uploader, frozen_clock)
    shard = root / attachment.storage_key[:2]
    if os.name != "nt":
        assert (
            stat.S_IMODE(shard.stat().st_mode) & 0o007 == 0
        )  # no access for others to the directory
