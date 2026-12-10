from django.apps import AppConfig


class FinanceConfig(AppConfig):
    name = "clinic.finance"
    label = "clinic_finance"
    default_auto_field = "django.db.models.BigAutoField"

    def ready(self) -> None:
        # S07: register the cash document types at start, so History and the generic reversal
        # know them before any money screen has been opened.
        # S06: the supplier document types (and the supplier return's, kept in purchasing).
        from clinic.finance import (
            cash,  # noqa: F401
            supplier_money,  # noqa: F401
            supplier_returns,  # noqa: F401
            suppliers,  # noqa: F401
        )
        from clinic.finance.visibility import corrections_of_withheld_closes
        from clinic.operations.visibility import register_hidden_rule
        from clinic.purchasing import returns  # noqa: F401

        # A correction of a close whose amounts are withheld is hidden too (D07-29).
        register_hidden_rule(corrections_of_withheld_closes)
