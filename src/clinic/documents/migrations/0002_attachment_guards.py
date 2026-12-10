"""An attachment's content never changes, and only an unattached staged upload is removed.

Allowed changes: a staged row becomes attached (status and attached time, once). Everything
else (key, hash, type, size, name, uploader, times) is refused for every role, and so is
deleting an attached row. The runtime role keeps UPDATE (needed to lock the row) and DELETE
(the cleanup of expired staged uploads).
"""

from __future__ import annotations

from django.db import migrations

from clinic.operations.dbguards import SEARCH_PATH, sql

GUARD = f"""
CREATE FUNCTION clinic_attachment_guard() RETURNS trigger
LANGUAGE plpgsql {SEARCH_PATH} AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        IF OLD.status <> 'staged' THEN
            RAISE EXCEPTION 'clinic: an attached file is never removed'
                USING ERRCODE = 'restrict_violation';
        END IF;
        RETURN OLD;
    END IF;
    IF NEW.id <> OLD.id OR NEW.storage_key <> OLD.storage_key OR NEW.sha256 <> OLD.sha256
            OR NEW.media_type <> OLD.media_type OR NEW.size_bytes <> OLD.size_bytes
            OR NEW.source_name <> OLD.source_name OR NEW.purpose <> OLD.purpose
            OR NEW.uploaded_by_id <> OLD.uploaded_by_id OR NEW.uploaded_at <> OLD.uploaded_at
            OR NEW.expires_at <> OLD.expires_at
            OR NOT (OLD.status = 'staged' AND NEW.status = 'attached') THEN
        RAISE EXCEPTION 'clinic: an attachment''s content never changes'
            USING ERRCODE = 'restrict_violation';
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER clinic_documents_attachment_guard
    BEFORE UPDATE OR DELETE ON clinic_documents_attachment
    FOR EACH ROW EXECUTE FUNCTION clinic_attachment_guard();
"""

DROP = """
DROP TRIGGER clinic_documents_attachment_guard ON clinic_documents_attachment;
DROP FUNCTION clinic_attachment_guard();
"""


class Migration(migrations.Migration):
    dependencies = [
        ("clinic_documents", "0001_initial"),
        ("clinic_operations", "0005_review_guards"),
    ]
    operations = [sql(GUARD, DROP)]
