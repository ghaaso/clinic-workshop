from django.urls import path

from clinic.issuing import views

urlpatterns = [
    path("issue/", views.issue_new),
    path("issue/history/", views.issue_history),
    path("issue/pending/", views.pending_view),
    path("issue/<uuid:draft_id>/", views.issue_edit),
    path("issue/<uuid:draft_id>/reference/", views.issue_reference),
    path("issue/<uuid:draft_id>/abandon/", views.issue_abandon),
    path("issue/<uuid:draft_id>/posted/", views.issue_posted),
    path("issue/<uuid:draft_id>/acknowledgment/", views.issue_acknowledgment),
    path("bills/", views.bills),
    path("bills/new/", views.bill_new),
    path("bills/<uuid:draft_id>/1/", views.bill_source),
    path("bills/<uuid:draft_id>/2/", views.bill_details),
    path("bills/<uuid:draft_id>/3/", views.bill_lines),
    path("bills/<uuid:draft_id>/abandon/", views.bill_abandon),
]
