from django.apps import AppConfig


class UiConfig(AppConfig):
    """Layout, navigation, error rendering and the four-region guard (A16, T23). No models."""

    name = "clinic.ui"
    label = "clinic_ui"
