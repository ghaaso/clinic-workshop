"""Create one real staged attachment (a row and its file) so a backup and restore have a document with a database row.

    clinic-python /opt/clinic-rig/deploy/vm/files/make_attachment.py

Goes through the application's own `documents.services.stage_upload` as the synthetic account syn-clerk-1, with a
tiny synthetic PDF. Idempotent by source name. Staged rows expire after 24 hours and the cleanup then removes them,
which is why the drill attaches nothing: the restore check only needs a row with its file.
"""

from __future__ import annotations

import io

import django

django.setup()

from clinic.documents import services  # noqa: E402
from clinic.documents.models import Attachment  # noqa: E402
from clinic.identity.models import User  # noqa: E402
from clinic.shared import clock  # noqa: E402

NAME = "SYN-RESTORE-CHECK.pdf"
if Attachment.objects.filter(source_name=NAME).exists():
    print("attachment exists")
else:
    user = User.objects.get(username="syn-clerk-1")
    row = services.stage_upload(
        io.BytesIO(b"%PDF-1.7\n% SYN restore check\n"),
        source_name=NAME,
        purpose="supplier_invoice",
        uploaded_by=user,
        at=clock.now(),
    )
    print(f"attachment created: {row.storage_key[:8]}...")
