"""S09 exports (UI-63): CSV quoting and formula protection with hostile synthetic values, the
stored manifest, the row cap, and the same query and capabilities as the page.

Hostile values here are invented strings that would act as spreadsheet formulas if opened
unprotected; none of them is real data.
"""

from __future__ import annotations

import csv
import hashlib
import io
from collections.abc import Callable
from typing import Any

import pytest
from django.db import DatabaseError, connection
from django.test import Client

from clinic.catalogue.models import Item
from clinic.identity.models import IdentityEvent
from clinic.operations.testing import StockWorld
from clinic.reporting import exports
from clinic.reporting.models import ReportExport
from clinic.reporting.testing import day, receive

pytestmark = pytest.mark.django_db

EXPORTER = ["report.stock", "audit.read", "data.export"]
HOSTILE = [
    '=HYPERLINK("http://example.invalid","SYN click")',
    "+1+1",
    "-2+3",
    "@SUM(1,1)",
    "\t=1+1",
    "\r=1+1",
    'SYN "quoted", with comma\nand a line break',
    "=cmd|' /C calc'!A0",
]


def parse(body: str) -> list[list[str]]:
    return list(csv.reader(io.StringIO(body)))


def table_of(rows: list[list[str]]) -> list[list[str]]:
    """The rows after the envelope block and its blank separator row."""
    return rows[rows.index([]) + 1 :]


@pytest.mark.parametrize("value", ["=1", "+1", "-1", "@x", "\t=1", "\r=1"])
def test_every_formula_starter_is_made_literal(value: str) -> None:
    assert exports.csv_safe(value) == "'" + value


@pytest.mark.parametrize("value", ["SYN Paracetamol", "100.000000", "", "a=b", "x+1", "2026-11-04"])
def test_ordinary_text_is_left_alone(value: str) -> None:
    assert exports.csv_safe(value) == value


def test_hostile_item_names_cannot_reach_a_spreadsheet_as_formulas(
    stock_world: StockWorld, client_for: Callable[..., Client], frozen_clock: Any
) -> None:
    world = stock_world
    receive(world, "100", at=day(11, 2))
    frozen_clock.current = day(11, 4)
    client = client_for(*EXPORTER)
    for hostile in HOSTILE:
        Item.objects.filter(pk=world.item.pk).update(display_name=hostile)
        response = client.post("/history/export/", {"metric": "on-hand"})
        assert response.status_code == 200, hostile
        assert response["Content-Type"].startswith("text/csv")
        assert "attachment" in response["Content-Disposition"]
        rows = parse(response.content.decode())
        for row in rows:
            for cell in row:
                assert not cell.startswith(exports.FORMULA_STARTS), (hostile, cell)
        listed = table_of(rows)[1]
        assert listed[0] == exports.csv_safe(str(Item.objects.get(pk=world.item.pk)))
        assert len(listed) == len(table_of(rows)[0])  # one cell per column, whatever it holds


def test_quotes_commas_and_line_breaks_round_trip_as_one_cell(
    stock_world: StockWorld, client_for: Callable[..., Client], frozen_clock: Any
) -> None:
    world = stock_world
    receive(world, "7", at=day(11, 2))
    frozen_clock.current = day(11, 4)
    name = 'SYN "quoted", with comma\nand a line break'
    Item.objects.filter(pk=world.item.pk).update(display_name=name)
    body = client_for(*EXPORTER).post("/history/export/", {"metric": "on-hand"}).content.decode()
    rows = table_of(parse(body))
    assert len(rows) == 2 and len(rows[1]) == len(rows[0])
    assert 'SYN "quoted", with comma\nand a line break' in rows[1][0]


def test_the_file_states_its_envelope_and_matches_the_page_rows(
    stock_world: StockWorld, client_for: Callable[..., Client], frozen_clock: Any
) -> None:
    world = stock_world
    receive(world, "100", at=day(11, 2))
    receive(world, "20", at=day(11, 2), location=world.hold)
    frozen_clock.current = day(11, 4)
    client = client_for(*EXPORTER)
    rows = parse(
        client.post(
            "/history/export/", {"metric": "on-hand", "as_of": "2026-11-03"}
        ).content.decode()
    )
    envelope = {row[0]: row[1] for row in rows[: rows.index([])]}
    assert envelope["report"] == "On-hand"
    assert envelope["definition_version"] == "1"
    assert envelope["generated_at_utc"].startswith("2026-11-04T09:00:")  # sign-in moved the clock
    assert envelope["clinic_timezone"] == "UTC"
    assert envelope["as_of"] == "2026-11-03"
    assert envelope["applied_filters"] == "as_of=2026-11-03"
    assert envelope["permissions_scope"] == "audit.read data.export report.stock"
    assert (envelope["unknown_count"], envelope["excluded_count"]) == ("0", "0")
    header, listed = table_of(rows)
    assert header == ["Item", "Unit", "On hand", "Of which on hold"]
    assert listed[1:] == ["tablet", "120.000000", "20.000000"]
    # the page, as the same viewer, lists the same figures
    page = client.get("/reports/on-hand/", {"as_of": "2026-11-03"}).content.decode()
    assert "120" in page and "20" in page


