"""Compare the migrations a database has applied with the migrations a release carries (standard library only).

    python3 release_compat.py --target <release dir> --applied <file of "app name" lines> [--current <release dir>]

It reads the migration FILES of the target release (and, to classify what the target lacks, of the current
release) with ``ast`` and takes the applied rows as a file, so it needs neither Django nor a release that can
start: a rollback is possible even when the newer release cannot run (GS-18). Two directions are checked:

  * applied here but absent from the target (the older code does not know them): classified by what their
    operations do to a schema the old code still reads and writes;
      additive  CreateModel, AddIndex, AddField that is nullable or has a database default (db_default)
      review    RunSQL, RunPython, AddConstraint, AlterField, an added foreign key, a column with only a Python
                default= (Django drops the database default, so the old code's INSERTs would fail), and anything
                not named here; a SeparateDatabaseAndState whose database_operations are not breaking (its
                state_operations change no schema; a person reads it); a package migration absent from the
                target's own environment (GS-21)
      breaking  RemoveField, DeleteModel, RenameField, RenameModel, AlterModelTable, RemoveIndex, RemoveConstraint,
                a SeparateDatabaseAndState with one of those in its database_operations, and a migration that is applied
                but whose file is in NEITHER release (nobody can read it, so nobody can attest it, GT-10)
  * present in the target but NOT applied (the target's code expects a schema the database lacks): always
    ``breaking`` (GS-15): the target would run on tables, triggers and constraints it needs and does not have.

Squashed migrations (GT-10): a migration file with ``replaces = [(app, name), ...]`` stands in for the names it replaces. An
applied name that the target's squash replaces is known to the target; a squash counts as applied when every name it
replaces is applied. Once the replaced files are DELETED from both releases, a database that still holds the old names is
covered by the squash file in the same way (Django does the same with its own ``replaces`` handling); a replaced name whose
squash is in neither release is `breaking`, and the way past that is the restore boundary.

The overall verdict is the worst class (``none`` when both directions are empty); the last output line is JSON with
``"verdict"``. The clinic-restore script runs it with target = the release that will serve, and requires ``none``.
It reads names and keywords, not SQL: ``additive`` is not a proof that the old code is happy.
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import sys
from pathlib import Path

ADDITIVE = {"CreateModel", "AddIndex"}
BREAKING = {
    "RemoveField",
    "DeleteModel",
    "RenameField",
    "RenameModel",
    "AlterModelTable",
    "RemoveIndex",
    "RemoveConstraint",
}
RELATIONS = {"ForeignKey", "OneToOneField", "ManyToManyField"}
ORDER = ("none", "additive", "review", "breaking")


def _call_name(node: ast.AST) -> str:
    func = node.func if isinstance(node, ast.Call) else node
    return func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")


def _keywords(call: ast.Call) -> dict[str, ast.AST]:
    return {k.arg: k.value for k in call.keywords if k.arg}


def classify_operation(call: ast.AST) -> str:
    if not isinstance(call, ast.Call):
        return "review"  # a starred list, a name or anything built elsewhere cannot be read: a person must
    name = _call_name(call)
    if name in ADDITIVE:
        return "additive"
    if name in BREAKING:
        return "breaking"
    if name == "SeparateDatabaseAndState":
        # state_operations change no schema (a person reads them: review); database_operations do, so a breaking one stays breaking
        database = _keywords(call).get("database_operations")
        if database is None and len(call.args) >= 1:
            database = call.args[0]
        elements = database.elts if isinstance(database, (ast.List, ast.Tuple)) else []
        return (
            "breaking" if any(classify_operation(e) == "breaking" for e in elements) else "review"
        )
    if name == "AddField":
        field = _keywords(call).get("field")
        if field is None and len(call.args) >= 3:
            field = call.args[2]
        if not isinstance(field, ast.Call):
            return "review"
        keywords = _keywords(field)
        if _call_name(field) in RELATIONS:
            return "review"  # its constraint can block the old code from deleting parent rows
        nullable = isinstance(keywords.get("null"), ast.Constant) and keywords["null"].value is True
        return "additive" if nullable or "db_default" in keywords else "review"
    return "review"


def operations_of(source: str) -> list[ast.AST]:
    """Every element that goes into ``operations`` (a non-call element is kept, so it classifies as review), and a
    marker for anything that changes the list some other way (``+=``, ``.append``, ``.extend``, ``.insert``)."""
    tree = ast.parse(source)
    found: list[ast.AST] = []

    def is_operations(node: ast.AST) -> bool:
        return isinstance(node, ast.Name) and node.id == "operations"

    for node in ast.walk(tree):
        value: ast.AST | None = None
        if isinstance(node, ast.Assign) and any(is_operations(t) for t in node.targets):
            value = node.value
        elif isinstance(node, ast.AnnAssign) and is_operations(node.target):
            value = node.value
        elif isinstance(node, ast.AugAssign) and is_operations(node.target):
            value = node.value
            found.append(ast.Constant(value="operations changed by +="))
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and is_operations(node.func.value)
            and node.func.attr in {"append", "extend", "insert"}
        ):
            found.append(ast.Constant(value="operations changed by a method call"))
        if isinstance(value, (ast.List, ast.Tuple)):
            found.extend(value.elts)
        elif value is not None:
            found.append(value)
    return found


def classify_source(source: str) -> tuple[str, list[str]]:
    calls = operations_of(source)
    if not calls:
        return "review", ["(no operations list found)"]
    kinds = sorted({classify_operation(c) for c in calls}, key=ORDER.index)
    return kinds[-1], [
        _call_name(c) if isinstance(c, ast.Call) else "(not a plain call)" for c in calls
    ]


def app_labels(release: Path) -> dict[str, str]:
    """App label -> migrations directory name, from each app's ``apps.py`` (or the directory name)."""
    labels: dict[str, str] = {}
    for migrations in sorted((release / "src" / "clinic").glob("*/migrations")):
        directory = migrations.parent
        label = f"clinic_{directory.name}"
        apps = directory / "apps.py"
        if apps.exists():
            match = re.search(r"label\s*=\s*[\"']([\w]+)[\"']", apps.read_text(encoding="utf-8"))
            if match:
                label = match.group(1)
        labels[label] = directory.name
    return labels


