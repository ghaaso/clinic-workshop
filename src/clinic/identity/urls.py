from django.urls import path

from clinic.identity import views

urlpatterns = [
    path("login/", views.sign_in),
    path("login/mfa/", views.mfa_step),
    path("login/recovery/", views.recovery_step),
    path("logout/", views.sign_out),
    path("start/", views.start),
    path("mfa/setup/", views.mfa_setup),
    path("password/change/", views.password_change),
    path("people/", views.people),
    path("people/new/", views.person_new),
    path("people/<uuid:person_id>/access/", views.person_access),
    path("people/<uuid:person_id>/cover/", views.person_cover),
    path("people/<uuid:person_id>/<slug:action>/", views.person_action),
    path("people/grants/<uuid:grant_id>/<slug:action>/", views.grant_action),
    path("people/covers/<uuid:cover_id>/<slug:action>/", views.cover_action),
]
