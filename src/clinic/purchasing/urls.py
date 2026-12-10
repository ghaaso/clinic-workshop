from django.urls import path

from clinic.purchasing import views

urlpatterns = [
    path("stock/reorder/", views.reorder),
    path("purchases/", views.purchases),
    path("purchases/request/", views.request_new),
    path("purchases/requests/<uuid:order_id>/", views.request_detail),
    path("purchases/requests/<uuid:order_id>/<slug:step>/", views.request_step),
    path("purchases/receive/", views.receive_start),
    path("purchases/receive/<uuid:check_id>/2/", views.receive_lines),
    path("purchases/receive/<uuid:check_id>/2/<uuid:line_id>/", views.receive_quantities),
    path("purchases/receive/<uuid:check_id>/3/<uuid:line_id>/", views.receive_batch),
    path("purchases/receive/<uuid:check_id>/4/", views.receive_finish),
    path("purchases/awaiting-verification/", views.awaiting),
    path("purchases/awaiting-verification/<uuid:check_id>/", views.verify),
    path("purchases/attachments/<uuid:attachment_id>/", views.attachment),
    path("purchases/not-supplied/", views.not_supplied),
    path("purchases/not-supplied/<uuid:line_id>/", views.line_disposition),
    path("suppliers/new/", views.supplier_new),
    path("suppliers/<uuid:supplier_id>/", views.supplier_detail),
    path("suppliers/<uuid:supplier_id>/schedule/", views.supplier_schedule),
]
