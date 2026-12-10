"""Sign-in, MFA, recovery, password and the People screens (UI-56, UI-57).

Every view is thin: forms validate input, ``services`` decide and record, and the capability
check (``requires``) sits in front of anything but the sign-in screens.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from django.conf import settings
from django.contrib.auth import login, logout
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_http_methods, require_POST

from clinic.identity import capabilities as registry
from clinic.identity import services, throttle, totp
from clinic.identity.forms import (
    CodeForm,
    CoverForm,
    GrantForm,
    NewPersonForm,
    PasswordChangeForm,
    ReasonForm,
    RecoveryForm,
    SignInForm,
)
from clinic.identity.models import CapabilityGrant, Delegation, User
from clinic.identity.permissions import (
    SESSION_GENERATION_KEY,
    SESSION_MFA_KEY,
    SESSION_STARTED_KEY,
    Authority,
    effective_capabilities,
    error_response,
    requires,
    safe_next,
)
from clinic.operations import realdata
from clinic.shared import clock
from clinic.shared.errors import ClinicError, ErrorCode


def _authority(request: HttpRequest) -> Authority:
    return request.authority  # type: ignore[attr-defined, no-any-return]


def _form_page(request: HttpRequest, form: Any, **context: Any) -> HttpResponse:
    return render(request, "clinic/form_page.html", {"form": form, **context})


def _complete_sign_in(request: HttpRequest, user: User) -> None:
    login(request, user, backend="clinic.identity.backends.NamedAccountBackend")
    request.session[SESSION_GENERATION_KEY] = user.session_generation
    request.session[SESSION_STARTED_KEY] = clock.now().timestamp()


def _finished(request: HttpRequest, response: HttpResponse, user: User) -> HttpResponse:
    """The sign-in is complete (password, then the second step where the account has one, and
    no temporary password left): remember this browser as a known device of the account, so
    the sign-in throttle gives it its own counter (D01-23). Never on the password alone for an
    account with a second step, and never on a temporary password (review P2-3)."""
    if not user.must_change_password and (
        not user.mfa_enrolled or request.session.get(SESSION_MFA_KEY) == user.session_generation
    ):
        throttle.remember_device(request, response, user)
    return response


def _mark_second_step_passed(request: HttpRequest, user: User) -> None:
    """Record that this session passed MFA, under a fresh session key (no fixation)."""
    request.session.cycle_key()
    request.session[SESSION_GENERATION_KEY] = user.session_generation
    request.session[SESSION_MFA_KEY] = user.session_generation


# --- sign-in ----------------------------------------------------------------------------------


@require_http_methods(["GET", "POST"])
def sign_in(request: HttpRequest) -> HttpResponse:
    if _authority(request).authenticated:
        return redirect(safe_next(request))
    form = SignInForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        try:
            user = services.authenticate_credentials(
                form.cleaned_data["username"],
                form.cleaned_data["password"],
                origin=throttle.origin_for(request),
            )
        except ClinicError as error:
            form.add_error(None, error.message)
        else:
            _complete_sign_in(request, user)
            return _finished(request, redirect(safe_next(request)), user)
    return _form_page(
        request,
        form,
        heading="Sign in",
        context_text="Each person signs in with their own account. Accounts are never shared.",
        submit_label="Sign in",
        notices=(
            ["Synthetic data only: nothing here is a clinic record."]
            if realdata.synthetic_everywhere()
            else []
        ),
    )


@require_POST
def sign_out(request: HttpRequest) -> HttpResponse:
    logout(request)
    return redirect("/login/")


def _require_session_user(request: HttpRequest) -> User | HttpResponse:
    authority = _authority(request)
    if not authority.authenticated or authority.user is None:
        return redirect("/login/")
    return authority.user


@require_http_methods(["GET", "POST"])
def mfa_step(request: HttpRequest) -> HttpResponse:
    user = _require_session_user(request)
    if isinstance(user, HttpResponse):
        return user
    if not user.mfa_enrolled:
        return redirect(safe_next(request))
    form = CodeForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        try:
            services.verify_mfa(user, form.cleaned_data["code"])
        except ClinicError as error:
            form.add_error("code", error.message)
        else:
            _mark_second_step_passed(request, user)
            return _finished(request, redirect(safe_next(request)), user)
    return _form_page(
        request,
        form,
        heading="Second step",
        context_text="Enter the current code from your authenticator app.",
        submit_label="Continue",
        links=[{"url": "/login/recovery/", "label": "Use a recovery code instead"}],
    )


@require_http_methods(["GET", "POST"])
def recovery_step(request: HttpRequest) -> HttpResponse:
    user = _require_session_user(request)
    if isinstance(user, HttpResponse):
        return user
    form = RecoveryForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        try:
            remaining = services.use_recovery_code(user, form.cleaned_data["code"])
        except ClinicError as error:
            form.add_error("code", error.message)
        else:
            _mark_second_step_passed(request, user)
            target = "/mfa/setup/" if remaining <= 2 else safe_next(request)
            return _finished(request, redirect(target), user)
    return _form_page(
        request,
        form,
        heading="Use a recovery code",
        context_text=(
            "Each recovery code works once. If you have lost your authenticator and your "
            "codes, ask the person who manages access to reset your second step."
        ),
        submit_label="Continue",
        links=[{"url": "/login/mfa/", "label": "Back to the authenticator code"}],
    )


@require_http_methods(["GET", "POST"])
def mfa_setup(request: HttpRequest) -> HttpResponse:
    user = _require_session_user(request)
    if isinstance(user, HttpResponse):
        return user
    authority = _authority(request)
    action = request.POST.get("action", "")
    # Starting the setup sends no code, so its form stays unbound: the code field must not open
    # showing an error before anything is typed (P-11).
    form = CodeForm() if action == "start" else CodeForm(request.POST or None)
    try:
        if request.method == "POST" and action == "start":
            services.begin_mfa_enrolment(user, mfa_verified=authority.mfa_verified)
            user.refresh_from_db()
        elif request.method == "POST" and action == "confirm" and form.is_valid():
            codes = services.confirm_mfa_enrolment(user, form.cleaned_data["code"])
            _mark_second_step_passed(request, user)
            # A confirmed replacement ended the known devices; this browser, where the person
            # just passed the new code, is remembered again (gate re-review N5).
            return _finished(
                request,
                render(
                    request, "identity/recovery_codes.html", {"codes": codes, "breadcrumb": None}
                ),
                user,
            )
    except ClinicError as error:
        form.add_error(None if action == "start" else "code", error.message)
    secret = user.mfa_pending_secret
    return render(
        request,
        "identity/mfa_setup.html",
        {
            "form": form,
            "secret": secret,
            "uri": totp.provisioning_uri(secret, user.username, settings.CLINIC_MFA_ISSUER)
            if secret
            else "",
            "enrolled": user.mfa_enrolled,
        },
    )


@require_http_methods(["GET", "POST"])
def password_change(request: HttpRequest) -> HttpResponse:
    user = _require_session_user(request)
    if isinstance(user, HttpResponse):
        return user
    form = PasswordChangeForm(request.POST or None)
    if user.must_change_password:
        form.fields["old_password"].label = "Temporary password (the one you were given)"  # P-13
    if request.method == "POST" and form.is_valid():
        try:
            services.change_password(
                user, form.cleaned_data["old_password"], form.cleaned_data["new_password"]
            )
        except ClinicError as error:
            form.add_clinic_error(error)
        else:
            request.session[SESSION_GENERATION_KEY] = user.session_generation
            if user.mfa_enrolled:
                request.session[SESSION_MFA_KEY] = user.session_generation
            from django.contrib.auth import update_session_auth_hash

            update_session_auth_hash(request, user)
            # The change raised the session generation, ending the account's known devices;
            # this browser, where the person just proved both passwords, is remembered again.
            return _finished(request, redirect(settings.LOGIN_REDIRECT_URL), user)
    return _form_page(
        request,
        form,
        heading="Choose your password",
        context_text=(
            "You are using a temporary password."
            if user.must_change_password
            else "Changing your password signs you out on other devices."
        ),
        submit_label="Change password",
    )


# --- landing (F-S01-4) ------------------------------------------------------------------------


@requires()
def start(request: HttpRequest) -> HttpResponse:
    """Where sign-in lands: the first screen of the person's own global bar, so nobody lands on a
    screen they cannot open. A person who can open no screen yet gets a neutral page. Which
    screen each role should land on is owner question O-01; this is PROPOSED until it is
    answered (D01-26)."""
    from clinic.ui.context import bar_for

    for item in bar_for(_authority(request).capabilities, ""):
        address = item.get("url") or item["members"][0]["url"]
        return redirect(address)
    return render(request, "identity/start.html", {"breadcrumb": None})


# --- people (UI-56, UI-57) --------------------------------------------------------------------


def _people_rows(at: datetime) -> list[dict[str, Any]]:
    rows = []
    for person in User.objects.order_by("full_name"):
        effective = sorted(effective_capabilities(person, mfa_verified=True, at=at))
        rows.append({"person": person, "effective_count": len(effective)})
    return rows


@requires("user.manage")
def people(request: HttpRequest) -> HttpResponse:
    authority = _authority(request)
    pending = CapabilityGrant.objects.filter(
        reviewed_at__isnull=True, revoked_at__isnull=True
    ).select_related("user", "capability", "granted_by")
    awaiting = [g for g in pending if registry.needs_review(g.capability_id)]
    soon = Delegation.objects.filter(
        revoked_at__isnull=True,
        ends_at__gt=authority.at,
        ends_at__lte=authority.at + timedelta(days=3),
    ).select_related("delegate", "delegator")
    return render(
        request,
        "identity/people.html",
        {
            "rows": _people_rows(authority.at),
            "awaiting": awaiting,
            "ending_soon": soon,
            "breadcrumb": [{"label": "People"}],
        },
    )


@requires("user.manage")
@require_http_methods(["GET", "POST"])
def person_new(request: HttpRequest) -> HttpResponse:
    form = NewPersonForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        try:
            user, temporary = services.create_user(
                _authority(request),
                username=form.cleaned_data["username"],
                full_name=form.cleaned_data["full_name"],
            )
        except ClinicError as error:
            form.add_clinic_error(error)
        else:
            return render(
                request,
                "identity/person_created.html",
                {
                    "person": user,
                    "temporary": temporary,
                    "breadcrumb": [{"label": "People", "url": "/people/"}, {"label": "New person"}],
                },
            )
    return _form_page(
        request,
        form,
        heading="Add a person",
        context_text="One named account per person; no shared logins.",
        submit_label="Create account",
        cancel_url="/people/",
        step_number=1,
        step_total=1,
        step_label="Who is this",
        breadcrumb=[{"label": "People", "url": "/people/"}, {"label": "New person"}],
        notices=["A temporary password is shown once; the person must change it at first sign-in."],
    )


@requires("user.manage")
@require_http_methods(["GET", "POST"])
def person_access(request: HttpRequest, person_id: UUID) -> HttpResponse:
    person = get_object_or_404(User, pk=person_id)
    authority = _authority(request)
    form = GrantForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        choice = form.cleaned_data["access"]
        common = {
            "grantee": person,
            "reason": form.cleaned_data["reason"],
            "effective_from": form.cleaned_data["effective_from"],
            "effective_until": form.cleaned_data["expires"],
        }
        try:
            if choice.startswith("bundle:"):
                services.apply_bundle(authority, bundle=choice[7:], **common)
            else:
                services.grant_capability(authority, capability=choice, **common)
        except ClinicError as error:
            form.add_clinic_error(error)
        else:
            return redirect(f"/people/{person.pk}/access/")
    return render(
        request,
        "identity/access.html",
        {
            "person": person,
            "form": form,
            "rows": services.explain_access(person, at=authority.at),
            "covers": Delegation.objects.filter(delegate=person, revoked_at__isnull=True)
            .select_related("delegator")
            .order_by("-created_at"),
            "grants": CapabilityGrant.objects.filter(user=person)
            .select_related("capability")
            .order_by("-created_at"),
            "breadcrumb": [
                {"label": "People", "url": "/people/"},
                {"label": person.full_name},
            ],
        },
    )


ACTIONS = {
    "reset-mfa": "Reset second step (MFA)",
    "reset-password": "Issue a new temporary password",
    "deactivate": "End access (leaver)",
}
# The button names the effect (P-13); each of these ends or resets something, so the shared form
# page styles it as a danger action (P-19).
ACTION_BUTTONS = {
    "reset-mfa": "Reset second step",
    "reset-password": "Issue new temporary password",
    "deactivate": "End access",
}


@requires("user.manage")
@require_http_methods(["GET", "POST"])
def person_action(request: HttpRequest, person_id: UUID, action: str) -> HttpResponse:
    if action not in ACTIONS:
        raise Http404
    person = get_object_or_404(User, pk=person_id)
    authority = _authority(request)
    form = ReasonForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        reason = form.cleaned_data["reason"]
        try:
            if action == "reset-mfa":
                services.admin_reset_mfa(authority, person, reason=reason)
            elif action == "deactivate":
                services.deactivate_user(authority, person, reason=reason)
            else:
                temporary = services.reset_password(authority, person, reason=reason)
                return render(
                    request,
                    "identity/person_created.html",
                    {"person": person, "temporary": temporary, "breadcrumb": None},
                )
        except ClinicError as error:
            form.add_clinic_error(error)
        else:
            return redirect(f"/people/{person.pk}/access/")
    return _form_page(
        request,
        form,
        heading=ACTIONS[action],
        context_text=f"{person.full_name} ({person.username})",
        submit_label=ACTION_BUTTONS[action],
        danger=True,
        cancel_url=f"/people/{person.pk}/access/",
        breadcrumb=[
            {"label": "People", "url": "/people/"},
            {"label": person.full_name, "url": f"/people/{person.pk}/access/"},
            {"label": ACTIONS[action]},
        ],
        notices=["This signs the person out everywhere and is recorded with your name and reason."],
    )


GRANT_ACTIONS = {
    "review": "Confirm this access",
    "reject": "Reject this access",
    "revoke": "Revoke this access",
    "followup": "Record the follow-up review",
}
GRANT_BUTTONS = {
    "review": "Confirm this access",
    "reject": "Reject this access",
    "revoke": "Revoke this access",
    "followup": "Record the follow-up review",
}


@requires("user.manage")
@require_http_methods(["GET", "POST"])
def grant_action(request: HttpRequest, grant_id: UUID, action: str) -> HttpResponse:
    if action not in GRANT_ACTIONS:
        raise Http404
    grant = get_object_or_404(
        CapabilityGrant.objects.select_related("user", "capability"), pk=grant_id
    )
    authority = _authority(request)
    form = ReasonForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        reason = form.cleaned_data["reason"]
        try:
            if action == "review":
                services.review_grant(authority, grant, approve=True, note=reason)
            elif action == "reject":
                services.review_grant(authority, grant, approve=False, note=reason)
            elif action == "followup":
                services.followup_review(authority, grant)
            else:
                services.revoke_grant(authority, grant, reason=reason)
        except ClinicError as error:
            form.add_clinic_error(error)
        else:
            return redirect(f"/people/{grant.user_id}/access/")
    return _form_page(
        request,
        form,
        heading=GRANT_ACTIONS[action],
        context_text=f"{grant.capability_id} for {grant.user.full_name}",
        submit_label=GRANT_BUTTONS[action],
        danger=action in {"reject", "revoke"},
        cancel_url=f"/people/{grant.user_id}/access/",
        breadcrumb=[
            {"label": "People", "url": "/people/"},
            {"label": grant.user.full_name, "url": f"/people/{grant.user_id}/access/"},
            {"label": GRANT_ACTIONS[action]},
        ],
        notices=["A grant is confirmed by someone other than its maker and its holder."],
    )


@requires("user.manage")
@require_http_methods(["GET", "POST"])
def person_cover(request: HttpRequest, person_id: UUID) -> HttpResponse:
    person = get_object_or_404(User, pk=person_id)
    authority = _authority(request)
    form = CoverForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        try:
            services.create_delegation(
                authority,
                delegator=form.cleaned_data["delegator"],
                delegate=person,
                capability=form.cleaned_data["capability"],
                starts_at=clock.now(),
                ends_at=form.cleaned_data["ends_at"],
                reason=form.cleaned_data["reason"],
            )
        except ClinicError as error:
            form.add_clinic_error(error)
        else:
            return redirect(f"/people/{person.pk}/access/")
    return _form_page(
        request,
        form,
        heading="Add cover",
        context_text=f"{person.full_name} covers for someone, without sharing a login.",
        submit_label="Add cover",
        cancel_url=f"/people/{person.pk}/access/",
        step_number=1,
        step_total=1,
        step_label="Who is covered",
        breadcrumb=[
            {"label": "People", "url": "/people/"},
            {"label": person.full_name, "url": f"/people/{person.pk}/access/"},
            {"label": "Cover"},
        ],
        notices=["Cover ends by itself and stops the moment the lender loses the capability."],
    )


COVER_ACTIONS = {"review": "Confirm this cover", "revoke": "End this cover"}
COVER_BUTTONS = {"review": "Confirm this cover", "revoke": "End cover now"}


@requires()
@require_http_methods(["GET", "POST"])
def cover_action(request: HttpRequest, cover_id: UUID, action: str) -> HttpResponse:
    if action not in COVER_ACTIONS:
        raise Http404
    cover = get_object_or_404(
        Delegation.objects.select_related("delegate", "delegator"), pk=cover_id
    )
    authority = _authority(request)
    me = authority.user
    may_end = me is not None and (
        me.pk in {cover.delegator_id, cover.created_by_id} or authority.has("user.manage")
    )
    if not (authority.has("user.manage") if action == "review" else may_end):
        services.record_event(
            "access.denied",
            outcome="denied",
            actor=me,
            capability="user.manage",
            detail={"path": request.path},
            at=authority.at,
        )
        return error_response(
            request, ClinicError(ErrorCode.FORBIDDEN, "You cannot perform or view this.")
        )
    # A lender or creator without user.manage cannot open the borrower's access page: after the
    # action, and on the form's links, send them to their own cover list instead.
    if authority.has("user.manage"):
        home = f"/people/{cover.delegate_id}/access/"
        breadcrumb = [
            {"label": "People", "url": "/people/"},
            {"label": cover.delegate.full_name, "url": home},
            {"label": COVER_ACTIONS[action]},
        ]
    else:
        home = "/covers/"
        breadcrumb = [{"label": "Your cover", "url": home}, {"label": COVER_ACTIONS[action]}]
    form = ReasonForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        try:
            if action == "review":
                services.review_delegation(authority, cover)
            else:
                services.revoke_delegation(authority, cover)
        except ClinicError as error:
            form.add_clinic_error(error)
        else:
            return redirect(home)
    return _form_page(
        request,
        form,
        heading=COVER_ACTIONS[action],
        context_text=(
            f"{cover.capability_id}: {cover.delegator.full_name} lends to "
            f"{cover.delegate.full_name} until {cover.ends_at:%Y-%m-%d %H:%M}"
        ),
        submit_label=COVER_BUTTONS[action],
        danger=action == "revoke",
        cancel_url=home,
        breadcrumb=breadcrumb,
        notices=[
            "Cover is confirmed by someone other than its maker, the lender and the borrower."
        ],
    )