def test_money_is_written_in_minor_units_and_an_unknown_value_as_the_word(
    client_for: Callable[..., Client], frozen_clock: Any
) -> None:
    from clinic.reporting.envelope import Column, Report, Row
    from clinic.reporting.testing import local

    frozen_clock.current = day(11, 4)
    report = Report(
        metric="x",
        title="SYN test",
        definition_version="1",
        basis="",
        display_rule="",
        generated_at=day(11, 4),
        clinic_timezone="UTC",
        as_of=local(11, 4),
        interval=None,
        applied_filters={"as_of": "2026-11-04"},
        capabilities=["report.finance"],
        columns=[Column("a", "Amount", "money"), Column("b", "Quantity", "qty")],
        rows=[Row({"a": 12050, "b": None}, ("1",)), Row({"a": -5, "b": "0.500000"}, ("2",))],
    )
    rows = table_of(parse(exports.render(report)))
    assert rows[0] == ["Amount (minor units)", "Quantity"]
    assert rows[1:] == [["12050", "unknown"], ["-5", "0.500000"]]


def test_an_export_stores_an_append_only_manifest_whose_hash_matches_the_file(
    stock_world: StockWorld, client_for: Callable[..., Client], frozen_clock: Any
) -> None:
    world = stock_world
    receive(world, "100", at=day(11, 2))
    frozen_clock.current = day(11, 4)
    client = client_for(*EXPORTER)
    response = client.post(
        "/history/export/", {"metric": "on-hand", "as_of": "2026-11-03", "item": str(world.item.pk)}
    )
    manifest = ReportExport.objects.get()
    assert manifest.metric == "on-hand" and manifest.definition_version == "1"
    assert manifest.as_of.isoformat() == "2026-11-03" and manifest.view == "summary"
    assert manifest.filters == {"as_of": "2026-11-03", "item": str(world.item.pk)}
    assert manifest.row_count == 1
    assert manifest.sha256 == hashlib.sha256(response.content).hexdigest()
    assert manifest.generated_at.isoformat().startswith("2026-11-04T09:00:")
    assert manifest.manifest["permissions_scope"]["capabilities"] == [
        "audit.read",
        "data.export",
        "report.stock",
    ]
    assert manifest.manifest["unknown_count"] == 0
    event = IdentityEvent.objects.get(action="export.report")
    assert event.detail["sha256"] == manifest.sha256 and event.detail["rows"] == 1
    # the manifest is immutable for the runtime role: no update, no delete
    for statement in (
        "UPDATE clinic_reporting_reportexport SET row_count = 0",
        "DELETE FROM clinic_reporting_reportexport",
    ):
        with pytest.raises(DatabaseError), connection.cursor() as cursor:
            cursor.execute(statement)


def test_an_export_over_the_row_cap_is_refused_not_truncated(
    stock_world: StockWorld,
    client_for: Callable[..., Client],
    frozen_clock: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    receive(stock_world, "100", at=day(11, 2))
    frozen_clock.current = day(11, 4)
    monkeypatch.setattr(exports, "ROW_CAP", 0)
    response = client_for(*EXPORTER).post("/history/export/", {"metric": "on-hand"})
    assert response.status_code == 422
    assert (
        "limit" in response.content.decode() and "Narrow the filters" in response.content.decode()
    )
    assert not ReportExport.objects.exists()


def test_an_export_needs_the_export_grant_and_the_reports_own_capability(
    stock_world: StockWorld, client_for: Callable[..., Client], frozen_clock: Any
) -> None:
    receive(stock_world, "100", at=day(11, 2))
    frozen_clock.current = day(11, 4)
    no_grant = client_for("report.stock", "audit.read")
    assert no_grant.post("/history/export/", {"metric": "on-hand"}).status_code == 403
    assert no_grant.get("/history/export/").status_code == 403
    stock_only = client_for(*EXPORTER)
    for metric in ("supplier-payable", "cash-flow", "valuation", "operating-expense", "payroll"):
        assert stock_only.post("/history/export/", {"metric": metric}).status_code == 403, metric
    assert not ReportExport.objects.exists()
    finance = client_for("report.finance", "data.export")
    assert finance.post("/history/export/", {"metric": "on-hand"}).status_code == 403
    assert finance.post("/history/export/", {"metric": "supplier-payable"}).status_code == 200


def test_the_export_page_previews_the_manifest_and_names_what_is_never_exported(
    stock_world: StockWorld, client_for: Callable[..., Client], frozen_clock: Any
) -> None:
    receive(stock_world, "100", at=day(11, 2))
    frozen_clock.current = day(11, 4)
    client = client_for(*EXPORTER)
    html = client.get(
        "/history/export/", {"metric": "on-hand", "as_of": "2026-11-03"}
    ).content.decode()
    assert "Filter and cutoff manifest" in html and "2026-11-03" in html
    assert 'name="csrfmiddlewaretoken"' in html and 'method="post"' in html
    assert "payroll.export" not in html  # the internal grant name is not shown (G09-16)
    assert "generated when you download it" in html  # the file has its own time (G09-02)
    assert not ReportExport.objects.exists()  # a preview is not an export
    bad = client.get("/history/export/", {"metric": "on-hand", "as_of": "not-a-date"})
    assert bad.status_code == 422


def test_a_transactions_list_can_be_exported_with_its_own_manifest_view(
    stock_world: StockWorld, client_for: Callable[..., Client], frozen_clock: Any
) -> None:
    world = stock_world
    receive(world, "100", at=day(11, 2))
    receive(world, "-3", at=day(11, 3), kind="issue")
    frozen_clock.current = day(11, 4)
    client = client_for(*EXPORTER)
    response = client.post(
        "/history/export/",
        {"metric": "on-hand", "view": "transactions", "item": str(world.item.pk)},
    )
    rows = table_of(parse(response.content.decode()))
    assert [row[2] for row in rows[1:]] == ["receipt", "issue"]
    assert [row[-1] for row in rows[1:]] == ["100.000000", "-3.000000"]
    assert ReportExport.objects.get().view == "transactions"
