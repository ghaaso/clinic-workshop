"""The catalogue source-mapping template and its row checks (S01 deliverable; S10 imports).

A person maps the clinic's own medicine list (Q-01) to catalogue items on a sheet with these
columns. ``check_rows`` applies the same rules the Item form applies, without writing anything,
so a mapping can be reviewed before any receipt or import uses it. It never merges: a row that
looks like an existing item is flagged and needs a written decision (``same_as`` or ``new``).
Nothing here reads real clinic data; the committed example rows are synthetic.
"""

from __future__ import annotations

import csv
import io
from dataclasses import dataclass, field
from fractions import Fraction
from typing import Final

from clinic.catalogue.models import Item
from clinic.catalogue.services import (
    parse_ratio,
    require_valid_quantum,
    require_valid_ratio,
    require_valid_unit,
)
from clinic.shared.errors import ClinicError, ErrorCode
from clinic.shared.text import bounded_key, normalize_text

COLUMNS: Final = (
    "source_row",  # row number or id in the clinic's own list
    "source_name",  # exactly as the clinic wrote it
    "source_strength",  # as written; text only
    "source_form",  # as written
    "source_unit_text",  # the unit as the clinic writes it (strip, box, bottle...)
    "proposed_sku",  # the clinic's item code
    "proposed_display_name",
    "proposed_strength_text",
    "proposed_dosage_form",
    "base_unit",  # tablet, vial, ml...
    "quantum",  # smallest step, 1 for whole units
    "pack_label",  # optional
    "units_per_pack",  # 10, 2.5 or 1/4
    "expiry_format_seen",  # day, month, mixed or none: what the packs print
    "category",  # optional, free text
    "decision",  # new, same_as or skip
    "same_as_sku",  # required when decision is same_as
    "reviewer",  # the person who decided
    "notes",
)

DECISIONS: Final = frozenset({"new", "same_as", "skip"})
EXPIRY_FORMATS: Final = frozenset({"day", "month", "mixed", "none", ""})


def template_csv() -> str:
    """The empty template: a header row only."""
    out = io.StringIO()
    csv.writer(out, lineterminator="\n").writerow(COLUMNS)
    return out.getvalue()


@dataclass(slots=True)
class RowReport:
    source_row: str
    problems: list[str] = field(default_factory=list)
    flags: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.problems


def check_rows(text: str) -> list[RowReport]:
    """Validate a filled-in mapping sheet (CSV text). Nothing is written or merged."""
    reader = csv.DictReader(io.StringIO(text))
    missing = [column for column in COLUMNS if column not in (reader.fieldnames or [])]
    if missing:
        return [RowReport("(header)", [f"missing columns: {', '.join(missing)}"])]
    reports: list[RowReport] = []
    seen_identity: dict[tuple[str, str, str], str] = {}
    seen_sku: dict[str, str] = {}
    for raw in reader:
        row = {column: (raw.get(column) or "") for column in COLUMNS}
        report = RowReport(row["source_row"] or "(blank)")
        reports.append(report)
        decision = row["decision"].strip()
        if decision not in DECISIONS:
            report.problems.append("decision must be new, same_as or skip")
            continue
        if decision == "skip":
            continue
        if decision == "same_as":
            target = row["same_as_sku"].strip()
            if (
                normalize_text(target) not in seen_sku
                and not Item.objects.filter(sku_key=normalize_text(target)).exists()
            ):
                report.problems.append("same_as_sku names no existing item")
            if not row["reviewer"].strip():
                report.problems.append("a same_as decision needs the reviewer's name")
            continue
        _check_new(row, report, seen_identity, seen_sku)
    return reports


def _check_new(
    row: dict[str, str],
    report: RowReport,
    seen_identity: dict[tuple[str, str, str], str],
    seen_sku: dict[str, str],
) -> None:
    sku = row["proposed_sku"].strip()
    name = row["proposed_display_name"].strip()
    if not sku or not name:
        report.problems.append("a new item needs a code and a name")
        return
    if row["expiry_format_seen"].strip() not in EXPIRY_FORMATS:
        report.problems.append("expiry_format_seen must be day, month, mixed or none")
    try:
        unit = require_valid_unit(row["base_unit"])
        step = require_valid_quantum(row["quantum"] or "1")
        label = " ".join(row["pack_label"].split())
        size = row["units_per_pack"].strip()
        if label:
            if len(label) > 32 or normalize_text(label) == normalize_text(unit):
                raise ClinicError(
                    ErrorCode.INVALID_VALUE,
                    "the pack name is over 32 characters or equals the stock unit",
                )
            ratio: Fraction = parse_ratio(size)
            require_valid_ratio(ratio, step, unit)
        elif size:
            raise ClinicError(
                ErrorCode.INVALID_VALUE, "a pack size needs a pack name (or leave both empty)"
            )
        for text, limit, what in (
            (sku, 64, "item code"),
            (name, 160, "medicine name"),
            (row["proposed_strength_text"], 80, "strength"),
            (row["proposed_dosage_form"], 60, "form"),
        ):
            bounded_key(text, limit, what)
    except ClinicError as error:
        report.problems.append(error.message)
    identity = (
        normalize_text(name),
        normalize_text(row["proposed_strength_text"]),
        normalize_text(row["proposed_dosage_form"]),
    )
    if Item.objects.filter(sku_key=normalize_text(sku)).exists() or normalize_text(sku) in seen_sku:
        report.problems.append("this item code is already used")
    if (
        Item.objects.filter(
            name_key=identity[0], strength_key=identity[1], form_key=identity[2]
        ).exists()
        or identity in seen_identity
    ):
        report.problems.append("same name, strength and form as another item: decide same_as")
    elif Item.objects.filter(name_key=identity[0]).exists() or any(
        key[0] == identity[0] for key in seen_identity
    ):
        report.flags.append("another item has this name with a different strength or form")
    if report.ok:  # a refused row is never a valid target for a later same_as
        seen_identity.setdefault(identity, report.source_row)
        seen_sku.setdefault(normalize_text(sku), report.source_row)
