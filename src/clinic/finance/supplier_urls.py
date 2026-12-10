"""Routes of the S06 supplier screens (the supplier page itself is S03's, under /suppliers/)."""

from django.urls import path

from clinic.finance import return_views, supplier_views

urlpatterns = [
    path("stock/returns/", return_views.returns_list),
    path("stock/returns/dispatch/", return_views.dispatch),
    path("suppliers/invoices/<uuid:invoice_id>/", supplier_views.invoice_matching),
    path("suppliers/<uuid:supplier_id>/invoice/", supplier_views.invoice_start),
    path("suppliers/<uuid:supplier_id>/credit/", supplier_views.credit),
    path("money/pay/", supplier_views.pay_start),
    path("money/pay/allocate/", supplier_views.pay_allocate),
    path("settings/return-policy/", return_views.return_policy),
]
