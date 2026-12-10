"""Print the locked Python packages with their declared licenses as a Markdown table.

Usage: uv run --locked python scripts/license_manifest.py
Reads uv.lock for the locked set and installed metadata for licenses. Packages locked only for
another platform (for example gunicorn on Windows) are listed with "not installed here".
"""

import tomllib
from importlib import metadata
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def declared_license(name: str) -> str:
    try:
        meta = metadata.metadata(name)
    except metadata.PackageNotFoundError:
        return "not installed here; see the package's PyPI page"
    expression = meta.get("License-Expression")
    if expression:
        return expression
    classifiers = [
        c.split(" :: ")[-1] for c in meta.get_all("Classifier") or [] if c.startswith("License ::")
    ]
    if classifiers:
        return "; ".join(classifiers)
    text = (meta.get("License") or "").strip().splitlines()
    return text[0][:60] if text else "UNDECLARED"


def main() -> None:
    lock = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
    print("| Package | Locked version | Declared license |")
    print("| --- | --- | --- |")
    for package in sorted(lock["package"], key=lambda p: p["name"]):
        if package["name"] == "clinic":
            continue
        print(f"| {package['name']} | {package['version']} | {declared_license(package['name'])} |")


if __name__ == "__main__":
    main()
