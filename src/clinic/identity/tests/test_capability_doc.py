"""The capability table in the runbook document equals the registry (no drift)."""

from pathlib import Path

from clinic.identity import capabilities as registry

DOC = Path(__file__).resolve().parents[4] / "docs/application/identity-and-capabilities.md"


def test_every_capability_and_bundle_is_documented_with_its_level() -> None:
    text = DOC.read_text(encoding="utf-8")
    for definition in registry.CAPABILITIES.values():
        row = f"| `{definition.name}` | {definition.level.value} | {definition.description} |"
        assert row in text, definition.name
    for bundle, names in registry.BUNDLES.items():
        line = f"- **{bundle.replace('_', ' ')}**: " + ", ".join(f"`{n}`" for n in names)
        assert line in text, bundle


def test_the_document_lists_no_capability_the_registry_lacks() -> None:
    documented = {
        line.split("`")[1]
        for line in DOC.read_text(encoding="utf-8").splitlines()
        if line.startswith("| `") and line.count("|") == 4
    }
    assert documented == set(registry.CAPABILITIES)
