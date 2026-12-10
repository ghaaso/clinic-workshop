from django.urls import path

from clinic.finance import views

urlpatterns = [
    path("money/", views.money),
    path("money/expense/", views.expense),
    path("money/receipt/", views.receipt),
    path("money/transfer/", views.transfer),
    path("money/cash-close/", views.cash_close),
    path("money/reconciliation/", views.reconciliation),
]
