from django.urls import path

from clinic.reporting import views

urlpatterns = [
    path("overview/", views.overview),
    path("overview/review/", views.overview_review),
    path("overview/stock/", views.overview_stock),
    path("overview/purchasing/", views.overview_purchasing),
    path("overview/money/", views.overview_money),
    path("reports/<slug:metric_key>/", views.report),
    path("history/export/", views.export),
]