def release_migrations(release: Path) -> dict[tuple[str, str], Path]:
    found: dict[tuple[str, str], Path] = {}
    for label, directory in app_labels(release).items():
        for path in sorted(
            (release / "src" / "clinic" / directory / "migrations").glob("[0-9]*.py")
        ):
            found[(label, path.stem)] = path
    return found


def replaced_names(files: dict[tuple[str, str], Path]) -> dict[tuple[str, str], tuple[str, str]]:
    """Squashed migrations: each name listed in a ``replaces = [(app, name), ...]`` assignment -> the squash that stands in for it."""
    found: dict[tuple[str, str], tuple[str, str]] = {}
    for squash, path in files.items():
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (SyntaxError, UnicodeDecodeError):
            continue
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Assign)
                and any(isinstance(t, ast.Name) and t.id == "replaces" for t in node.targets)
                and isinstance(node.value, (ast.List, ast.Tuple))
            ):
                for element in node.value.elts:
                    if (
                        isinstance(element, (ast.Tuple, ast.List))
                        and len(element.elts) == 2
                        and all(
                            isinstance(x, ast.Constant) and isinstance(x.value, str)
                            for x in element.elts
                        )
                    ):
                        found[(element.elts[0].value, element.elts[1].value)] = squash  # type: ignore[attr-defined]
    return found


def package_migration_exists(release: Path, app: str, name: str) -> bool:
    return any(
        release.glob(f".venv/lib/python*/site-packages/django/contrib/{app}/migrations/{name}.py")
    )


def compare(target: Path, current: Path | None, applied: set[tuple[str, str]]) -> dict[str, object]:
    target_files = release_migrations(target)
    current_files = release_migrations(current) if current else {}
    newer: list[dict[str, object]] = []
    target_replaced = replaced_names(target_files)
    for key in sorted(applied):
        if key in target_files or key in target_replaced:
            continue  # the target has the file, or its squashed migration stands in for it
        if key[0] in {label for label, _ in target_files} | {
            label for label, _ in current_files
        } or key[0].startswith("clinic_"):
            path = current_files.get(key)
            if path is None:
                newer.append(
                    {
                        "migration": ".".join(key),
                        "class": "breaking",
                        "operations": ["unknown: in neither release (nobody can read it)"],
                    }
                )
                continue
            kind, names = classify_source(path.read_text(encoding="utf-8"))
            newer.append({"migration": ".".join(key), "class": kind, "operations": names})
        elif not package_migration_exists(target, *key):
            newer.append(
                {
                    "migration": ".".join(key),
                    "class": "review",
                    "operations": ["package migration absent from the target's environment"],
                }
            )
    squashes: dict[tuple[str, str], set[tuple[str, str]]] = {}
    for replaced, squash in target_replaced.items():
        squashes.setdefault(squash, set()).add(replaced)
    unapplied = [
        ".".join(k)
        for k in sorted(target_files)
        if k not in applied and not (k in squashes and squashes[k] <= applied)
    ]
    applied_apps = {app for app, _ in applied}
    for path in sorted(
        target.glob(".venv/lib/python*/site-packages/django/contrib/*/migrations/[0-9]*.py")
    ):
        key = (path.parent.parent.name, path.stem)
        if key[0] in applied_apps and key not in applied:
            unapplied.append(".".join(key))
    classes = [str(n["class"]) for n in newer] + (["breaking"] if unapplied else [])
    verdict = max(classes, key=ORDER.index) if classes else "none"
    return {
        "newer_migrations": newer,
        "target_migrations_not_applied": unapplied,
        "verdict": verdict,
    }


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--target", type=Path, required=True)
    parser.add_argument("--current", type=Path)
    parser.add_argument("--applied", type=Path, required=True)
    args = parser.parse_args(argv)
    applied = {
        (parts[0], parts[1])
        for line in args.applied.read_text(encoding="utf-8").splitlines()
        if len(parts := line.split()) == 2
    }
    result = compare(args.target, args.current or args.target, applied)
    for item in result["newer_migrations"]:  # type: ignore[attr-defined]
        print(f"  {item['class']:<9} {item['migration']}: {', '.join(item['operations'])}")
    for name in result["target_migrations_not_applied"]:  # type: ignore[attr-defined]
        print(f"  breaking  {name}: in the target release but NOT applied to this database")
    print(
        json.dumps(
            {
                "newer_migrations": len(result["newer_migrations"]),  # type: ignore[arg-type]
                "target_not_applied": len(result["target_migrations_not_applied"]),  # type: ignore[arg-type]
                "verdict": result["verdict"],
            }
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
