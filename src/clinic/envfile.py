"""Load a local ``.env`` file for development and tests. Production settings never call this.

Format (a subset of what Docker Compose reads, so both read the same values):

- ``KEY=value``; blank lines and lines starting with ``#`` are ignored;
- an unquoted value ends at a space followed by ``#`` (an inline comment), and its
  surrounding whitespace is removed; a ``#`` inside a value, as in ``a#b``, is kept;
- a value wrapped in matching single or double quotes is taken literally between them; only
  whitespace or an inline comment may follow the closing quote;
- Docker Compose interpolates ``$`` in unquoted and double-quoted values and expands escapes
  such as ``\\n`` in double-quoted ones, which this reader does not. Rather than let Django and
  the database container read one password differently (G00-13), a ``$`` in an unquoted or
  double-quoted value, or a backslash in a double-quoted one, is refused: put such a value in
  single quotes, which both readers take literally;
- anything else (no ``=``, an invalid key, an unterminated quote) raises EnvFileError
  naming the line.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Final

_KEY: Final = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
# Docker Compose starts a comment only at a space before "#" (checked with `docker compose
# config`, 3 Nov 2026: a tab before "#" stays in the value), so this does too (G01-13).
_INLINE_COMMENT: Final = re.compile(r" +#")
_COMPOSE_DIFFERS: Final = (
    ".env line {number}: Docker Compose would interpolate '$' or expand a backslash escape here; "
    "put the value in single quotes so both readers take it literally"
)


class EnvFileError(ValueError):
    pass


def parse_line(line: str, *, number: int = 0) -> tuple[str, str] | None:
    """Return ``(key, value)`` for one line, ``None`` for blank or comment lines."""
    text = line.strip()
    if not text or text.startswith("#"):
        return None
    key, separator, rest = text.partition("=")
    key = key.strip()
    if not separator or not _KEY.fullmatch(key):
        raise EnvFileError(f".env line {number}: expected KEY=value")
    rest = rest.strip()
    if rest[:1] in {'"', "'"}:
        quote = rest[0]
        end = rest.find(quote, 1)
        if end == -1:
            raise EnvFileError(f".env line {number}: unterminated {quote} quote")
        trailing = rest[end + 1 :]
        if trailing.strip() and not trailing.lstrip().startswith("#"):
            raise EnvFileError(f".env line {number}: unexpected text after the closing quote")
        if trailing and not trailing[0].isspace() and trailing.strip():
            raise EnvFileError(f".env line {number}: a comment must follow whitespace")
        value = rest[1:end]
        if quote == '"' and ("$" in value or "\\" in value):
            raise EnvFileError(_COMPOSE_DIFFERS.format(number=number))
        return key, value
    comment = _INLINE_COMMENT.search(rest)
    value = (rest[: comment.start()] if comment else rest).strip()
    if "$" in value:
        raise EnvFileError(_COMPOSE_DIFFERS.format(number=number))
    return key, value


def load_env_file(path: Path) -> None:
    """Set variables from ``path`` without overriding variables already set."""
    if not path.is_file():
        return
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        parsed = parse_line(line, number=number)
        if parsed is not None:
            os.environ.setdefault(*parsed)
