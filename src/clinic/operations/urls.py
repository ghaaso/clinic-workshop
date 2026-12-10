from django.urls import path

from clinic.operations import history_views, views

urlpatterns = [
    path("settings/", views.settings_home),
    path("settings/clinic/", views.settings_clinic),
    path("history/", history_views.history),
    path("history/<uuid:document_id>/", history_views.document_detail),
    path("operations/<str:key>/", history_views.operation_status),
]
