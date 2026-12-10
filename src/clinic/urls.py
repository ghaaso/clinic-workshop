"""URL routes: each module contributes its own; nothing is public except sign-in."""

from django.urls import URLPattern, URLResolver, include, path
from django.views.generic import RedirectView

urlpatterns: list[URLPattern | URLResolver] = [
    path("", RedirectView.as_view(url="/start/", permanent=False)),
    path("", include("clinic.identity.urls")),
    path("", include("clinic.catalogue.urls")),
    path("", include("clinic.operations.urls")),
    path("", include("clinic.purchasing.urls")),
    path("", include("clinic.finance.urls")),
    path("", include("clinic.issuing.urls")),
    path("", include("clinic.finance.supplier_urls")),
    path("", include("clinic.reconciliation.urls")),
    path("", include("clinic.people.urls")),
    path("", include("clinic.reporting.urls")),
    path("", include("clinic.imports.urls")),
    path("", include("clinic.ui.urls")),
]
