from django.apps import AppConfig


class PeopleConfig(AppConfig):
    name = "clinic.people"
    label = "clinic_people"
    default_auto_field = "django.db.models.BigAutoField"

    def ready(self) -> None:
        from clinic.operations.reversal import register_reversal_check, register_reversal_note
        from clinic.operations.visibility import register_hidden_rule
        from clinic.people.accruals import PAY_ACCRUAL, PAY_CORRECTION
        from clinic.people.reversals import (
            no_reversal_of_own_pay,
            original_accrual_note,
            reduction_note,
        )
        from clinic.people.visibility import salary_documents_hidden

        register_hidden_rule(salary_documents_hidden)
        register_reversal_check(no_reversal_of_own_pay)
        # The notes beside the reversal form (kernel registry G08-24, PE-06).
        register_reversal_note(PAY_ACCRUAL.code, original_accrual_note)
        register_reversal_note(PAY_CORRECTION.code, reduction_note)
