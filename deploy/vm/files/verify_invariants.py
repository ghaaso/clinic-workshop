"""Ledger invariants and data fingerprints for the rig's drills. Read-only, runtime role.

Run on the VM: clinic-verify [--fingerprint pk|row]. Prints one JSON object:
  invariants: stock projection mismatches (inventory.ledger.verify_projections), unbalanced
              journals, journal debit and credit totals
  tables:     per public table (sessions excluded): row count, md5 of the primary keys (pk mode) or
              of the whole rows (row mode), sums of the numeric and bigint measure columns
Exit status 1 if an invariant fails.
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

import django

django.setup()

from django.db import connection  # noqa: E402

EXCLUDED = {"django_session"}


def _rows(sql: str, params: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
    with connection.cursor() as cursor:
        cursor.execute(sql, params)
        return cursor.fetchall()


def _quote(name: str) -> str:
    return connection.ops.quote_name(name)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--fingerprint", choices=("pk", "row"), default="pk")
    parser.add_argument(
        "--keys", action="store_true", help="also list every primary key (upgrade drill)"
    )
    args = parser.parse_args()

    invariants: dict[str, object] = {}
    mismatched: list[str] = []
    try:
        from clinic.inventory.ledger import verify_projections

        mismatched = verify_projections()
        invariants["stock_projection_mismatches"] = mismatched
    except ImportError as error:
        invariants["stock_projection_mismatches"] = f"not available: {error}"
    present = {row[0] for row in _rows("select tablename from pg_tables where schemaname='public'")}
    unbalanced: object = "table absent"
    if "clinic_finance_journalline" in present:
        unbalanced = [
            str(row[0])
            for row in _rows(
                "select journal_id from clinic_finance_journalline group by journal_id "
                "having sum(debit_minor) <> sum(credit_minor)"
            )
        ]
        debit, credit = _rows(
            "select coalesce(sum(debit_minor),0), coalesce(sum(credit_minor),0) "
            "from clinic_finance_journalline"
        )[0]
        invariants["journal_total_debits"] = int(debit)
        invariants["journal_total_credits"] = int(credit)
    invariants["unbalanced_journals"] = unbalanced

    tables: dict[str, dict[str, object]] = {}
    for table in sorted(present - EXCLUDED):
        quoted = _quote(table)
        entry: dict[str, object] = {"rows": _rows(f"select count(*) from {quoted}")[0][0]}
        if args.fingerprint == "row":
            entry["md5"] = _rows(
                "select coalesce(md5(string_agg(t::text, ',' order by t::text)), '') "
                f"from {quoted} t"
            )[0][0]
        else:
            pk_cols = [
                row[0]
                for row in _rows(
                    "select a.attname from pg_index i join pg_attribute a "
                    "on a.attrelid = i.indrelid and a.attnum = any(i.indkey) "
                    "where i.indrelid = %s::regclass and i.indisprimary order by a.attnum",
                    (f'public."{table}"',),
                )
            ]
            if pk_cols:
                key = " || '|' || ".join(f"{_quote(c)}::text" for c in pk_cols)
                if args.keys:
                    entry["keys"] = [r[0] for r in _rows(f"select {key} from {quoted} order by 1")]
                entry["md5"] = _rows(
                    f"select coalesce(md5(string_agg({key}, ',' order by {key})), '') from {quoted}"
                )[0][0]
        measures = [
            row[0]
            for row in _rows(
                "select column_name from information_schema.columns where table_schema='public' "
                "and table_name=%s and data_type in ('bigint','numeric') and column_name <> 'id' "
                "and column_name not like %s order by 1",
                (table, "%\\_id"),
            )
        ]
        if measures:
            select_list = ", ".join(f"coalesce(sum({_quote(c)}),0)::text" for c in measures)
            sums = _rows(f"select {select_list} from {quoted}")[0]
            entry["sums"] = dict(zip(measures, sums, strict=True))
        tables[table] = entry

    failed = bool(mismatched) or (isinstance(unbalanced, list) and bool(unbalanced))
    print(
        json.dumps(
            {
                "fingerprint": args.fingerprint,
                "invariants": invariants,
                "tables": tables,
                "ok": not failed,
            },
            indent=1,
            sort_keys=True,
        )
    )
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
