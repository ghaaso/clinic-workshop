"""Attachments and external bill references (S03, S04).

S03 adds ``Attachment``: a staged upload validated by content, attached once by the record
that owns it, immutable on local file storage, with cleanup of expired unattached uploads only
(``clinic.documents.services``).
"""
