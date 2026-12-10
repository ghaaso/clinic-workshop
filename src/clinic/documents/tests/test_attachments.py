"""Attachments: staged upload validated by content, attached once, immutable, and cleanup of
expired unattached uploads only (S03). Every file here is synthetic bytes."""

from __future__ import annotations

import io
import os
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from django.core.exceptions import ImproperlyConfigured
from django.db import IntegrityError, transaction

from clinic.documents import services
from clinic.documents.models import Attachment
from clinic.identity.models import User
from clinic.identity.testing import Clock
from clinic.shared.errors import ClinicError, ErrorCode

pytestmark = pytest.mark.django_db

PDF = b"%PDF-1.7\n% SYN invoice\n"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32


@pytest.fixture
def root(settings: Any, scratch_dir: Path) -> Path:
    settings.CLINIC_DOCUMENTS_ROOT = str(scratch_dir)
    return scratch_dir


@pytest.fixture
def uploader(make_user: Callable[..., User]) -> User:
    return make_user("uploader")


def stage(user: User, clock: Clock, data: bytes = PDF, name: str = "SYN-INV-1.pdf") -> Attachment:
    return services.stage_upload(
        io.BytesIO(data),
        source_name=name,
        purpose="supplier_invoice",
        uploaded_by=user,
        at=clock.now(),
    )


