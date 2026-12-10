"""The T23 layout audit over the glossary, and the glossary-against-registry comparison.

T23: every screen and form step in the UI state glossary has at most four major regions and at
most four fields per form step, without entering another node. This module parses the glossary
as written and fails on a screen that declares a fifth region or a fifth field, then compares
every registered screen with its glossary row. The render-time guard in
``ui_tags`` and the HTML audit in ``test_screens`` are the other two halves. Nothing here renders
at a real width or with a real person; see docs/application/ui-track.md.
"""

from __future__ import annotations

from dataclasses import replace

from clinic.ui.glossary import (
    GLOSSARY_PATH,
    SLOTS,
    GlossaryRow,
    layout_problems,
    load_glossary,
    split_top_level,
)
from clinic.ui.screens import ALL_SCREENS, BY_KEY


def test_the_glossary_has_the_columns_the_audit_reads() -> None:
    header = next(
        line for line in GLOSSARY_PATH.read_text(encoding="utf-8").splitlines()
        if line.startswith("| ID |")
    )  # fmt: skip
    cells = [cell.strip() for cell in header.strip().strip("|").split("|")]
    assert [cell.split()[0] for cell in cells[5:]] == list(SLOTS)
    assert len(load_glossary()) == 72


# Glossary rows whose R2 lists five fields when "batch/quantity" and "amount/source" are read as two
# each (the Opus review of the UI track found them). The prototypes fit four by moving one field out
# of the step (UI-13: the reviewer is stated as text; UI-52: the source is context in R1). Recorded
# as proposals 2 in docs/application/ui-track.md; a new over-budget row fails this test.
# Empty since the root reworded UI-13 and UI-52 to four fields at the UI track merge (3 November
# 2026); a new over-budget row fails this test until the glossary is fixed.
KNOWN_OVER_BUDGET: set[str] = set()


def test_no_glossary_screen_declares_a_fifth_region_or_a_fifth_field() -> None:
    problems = {row.id: layout_problems(row) for row in load_glossary() if layout_problems(row)}
    assert set(problems) == KNOWN_OVER_BUDGET, problems
    for found in problems.values():
        assert all("5 fields" in p for p in found), found


def test_the_audit_refuses_a_row_over_the_budget() -> None:
    row = load_glossary()[0]
    five_fields = replace(row, cells=(row.cells[0], "a, b, c, d, e", row.cells[2], row.cells[3]))
    assert any("5 fields" in p for p in layout_problems(five_fields))
    five_slots = GlossaryRow(
        row.id, row.name, row.parent, row.slice, row.capability,
        ("a", "b", "c", "d", "e"),  # type: ignore[arg-type]
    )  # fmt: skip
    assert any("5 slots" in p for p in layout_problems(five_slots))
    two_lists = replace(row, cells=(row.cells[0], row.cells[1], "Card A; Card B", row.cells[3]))
    assert any("more than one list" in p for p in layout_problems(two_lists))
    blank = replace(row, cells=("", "x", "y", "z"))
    assert any("R1 is empty" in p for p in layout_problems(blank))
    assert split_top_level("Disposition (not supplied, carry forward, cancel), supplier note") == (
        "Disposition (not supplied, carry forward, cancel)",
        "supplier note",
    )


def test_every_registered_screen_matches_its_glossary_row() -> None:
    rows = {row.id: row for row in load_glossary()}
    keys = [screen.key for screen in ALL_SCREENS]
    assert len(keys) == len(set(keys)), "registry keys are unique"
    assert set(BY_KEY) == set(keys)
    mismatched = {}
    for screen in ALL_SCREENS:
        assert len(screen.regions) <= 4 and len(set(screen.regions)) == len(screen.regions)
        if screen.glossary_id == "PROPOSED":
            continue
        row = rows[screen.glossary_id]
        planned = row.regions
        # R4 is drawn only when it has something to say; a built screen may omit it. Nothing else
        # may differ: a region the glossary leaves unused is a recorded proposal, not drift.
        if planned != screen.regions and tuple(s for s in planned if s != "R4") != screen.regions:
            mismatched[screen.key] = (planned, screen.regions)
    assert not mismatched, mismatched


def test_every_screen_of_the_slices_that_exist_is_registered_and_never_over_budget() -> None:
    """Moved from the prototype screens test when the prototypes were retired: every glossary row
    of the slices built so far has a registry entry, and no entry declares a fifth region."""
    registered = {screen.glossary_id for screen in ALL_SCREENS}
    for row in load_glossary():
        if row.slice.split()[0] in {"S01", "S02", "S03", "S04", "S05", "S06", "S07", "S08"}:
            assert row.id in registered, f"{row.id} {row.name} has no registry entry"
    for screen in ALL_SCREENS:
        assert len(screen.regions) <= 4
