"""Migration graph rules (gate finding G00-07; docs/application/conventions.md, "Migrations").

Every clinic module's initial migration depends directly on the baseline, so the runtime
role's default privileges exist before any table; each app has a single leaf, so parallel
slices that both added a migration are caught before merge rather than at deploy.
"""

from collections.abc import Iterable

from django.apps import apps
from django.conf import settings
from django.db.migrations import Migration
from django.db.migrations.graph import MigrationGraph
from django.db.migrations.loader import MigrationLoader

BASELINE = ("baseline", "0001_initial")


def graph_problems(graph: MigrationGraph, app_labels: Iterable[str]) -> list[str]:
    """Rule violations in ``graph`` for the given clinic module apps; empty means compliant."""
    problems: list[str] = []
    if BASELINE not in graph.nodes:
        problems.append("the baseline migration baseline.0001_initial is missing")
    for label in app_labels:
        for app, name in graph.root_nodes(label):
            parents = {parent.key for parent in graph.node_map[(app, name)].parents}
            if BASELINE not in parents:
                problems.append(f"{app}.{name} is an initial migration not depending on baseline")
        leaves = graph.leaf_nodes(label)
        if len(leaves) > 1:
            names = ", ".join(name for _, name in leaves)
            problems.append(f"{label} has {len(leaves)} leaf migrations ({names}); renumber one")
    return problems


def clinic_app_labels() -> list[str]:
    return [
        config.label for config in apps.get_app_configs() if config.name in settings.CLINIC_MODULES
    ]


def test_every_clinic_module_is_covered() -> None:
    assert len(clinic_app_labels()) == len(settings.CLINIC_MODULES)


def test_the_real_migration_graph_follows_the_rules() -> None:
    loader = MigrationLoader(None, ignore_no_migrations=True)
    assert graph_problems(loader.graph, clinic_app_labels()) == []


def _graph(
    *edges: tuple[tuple[str, str], tuple[str, str]], nodes: Iterable[tuple[str, str]]
) -> MigrationGraph:
    graph = MigrationGraph()
    for key in nodes:
        graph.add_node(key, Migration(key[1], key[0]))
    for child, parent in edges:
        graph.add_dependency(None, child, parent)
    return graph


def test_initial_migration_without_baseline_dependency_is_reported() -> None:
    first = ("clinic_catalogue", "0001_initial")
    graph = _graph(nodes=[BASELINE, first])
    assert graph_problems(graph, ["clinic_catalogue"]) == [
        "clinic_catalogue.0001_initial is an initial migration not depending on baseline"
    ]


def test_initial_migration_depending_on_baseline_passes() -> None:
    first = ("clinic_catalogue", "0001_initial")
    second = ("clinic_catalogue", "0002_item_quantum")
    graph = _graph((first, BASELINE), (second, first), nodes=[BASELINE, first, second])
    assert graph_problems(graph, ["clinic_catalogue"]) == []


def test_two_leaves_from_parallel_branches_are_reported() -> None:
    first = ("clinic_catalogue", "0001_initial")
    left = ("clinic_catalogue", "0002_item_quantum")
    right = ("clinic_catalogue", "0002_item_barcode")
    graph = _graph(
        (first, BASELINE),
        (left, first),
        (right, first),
        nodes=[BASELINE, first, left, right],
    )
    problems = graph_problems(graph, ["clinic_catalogue"])
    assert len(problems) == 1
    assert "2 leaf migrations" in problems[0]


def test_missing_baseline_is_reported() -> None:
    assert graph_problems(MigrationGraph(), []) == [
        "the baseline migration baseline.0001_initial is missing"
    ]
