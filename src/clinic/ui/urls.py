"""Routes owned by the UI package: "Your cover"."""

from __future__ import annotations

from django.urls import URLPattern, path

from clinic.ui import views

covers_patterns: list[URLPattern] = [path("covers/", views.covers, name="covers")]

urlpatterns: list[URLPattern] = [*covers_patterns]
