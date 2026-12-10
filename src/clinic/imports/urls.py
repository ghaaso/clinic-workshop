"""S10 import routes under Settings (UI-68 and its PROPOSED pages)."""

from django.urls import path

from clinic.imports import views

urlpatterns = [
    path("settings/import/", views.home, name="imports"),
    path("settings/import/mappings/new/", views.mapping_new, name="import-mapping-new"),
    path("settings/import/source-ledger/", views.source_ledger, name="import-source-ledger"),
    path("settings/import/cutover/", views.cutover_page, name="import-cutover"),
    path("settings/import/<uuid:batch_id>/", views.batch, name="import-batch"),
    path("settings/import/<uuid:batch_id>/rows/<int:number>/", views.row, name="import-row"),
    path("settings/import/<uuid:batch_id>/approve/", views.approve, name="import-approve"),
    path("settings/import/<uuid:batch_id>/sheet/", views.sheet, name="import-sheet"),
    path("settings/import/<uuid:batch_id>/abandon/", views.abandon, name="import-abandon"),
]
