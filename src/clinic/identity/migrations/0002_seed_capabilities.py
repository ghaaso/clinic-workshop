"""Seed the capability names (S01). Frozen copy of the registry at this migration; a later
slice that adds a name adds its own migration, and a test keeps the table equal to
``clinic.identity.capabilities``. No accounts and no grants are seeded."""

from typing import Any

from django.db import migrations

SEED = [
    ("catalogue.read", "ordinary", "See the medicine catalogue: items, units, batches."),
    (
        "catalogue.edit",
        "ordinary",
        "Add and change items, unit conversions, batches (S01 addition).",
    ),
    ("stock.read", "ordinary", "See stock levels and locations."),
    ("issue.create", "ordinary", "Start an issue of stock to a patient or for use."),
    ("issue.post", "ordinary", "Post an issue so it changes stock."),
    ("receipt.create", "ordinary", "Record a delivery check."),
    ("receipt.post", "ordinary", "Post an accepted receipt so it changes stock."),
    ("purchase.request", "ordinary", "Request a purchase."),
    ("purchase.approve", "restricted", "Approve a purchase request (financial approval)."),
    ("count.capture", "ordinary", "Count stock and save observations."),
    ("stock.adjust", "privileged", "Post a reviewed stock adjustment."),
    ("stock.reverse", "privileged", "Reverse a posted stock document."),
    ("case.close", "privileged", "Close a discrepancy case."),
    ("supplier.read", "ordinary", "See suppliers and their balances."),
    ("invoice.post", "privileged", "Post a supplier invoice."),
    ("credit.post", "privileged", "Post a supplier credit."),
    ("money.pay", "privileged", "Pay a supplier or a non-payroll obligation."),
    ("expense.post", "privileged", "Post an expense."),
    ("money.receive", "privileged", "Record a cash receipt."),
    (
        "cash.full",
        "restricted",
        "See the complete history of a cash account that may pay salaries.",
    ),
    ("cash.close", "restricted", "Close a cash account at a cutoff."),
    ("payroll.read", "restricted", "See pay records (restricted)."),
    ("payroll.write", "restricted", "Change pay records (restricted)."),
    ("payroll.approve", "restricted", "Approve a pay accrual (restricted)."),
    ("payroll.pay", "restricted", "Record a pay payment (restricted)."),
    ("report.stock", "ordinary", "See stock reports."),
    ("report.finance", "privileged", "See permitted finance reports (salary excluded)."),
    (
        "data.export",
        "privileged",
        "Export data: batches, stock, finance within the viewer's scope.",
    ),
    (
        "user.manage",
        "privileged",
        "Create people, assign and review ordinary and privileged access.",
    ),
    (
        "grant.restricted",
        "restricted",
        "Grant, review or reset restricted powers (designated authority).",
    ),
    ("audit.read", "privileged", "Read the audit trail within the viewer's scope."),
    ("clinic.configure", "privileged", "Change clinic settings and locations (S01 addition)."),
    ("system.deploy", "restricted", "Deploy the application (infrastructure authority)."),
    ("system.backup", "restricted", "Run and verify backups (infrastructure authority)."),
    ("system.recover", "restricted", "Restore the system from backup (infrastructure authority)."),
    (
        "reconciliation.review",
        "privileged",
        "Review a period reconciliation and post count-derived usage.",
    ),
    ("reference.record", "ordinary", "Enter bill-book lines, ordinary or missing-medicine."),
    ("case.notify", "ordinary", "Record who was told about a case (in-app only)."),
    ("receipt.verify", "ordinary", "Verify and post another person's delivery check."),
    ("order.line.update", "ordinary", "Set an order line's not-supplied disposition."),
]


def seed(apps: Any, schema_editor: Any) -> None:
    capability = apps.get_model("clinic_identity", "Capability").objects.using(
        schema_editor.connection.alias
    )
    for name, level, description in SEED:
        capability.update_or_create(
            name=name, defaults={"level": level, "description": description}
        )


def unseed(apps: Any, schema_editor: Any) -> None:
    apps.get_model("clinic_identity", "Capability").objects.using(
        schema_editor.connection.alias
    ).filter(name__in=[name for name, _, _ in SEED]).delete()


class Migration(migrations.Migration):
    dependencies = [("clinic_identity", "0001_initial")]
    operations = [migrations.RunPython(seed, unseed)]
