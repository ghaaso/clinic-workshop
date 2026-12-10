from django.apps import AppConfig


class IssuingConfig(AppConfig):
    name = "clinic.issuing"
    label = "clinic_issuing"
    default_auto_field = "django.db.models.BigAutoField"

    def ready(self) -> None:
        # Register the issue and bill-entry document types at start-up, so History can reverse
        # them in a process that never posted one.
        from clinic.issuing import issues, references  # noqa: F401
