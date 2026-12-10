from django.urls import path

from clinic.reconciliation import views

urlpatterns = [
    path("stock/adjust/", views.adjust_new),
    path("stock/adjust/<uuid:draft_id>/", views.adjust_review),
    path("counts/", views.counts_list),
    path("counts/new/", views.count_start),
    path("counts/<uuid:count_id>/", views.count_observe),
    path("counts/<uuid:count_id>/cancel/", views.count_cancel),
    path("counts/<uuid:count_id>/review/", views.count_review),
    path("counts/<uuid:count_id>/set-aside/", views.count_set_aside),
    path("counts/periods/<uuid:period_id>/", views.period_review),
    path("counts/periods/<uuid:period_id>/boundary/", views.period_boundary),
    path("counts/periods/<uuid:period_id>/post/", views.period_usage),
    path("cases/", views.cases_list),
    path("cases/<uuid:case_id>/", views.case_detail),
    path("cases/<uuid:case_id>/notify/", views.case_notify),
    path("cases/<uuid:case_id>/link/", views.case_link),
    path("cases/<uuid:case_id>/cause/", views.case_cause),
    path("cases/<uuid:case_id>/close/", views.case_close),
    path("settings/item-mode/", views.item_mode),
]
