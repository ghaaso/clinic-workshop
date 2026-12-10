from django.apps import AppConfig


class ImportsConfig(AppConfig):
    name = "clinic.imports"
    label = "clinic_imports"
    default_auto_field = "django.db.models.BigAutoField"

    def ready(self) -> None:
        from clinic.imports import cutover  # noqa: F401 (registers the cutover document types)
        from clinic.imports.cutoffs import (
            cash_account_cutoff,
            employee_cutoff,
            item_cutoff,
            item_pending,
            no_reversal_into_an_opening,
            supplier_draft_guard,
        )
        from clinic.imports.openings import (
            no_reversal_of_own_pay_opening,
            reversed_stock_opening_sets_its_count_aside,
        )
        from clinic.operations.cutoffs import (
            register_cutoff_reader,
            register_draft_guard,
            register_pending_reader,
        )
        from clinic.operations.reversal import register_reversal_check

        register_reversal_check(no_reversal_of_own_pay_opening)
        register_reversal_check(no_reversal_into_an_opening)
        # GE-03: a reversed stock opening's count no longer opens a period.
        register_reversal_check(reversed_stock_opening_sets_its_count_aside)
        # G10-20 (D10-40): the posting services ask these for an opening's cutoff.
        register_cutoff_reader("cash_account", cash_account_cutoff)
        register_cutoff_reader("employee", employee_cutoff)
        register_cutoff_reader("item", item_cutoff)
        # Round 2 (RR-2): an approved stock opening waiting to post holds its medicines.
        register_pending_reader(item_pending)
        # G10-16: S06 posts an import's supplier opening draft only inside the import's posting.
        register_draft_guard(supplier_draft_guard)
