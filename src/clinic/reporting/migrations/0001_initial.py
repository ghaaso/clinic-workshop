import uuid

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models

from clinic.operations.dbguards import narrow_runtime, refuse_change_trigger, sql

TABLE = "clinic_reporting_reportexport"


class Migration(migrations.Migration):
    """The export table (S09): each export's manifest and the file as written. Append-only for
    every role: a row is never updated or deleted, so what an export handed out can always be
    checked later. No index: no query reads the table by anything but its key (G09-05)."""

    initial = True

    dependencies = [
        ("baseline", "0001_initial"),
        ("clinic_operations", "0005_review_guards"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="ReportExport",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid4, editable=False, primary_key=True, serialize=False
                    ),
                ),
                ("metric", models.CharField(max_length=64)),
                ("definition_version", models.CharField(max_length=16)),
                ("view", models.CharField(max_length=16)),
                ("as_of", models.DateField()),
                ("interval_start", models.DateField(blank=True, null=True)),
                ("filters", models.JSONField(default=dict)),
                ("manifest", models.JSONField(default=dict)),
                ("row_count", models.PositiveIntegerField()),
                ("sha256", models.CharField(max_length=64)),
                ("content", models.TextField()),
                ("posted_through", models.DateTimeField(blank=True, null=True)),
                ("generated_at", models.DateTimeField()),
                ("request_id", models.CharField(blank=True, max_length=64)),
                (
                    "generated_by",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
            options={"ordering": ["-generated_at", "-id"]},
        ),
        migrations.AddConstraint(
            model_name="reportexport",
            constraint=models.CheckConstraint(
                condition=models.Q(("view__in", ["summary", "transactions"])),
                name="reporting_export_view",
            ),
        ),
        migrations.AddConstraint(
            model_name="reportexport",
            constraint=models.CheckConstraint(
                condition=models.Q(("metric__gt", ""), ("sha256__gt", "")),
                name="reporting_export_identified",
            ),
        ),
        sql(*refuse_change_trigger(TABLE)),
        narrow_runtime(TABLE),
    ]