def test_type_is_decided_by_content_and_size_is_bounded(
    root: Path, uploader: User, frozen_clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    staged = stage(uploader, frozen_clock, PNG, name="..\\..\\evil.pdf")
    assert staged.media_type == "image/png"  # the name said pdf; the bytes say png
    assert staged.source_name == "evil.pdf"  # no directory part is kept
    assert staged.status == "staged"
    assert staged.expires_at == frozen_clock.now() + services.STAGING_LIFETIME
    for data, message in [
        (b"MZ\x90\x00 SYN executable", "Attach a PDF, JPEG or PNG file."),
        (b"", "The file is empty."),
    ]:
        with pytest.raises(ClinicError) as refused:
            stage(uploader, frozen_clock, data, name="SYN.pdf")
        assert refused.value.code is ErrorCode.INVALID_VALUE
        assert refused.value.message == message
    monkeypatch.setattr(services, "MAX_BYTES", 16)
    with pytest.raises(ClinicError, match="larger than"):
        stage(uploader, frozen_clock, PDF + b"x" * 16)
    assert Attachment.objects.count() == 1
    assert len([p for p in root.rglob("*") if p.is_file()]) == 1


def test_attach_once_by_the_uploader_before_expiry_and_read_back_checked(
    root: Path, uploader: User, make_user: Callable[..., User], frozen_clock: Clock
) -> None:
    staged = stage(uploader, frozen_clock)
    other = make_user("other")
    with pytest.raises(ClinicError, match="not one of your uploads"), transaction.atomic():
        services.attach(staged.pk, by=other, at=frozen_clock.now(), purpose="supplier_invoice")
    with transaction.atomic():
        services.attach(staged.pk, by=uploader, at=frozen_clock.now(), purpose="supplier_invoice")
    with pytest.raises(ClinicError, match="already attached"), transaction.atomic():
        services.attach(staged.pk, by=uploader, at=frozen_clock.now(), purpose="supplier_invoice")
    staged.refresh_from_db()
    assert staged.status == "attached"
    assert services.read(staged).data == PDF

    late = stage(uploader, frozen_clock)
    frozen_clock.advance(hours=24)
    with pytest.raises(ClinicError, match="expired"), transaction.atomic():
        services.attach(late.pk, by=uploader, at=frozen_clock.now(), purpose="supplier_invoice")


def test_stored_bytes_that_no_longer_match_are_refused(
    root: Path, uploader: User, frozen_clock: Clock
) -> None:
    staged = stage(uploader, frozen_clock)
    path = root / staged.storage_key[:2] / staged.storage_key
    assert not os.access(path, os.W_OK)  # written once, then read-only
    path.chmod(0o644)
    path.write_bytes(PDF + b"tampered")
    with pytest.raises(ClinicError, match="does not match"):
        services.read(staged)
    path.unlink()  # G03-13: a missing file is a refusal, not a server error
    with pytest.raises(ClinicError, match="cannot be read"):
        services.read(staged)


def test_the_database_refuses_changing_content_or_removing_an_attached_file(
    root: Path, uploader: User, frozen_clock: Clock
) -> None:
    staged = stage(uploader, frozen_clock)
    with transaction.atomic():
        services.attach(staged.pk, by=uploader, at=frozen_clock.now(), purpose="supplier_invoice")
    for change in (
        lambda: Attachment.objects.filter(pk=staged.pk).update(sha256="0" * 64),
        lambda: Attachment.objects.filter(pk=staged.pk).update(status="staged"),
        lambda: Attachment.objects.filter(pk=staged.pk).delete(),
    ):
        with pytest.raises(IntegrityError, match="clinic:"), transaction.atomic():
            change()


def test_cleanup_removes_only_expired_unattached_uploads_and_orphan_files(
    root: Path, uploader: User, frozen_clock: Clock
) -> None:
    kept = stage(uploader, frozen_clock)
    with transaction.atomic():
        services.attach(kept.pk, by=uploader, at=frozen_clock.now(), purpose="supplier_invoice")
    expired = stage(uploader, frozen_clock)
    orphan = root / "ab" / ("ab" + "0" * 30)
    orphan.parent.mkdir(exist_ok=True)
    orphan.write_bytes(PDF)
    old = (frozen_clock.now() - timedelta(days=2)).timestamp()
    os.utime(orphan, (old, old))
    frozen_clock.advance(hours=1)
    fresh = stage(uploader, frozen_clock)

    assert services.cleanup_expired(frozen_clock.now()) == 1  # only the old orphan file so far
    frozen_clock.advance(hours=23, minutes=30)
    assert services.cleanup_expired(frozen_clock.now()) == 1  # the expired staged upload

    remaining = set(Attachment.objects.values_list("pk", flat=True))
    assert remaining == {kept.pk, fresh.pk}
    assert not (root / expired.storage_key[:2] / expired.storage_key).exists()
    assert services.read(Attachment.objects.get(pk=kept.pk)).data == PDF


def _plant_directory_link(link: Path, target: Path) -> bool:
    """Plant a real directory symlink where the OS allows it; say whether one was planted.

    Not on Windows: on the S03 machine symlinks and junctions are both refused (access denied,
    even outside the sandbox) after about 32 seconds, so there the test relies on the simulated
    junction alone (recorded in the S03 gate evidence).
    """
    if os.name == "nt":
        return False
    try:
        os.symlink(target, link, target_is_directory=True)
    except OSError:
        return False
    return True


def test_cleanup_touches_only_storage_keys_and_never_follows_links(
    settings: Any, frozen_clock: Clock, scratch_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """G03-03: stray files, misplaced keys and anything behind a link survive the orphan pass."""
    old = (frozen_clock.now() - timedelta(days=2)).timestamp()
    outside = scratch_dir / "outside"  # stands for a directory outside the root
    root = scratch_dir / "documents"
    root.mkdir()
    settings.CLINIC_DOCUMENTS_ROOT = str(root)
    simulated = root / "cd"  # a real directory the cleanup is told is a junction
    real_isjunction = os.path.isjunction
    monkeypatch.setattr(
        os.path, "isjunction", lambda path: Path(path) == simulated or real_isjunction(path)
    )
    survivors = [
        root / "src" / "conftest.py",
        root / "docs" / "README.md",
        root / "ab" / ("ef" + "2" * 30),  # a key in another key's directory
        root / "ab" / ("ab" + "Z" * 30),  # not a key
        simulated / ("cd" + "1" * 30),
        outside / ("ce" + "4" * 30),
    ]
    for path in survivors:
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(PDF)
        os.utime(path, (old, old))
    linked = _plant_directory_link(root / "ce", outside)
    orphan = root / "ab" / ("ab" + "3" * 30)
    orphan.write_bytes(PDF)
    os.utime(orphan, (old, old))
    try:
        assert services.cleanup_expired(frozen_clock.now()) == 1
        assert not orphan.exists()
        assert all(path.read_bytes() == PDF for path in survivors)
    finally:
        if linked:
            (root / "ce").unlink()


@pytest.mark.parametrize("configured", ["var/documents", "BASE", "PARENT", "SRC"])
def test_a_documents_root_that_is_relative_or_holds_the_code_is_refused(
    settings: Any, configured: str
) -> None:
    """G03-03/G03-04: no attachment work runs against a root that could reach application files."""
    base = Path(settings.BASE_DIR)
    settings.CLINIC_DOCUMENTS_ROOT = {
        "BASE": str(base), "PARENT": str(base.parent), "SRC": str(base / "src"),
    }.get(configured, configured)  # fmt: skip
    with pytest.raises(ImproperlyConfigured, match="CLINIC_DOCUMENTS_ROOT"):
        services.cleanup_expired(datetime(2026, 11, 3, tzinfo=UTC))


def test_cleanup_leaves_a_key_named_file_with_a_second_name_and_its_mode(
    root: Path, frozen_clock: Clock, scratch_dir: Path
) -> None:
    """Gate round 2 (X8): a hard link shares its inode, so neither name is touched."""
    old = (frozen_clock.now() - timedelta(days=2)).timestamp()
    keyed = root / "ab" / ("ab" + "5" * 30)
    keyed.parent.mkdir()
    keyed.write_bytes(PDF)
    keyed.chmod(0o444)
    os.utime(keyed, (old, old))
    other = scratch_dir / "other-name.pdf"
    os.link(keyed, other)
    try:
        assert services.cleanup_expired(frozen_clock.now()) == 0
        assert keyed.exists() and not os.access(other, os.W_OK)
    finally:
        for path in (other, keyed):
            path.chmod(0o644)
            path.unlink()
