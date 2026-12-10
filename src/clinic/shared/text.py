"""Text identifiers: keep the entered display value, compare on a normalized key.

Data model, "Text identifiers": the key is NFKC, case-folded, trimmed and with runs of white
space collapsed. Punctuation and leading zeros are never removed, so "500 mg" and "500mg" stay
different identities and an item code "007" never collides with "7". Nothing here merges
near-matches; deciding two entries are the same product is a person's job.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Final

from clinic.shared.errors import ClinicError, ErrorCode

_SPACES: Final = re.compile(r"\s+")


def normalize_text(text: str) -> str:
    """Comparison key. Invisible format characters (zero-width space, joiners, direction marks)
    are dropped so a pasted name with one is the same name; visible punctuation is kept."""
    visible = "".join(ch for ch in text if unicodedata.category(ch) != "Cf")
    return _SPACES.sub(" ", unicodedata.normalize("NFKC", visible).strip()).casefold()


def bounded_key(text: str, limit: int, what: str) -> str:
    """The comparison key, refused (not truncated) if it would not fit its column: NFKC can
    expand some characters many times over."""
    key = normalize_text(text)
    if len(key) > limit:
        raise ClinicError(
            ErrorCode.INVALID_VALUE,
            f"The {what} is too long once normalized (at most {limit} characters).",
        )
    return key
