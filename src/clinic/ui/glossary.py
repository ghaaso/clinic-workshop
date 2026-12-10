"""Reader for the UI state glossary table (docs/technical-plan/ui-state-glossary.md).

Tests only: the running application never reads the documentation. The T23 layout audit and the
forest and screen-registry tests parse the glossary here so that code and plan are compared
against the document as written, not against a copy.
"""

from __future__ import annotations

import itertools
import re
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Final

GLOSSARY_PATH: Final = (
    Path(__file__).resolve().parents[3] / "docs" / "technical-plan" / "ui-state-glossary.md"
)
SLOTS: Final = ("R1", "R2", "R3", "R4")
_ROW: Final = re.compile(r"^\| (UI-\d{2}) \|")
_CAPABILITY: Final = re.compile(r"\b[a-z]+(?:/[a-z]+)*(?:\.[a-z]+(?:/[a-z]+)*)+\b")


@dataclass(frozen=True, slots=True)
class GlossaryRow:
    id: str
    name: str
    parent: str
    slice: str
    capability: str
    cells: tuple[str, str, str, str]  # R1 to R4 as written; "—" marks an unused slot

    @property
    def regions(self) -> tuple[str, ...]:
        """The slots the row declares (those that are not "—")."""
        return tuple(f"R{number}" for number, cell in enumerate(self.cells, 1) if cell != "—")

    @property
    def capability_names(self) -> frozenset[str]:
        """Capability names the capability cell writes, with ``a.b/c`` expanded to a.b and a.c."""
        names: set[str] = set()
        for token in _CAPABILITY.findall(self.capability):
            names.update(
                ".".join(parts)
                for parts in itertools.product(*(part.split("/") for part in token.split(".")))
            )
        return frozenset(names)

    @property
    def field_segments(self) -> tuple[str, ...]:
        """R2 split at top-level commas, semicolons and slashes: an estimate of the fields."""
        return split_top_level(self.cells[1])


def split_top_level(text: str, separators: str = ",;/") -> tuple[str, ...]:
    """Split on the separators (default commas, semicolons and slashes) outside parentheses."""
    parts: list[str] = []
    depth = 0
    current: list[str] = []
    for character in text:
        if character == "(":
            depth += 1
        elif character == ")":
            depth = max(0, depth - 1)
        if character in separators and depth == 0:
            parts.append("".join(current).strip())
            current = []
        else:
            current.append(character)
    parts.append("".join(current).strip())
    return tuple(part for part in parts if part)


@cache
def load_glossary(path: Path = GLOSSARY_PATH) -> tuple[GlossaryRow, ...]:
    rows: list[GlossaryRow] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not _ROW.match(line):
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) != 9:
            raise ValueError(f"Glossary row {cells[0]} has {len(cells)} cells, expected 9.")
        rows.append(
            GlossaryRow(
                id=cells[0],
                name=cells[1],
                parent=cells[2],
                slice=cells[3],
                capability=cells[4],
                cells=(cells[5], cells[6], cells[7], cells[8]),
            )
        )
    return tuple(rows)


MAX_REGIONS = 4
MAX_FIELDS_PER_STEP = 4


def layout_problems(row: GlossaryRow) -> list[str]:
    """What breaks the screen budget (A16, T23) in one glossary row, as readable sentences.

    A row has four slots by construction, so the audit checks that it does not carry more, that
    each slot is filled or marked unused, and that a form step's R2 lists at most four fields
    (top-level commas and semicolons; an estimate, because the glossary writes fields as prose).
    """
    problems: list[str] = []
    if len(row.cells) != len(SLOTS):
        problems.append(f"{row.id} has {len(row.cells)} slots")
    if len(row.regions) > MAX_REGIONS:
        problems.append(f"{row.id} declares {len(row.regions)} regions")
    for slot, cell in zip(SLOTS, row.cells, strict=False):
        if not cell:
            problems.append(f"{row.id} {slot} is empty (use an em dash for an unused slot)")
    # R3 is one list or table: a semicolon between two lists in it is a second region in one cell
    # (gate finding U7). The other slots legitimately list several facts or links.
    if len(split_top_level(row.cells[2], ";")) > 1 and row.cells[2] != "—":
        problems.append(f"{row.id} R3 holds more than one list or table")
    if len(row.field_segments) > MAX_FIELDS_PER_STEP:
        problems.append(f"{row.id} lists {len(row.field_segments)} fields in one step")
    return problems
