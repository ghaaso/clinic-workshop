"""S08 (D08-09): the settlement kind `pay_reduction`, the part of a pay accrual a correction
took off, allocated to the accrual's obligations. Additive: no existing row changes."""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("clinic_finance", "0021_invoice_first_price"),
        ("clinic_operations", "0005_review_guards"),
    ]

    operations = [
        migrations.RemoveConstraint(
            model_name="settlement",
            name="finance_settlement_kind",
        ),
        migrations.AlterField(
            model_name="settlement",
            name="kind",
            field=models.CharField(
                choices=[
                    ("payment", "payment"),
                    ("supplier_credit", "supplier credit"),
                    ("advance_application", "advance application"),
                    ("opening", "opening settlement"),
                    ("pay_reduction", "pay reduction"),
                ],
                max_length=24,
            ),
        ),
        migrations.AddConstraint(
            model_name="settlement",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "kind__in",
                        [
                            "payment",
                            "supplier_credit",
                            "advance_application",
                            "opening",
                            "pay_reduction",
                        ],
                    )
                ),
                name="finance_settlement_kind",
            ),
        ),
    ]
