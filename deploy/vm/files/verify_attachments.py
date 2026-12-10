"""Check every attachment row against its stored file (run on the VM through clinic-python).

    clinic-python /opt/clinic-rig/deploy/vm/files/verify_attachments.py

For each row of the documents table the file under the documents root must exist and its SHA-256 must equal the
row's (the application's own `documents.services.read` does exactly that). Prints a count and one line per
problem (the storage key only, never a path or content); exits 1 if any row has no matching file. Used by the
restore script before the application starts (GS-25). Read-only, runtime database role.
"""

from __future__ import annotations

import sys

import django

django.setup()

from clinic.documents import services  # noqa: E402
from clinic.documents.models import Attachment  # noqa: E402
from clinic.shared.errors import ClinicError  # noqa: E402

bad = 0
rows = list(Attachment.objects.all().order_by("uploaded_at"))
for row in rows:
    try:
        services.read(row)
    except ClinicError:
        bad += 1
        print(
            f"attachment {row.storage_key} ({row.status}): file missing, unreadable or its hash differs"
        )
print(f"attachments checked: {len(rows)}; problems: {bad}")
sys.exit(1 if bad else 0)
