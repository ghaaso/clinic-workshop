"""Authentication backend: password check for active named accounts, nothing else.

There are no Django permissions, groups or superusers here; capabilities are the only
authorization (clinic.identity.permissions). Lockout and MFA are applied by the sign-in
service before ``login`` is called.
"""

from __future__ import annotations

from django.contrib.auth.backends import BaseBackend
from django.http import HttpRequest

from clinic.identity.models import User, normalize_username


class NamedAccountBackend(BaseBackend):
    def authenticate(
        self,
        request: HttpRequest | None,
        username: str | None = None,
        password: str | None = None,
        **kwargs: object,
    ) -> User | None:
        if username is None or password is None:
            return None
        user = User.objects.filter(username_key=normalize_username(username)).first()
        if user is None or not user.is_active or not user.check_password(password):
            return None
        return user

    def get_user(self, user_id: object) -> User | None:
        user = User.objects.filter(pk=str(user_id)).first()
        return user if user is not None and user.is_active else None
