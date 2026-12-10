"""Routes of the S08 pay screens (UI-58, UI-59 and the PROPOSED pay forms)."""

from django.urls import path

from clinic.people import views

urlpatterns = [
    path("pay/", views.pay_home),
    path("pay/approvals/", views.approval),
    path("pay/staff/", views.staff_records),
    path("pay/accruals/new/", views.accrual_new),
    path("pay/accruals/<uuid:accrual_id>/", views.accrual_record),
    path("pay/payments/new/", views.payment_new),
]
