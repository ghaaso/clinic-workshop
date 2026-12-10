"""The source-mapping template: header, synthetic example rows, and what the check refuses."""

from pathlib import Path

import pytest

from clinic.catalogue import mapping

pytestmark = pytest.mark.django_db

TEMPLATE = (
    Path(__file__).resolve().parents[4] / "docs/application/catalogue-source-mapping-template.csv"
)


def test_the_committed_template_header_matches_the_code() -> None:
    header = TEMPLATE.read_text(encoding="utf-8").splitlines()[0]
    assert header.split(",") == list(mapping.COLUMNS)
    assert mapping.template_csv().strip() == header


def test_the_synthetic_example_rows_check_as_documented() -> None:
    reports = mapping.check_rows(TEMPLATE.read_text(encoding="utf-8"))
    by_row = {report.source_row: report for report in reports}
    assert by_row["1"].ok and not by_row["1"].flags
    assert by_row["2"].ok and by_row["2"].flags  # same name, other strength: flagged, not merged
    assert by_row["3"].ok  # a same_as decision naming a row proposed above
    assert by_row["4"].ok
    assert not by_row["5"].ok and "smallest" in by_row["5"].problems[0]


def test_a_missing_column_is_reported_once_and_nothing_is_guessed() -> None:
    reports = mapping.check_rows("source_row,source_name\n1,SYN X\n")
    assert len(reports) == 1 and "missing columns" in reports[0].problems[0]


def test_same_identity_twice_needs_a_same_as_decision() -> None:
    header = ",".join(mapping.COLUMNS)
    row = "{n},SYN A,1 mg,tablet,u,{sku},SYN A,1 mg,tablet,tablet,1,,,none,,new,,SYN R,"
    sheet = "\n".join([header, row.format(n=1, sku="SYN-1"), row.format(n=2, sku="SYN-2")])
    first, second = mapping.check_rows(sheet)
    assert first.ok and not second.ok and "decide same_as" in second.problems[0]


def test_decisions_and_codes_are_required() -> None:
    header = ",".join(mapping.COLUMNS)
    sheet = "\n".join(
        [
            header,
            "1,SYN A,,,,,,,,tablet,1,,,none,,maybe,,,",
            "2,SYN B,,,,,,,,tablet,1,,,none,,new,,,",
            "3,SYN C,,,,,,,,tablet,1,,,none,,same_as,SYN-NOPE,,",
            "4,SYN D,,,,,,,,,,,,,,skip,,,",
        ]
    )
    one, two, three, four = mapping.check_rows(sheet)
    assert "decision must be" in one.problems[0]
    assert "needs a code and a name" in two.problems[0]
    assert any("names no existing item" in p for p in three.problems)
    assert any("reviewer" in p for p in three.problems)
    assert four.ok
