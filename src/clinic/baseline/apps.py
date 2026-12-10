from django.apps import AppConfig


class BaselineConfig(AppConfig):
    """Owns only the bootstrap migration that every module's first migration depends on."""

    name = "clinic.baseline"
    label = "baseline"
