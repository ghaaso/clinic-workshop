"""Drill (f), check 2 helper: what mode and owner does the APPLICATION give the files it creates in the
real, provisioned documents root?

Run on the VM through the wrapper (user clinic, production settings):

    clinic-python /opt/clinic-rig/deploy/drills/f_posix/perm_probe.py

It stores one synthetic PDF through ``clinic.documents.services.stage_upload`` (the real code path) in
the real documents root inside a database transaction that is rolled back, so no row survives. The FILE
(and a shard directory, if the upload had to create one) is deliberately LEFT IN PLACE so the host
script can test, from other users, whether they can read it; the host removes both afterwards with the
PROBE_* lines this script prints. It also creates a plain file and a plain directory with the process's
default modes to show what the umask alone does, and removes those itself.
"""

from __future__ import annotations

import io
import os
import pwd
import sys
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _drill as d

d.bootstrap_django()

from django.conf import settings  # noqa: E402
from django.db import transaction  # noqa: E402

from clinic.documents import services  # noqa: E402
from clinic.identity.models import User  # noqa: E402


class _Rollback(Exception):
    pass


def main() -> None:
    root = Path(settings.CLINIC_DOCUMENTS_ROOT)
    umask = os.umask(0)
    os.umask(umask)
    d.say(
        f"process: user={pwd.getpwuid(os.geteuid()).pw_name} euid={os.geteuid()} egid={os.getegid()} umask={umask:04o}"
    )
    d.say(f"documents root: {d.describe(root)}")

    # What the umask alone does (the same open/mkdir calls the service makes, with default modes).
    plain_file = root / f".drill-f-umask-file-{os.getpid()}"
    plain_dir = root / f".drill-f-umask-dir-{os.getpid()}"
    try:
        fd = os.open(plain_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
        os.close(fd)
        os.mkdir(plain_dir)  # default mode 0o777 before the umask
        d.say("plain file  (open 0666 & ~umask): " + d.describe(plain_file))
        d.say("plain dir   (mkdir 0777 & ~umask): " + d.describe(plain_dir))
    finally:
        for path in (plain_file,):
            if path.exists():
                path.unlink()
        if plain_dir.exists():
            plain_dir.rmdir()

    now = datetime.now(UTC)
    staged_path: Path | None = None
    shard_created = False
    try:
        with transaction.atomic():
            user = User.objects.create_user("syn-drill-f-perm", "SYN Drill F Perm")
            # Predict the shard: the service picks a random key, so look before and after.
            before = {p.name for p in root.iterdir()}
            att = services.stage_upload(
                io.BytesIO(b"%PDF-1.7\n% SYN drill f permission probe\n"),
                source_name="SYN-DRILL-F-perm.pdf",
                purpose="supplier_invoice",
                uploaded_by=user,
                at=now,
            )
            staged_path = root / att.storage_key[:2] / att.storage_key
            shard_created = att.storage_key[:2] not in before
            raise _Rollback
    except _Rollback:
        pass
    assert staged_path is not None
    d.say("app-created shard directory: " + d.describe(staged_path.parent))
    d.say("app-created file:            " + d.describe(staged_path))
    mode = staged_path.stat().st_mode & 0o777
    d.say(
        f"file mode 0{mode:o}: group-readable={bool(mode & 0o040)} world-readable={bool(mode & 0o004)} "
        f"world-writable={bool(mode & 0o002)}  (services.stage_upload chmods the file 0o444 after writing, so the "
        "umask does not decide the file mode)"
    )
    dmode = staged_path.parent.stat().st_mode & 0o777
    d.say(
        f"shard dir mode 0{dmode:o} (mkdir(parents=True) with no mode: decided by the umask {umask:04o})"
    )
    d.say(f"PROBE_FILE={staged_path}")
    d.say(f"PROBE_SHARD={staged_path.parent}")
    d.say(f"PROBE_SHARD_CREATED={1 if shard_created else 0}")
    d.say(f"PROBE_FILE_MODE={mode:04o}")
    d.say(f"PROBE_SHARD_MODE={dmode:04o}")
    d.finish(0)


if __name__ == "__main__":
    main()
