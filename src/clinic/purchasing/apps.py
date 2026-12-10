from django.apps import AppConfig


class PurchasingConfig(AppConfig):
    name = "clinic.purchasing"
    label = "clinic_purchasing"
    default_auto_field = "django.db.models.BigAutoField"

    def ready(self) -> None:
        # Register the receipt document type at start-up, so History can reverse a receipt in
        # a process that never posted one.
        from clinic.purchasing import posting  # noqa: F401
