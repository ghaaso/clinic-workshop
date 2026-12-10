from django.urls import path

from clinic.catalogue import views

urlpatterns = [
    path("stock/", views.stock_list),
    path("stock/batches/export.csv", views.batch_export),
    path("stock/items/new/", views.item_new_identity),
    path("stock/items/new/units/", views.item_new_units),
    path("stock/items/<uuid:item_id>/", views.item_detail),
    path("stock/items/<uuid:item_id>/edit/identity/", views.item_edit_identity),
    path("stock/items/<uuid:item_id>/edit/units/", views.item_edit_units),
    path("stock/items/<uuid:item_id>/details/", views.item_details),
    path("stock/items/<uuid:item_id>/packs/new/", views.pack_new),
    path("stock/items/<uuid:item_id>/batches/new/", views.batch_new),
]
